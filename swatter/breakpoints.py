"""Breakpoints: each Breakpoint decides whether it is hit (condition, hit
count, logpoint); the BreakpointRegistry stores and looks them up."""

from __future__ import annotations

import itertools
import re
from dataclasses import dataclass
from types import CodeType, FrameType
from typing import Callable, Optional


_HIT = re.compile(r"\s*(==|>=|<=|>|<|%)?\s*(\d+)\s*$")


@dataclass
class Breakpoint:
    id: int
    line: int = 0  # line breakpoints
    name: str = ""  # function breakpoints
    condition: Optional[str] = None
    hit_condition: Optional[str] = None
    log_message: Optional[str] = None
    hits: int = 0

    def hit(self, frame: FrameType, output: Callable[[str], None]) -> bool:
        """Account for reaching this breakpoint in `frame`. True if execution must stop."""
        if self.condition and not self._condition_holds(frame):
            return False
        self.hits += 1
        if self.hit_condition and not self._hit_count_matches():
            return False
        if self.log_message is not None:
            output(self._log_text(frame) + "\n")
            return False
        return True

    def _condition_holds(self, frame: FrameType) -> bool:
        try:
            return bool(eval(self.condition, frame.f_globals, frame.f_locals))
        except Exception:
            return True  # a broken condition stops, so the user notices

    def _hit_count_matches(self) -> bool:
        m = _HIT.match(self.hit_condition)
        if not m:
            return True
        op, n = m.group(1) or "==", int(m.group(2))
        return {
            "==": self.hits == n, ">=": self.hits >= n, "<=": self.hits <= n,
            ">": self.hits > n, "<": self.hits < n, "%": n > 0 and self.hits % n == 0,
        }[op]

    def _log_text(self, frame: FrameType) -> str:
        def value(m: re.Match) -> str:
            try:
                return str(eval(m.group(1), frame.f_globals, frame.f_locals))
            except Exception as e:
                return f"<{type(e).__name__}: {e}>"

        return re.sub(r"\{([^{}]+)\}", value, self.log_message)


class BreakpointRegistry:
    """Storage and lookup. Written by whoever handles requests, read by the
    tracer on every thread: tables are replaced, never mutated (no lock needed)."""

    def __init__(self):
        self._lines: dict[str, dict[int, Breakpoint]] = {}  # canonical filename -> line -> bp
        self.functions: dict[str, Breakpoint] = {}  # (qual)name -> bp
        self.break_raised = False
        self.break_uncaught = False
        self._ids = itertools.count(1)

    def set_lines(self, filename: str, specs: list[dict]) -> list[Breakpoint]:
        bps = {s["line"]: self._new(s, line=s["line"]) for s in specs}
        table = dict(self._lines)
        if bps:
            table[filename] = bps
        else:
            table.pop(filename, None)
        self._lines = table
        return list(bps.values())

    def set_functions(self, specs: list[dict]) -> list[Breakpoint]:
        self.functions = {s["name"]: self._new(s, name=s["name"]) for s in specs}
        return list(self.functions.values())

    def set_exception_filters(self, filters: list[str]) -> None:
        self.break_raised = "raised" in filters
        self.break_uncaught = "uncaught" in filters

    def clear(self) -> None:
        self._lines, self.functions = {}, {}
        self.break_raised = self.break_uncaught = False

    def line_at(self, filename: str, line: int) -> Optional[Breakpoint]:
        bps = self._lines.get(filename)
        return bps.get(line) if bps else None

    def function_at(self, code: CodeType) -> Optional[Breakpoint]:
        return self.functions.get(code.co_qualname) or self.functions.get(code.co_name)

    def _new(self, spec: dict, **kw) -> Breakpoint:
        return Breakpoint(
            next(self._ids),
            condition=spec.get("condition"),
            hit_condition=spec.get("hitCondition"),
            log_message=spec.get("logMessage"),
            **kw,
        )
