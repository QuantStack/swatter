"""Frame utilities: which code is ours, building stacks, evaluating in a frame."""

from __future__ import annotations

import ast
import os
import sys
from types import FrameType, TracebackType
from typing import Any, Optional

from .protocol import DebugError

PACKAGE_DIR = os.path.normcase(os.path.dirname(os.path.abspath(__file__))) + os.sep

Stack = list[tuple[FrameType, int]]  # (frame, line), innermost first


def canonical(path: str) -> str:
    if path.startswith("<") and path.endswith(">"):
        return path  # pseudo file name of generated code, e.g. "<string>"
    return os.path.normcase(os.path.abspath(path))


# Directories (ending with os.sep) and files whose code is never traced nor
# shown: the debugger's own, plus what the embedder hides (e.g. a kernel).
_hidden: list[str] = [PACKAGE_DIR]


def hide(path: str) -> None:
    path = canonical(path)
    if os.path.isdir(path):
        path += os.sep
    if path not in _hidden:
        _hidden.append(path)


def is_internal(filename: str) -> bool:
    """True for the debugger's own code and hidden code (never traced, never
    shown; stepping out of user code into it ends the step)."""
    filename = canonical(filename)
    return any(filename == h or (h.endswith(os.sep) and filename.startswith(h)) for h in _hidden)


def _library_dirs() -> tuple[str, ...]:
    import sysconfig

    paths = sysconfig.get_paths()
    dirs = {canonical(paths[key]) + os.sep for key in ("stdlib", "platstdlib", "purelib", "platlib") if key in paths}
    return tuple(sorted(dirs))


_LIBRARY_DIRS = _library_dirs()


def is_library(filename: str) -> bool:
    """True for the standard library and installed packages (site-packages)."""
    return canonical(filename).startswith(_LIBRARY_DIRS)


def live_stack(frame: Optional[FrameType]) -> Stack:
    stack = []
    while frame is not None and not is_internal(frame.f_code.co_filename):
        stack.append((frame, frame.f_lineno))
        frame = frame.f_back
    return stack


def traceback_stack(tb: Optional[TracebackType]) -> Stack:
    """Stack of an exception that already unwound (uncaught exceptions)."""
    stack = []
    while tb is not None:
        if not is_internal(tb.tb_frame.f_code.co_filename):
            stack.append((tb.tb_frame, tb.tb_lineno))
        tb = tb.tb_next
    stack.reverse()
    return stack


def evaluate(expression: str, frame: Optional[FrameType], default_globals: dict, allow_exec: bool = False) -> Any:
    """eval() in a frame; with allow_exec, statements are exec()-ed (returns None)."""
    if frame is None:
        globs = locs = default_globals
    else:
        globs, locs = frame.f_globals, frame.f_locals
    try:
        code = compile(expression, "<debugger>", "eval")
    except SyntaxError:
        if not allow_exec:
            raise
        exec(compile(expression, "<debugger>", "exec"), globs, locs)
        if frame is not None:
            save_locals(frame)
        return None
    return eval(code, globs, locs)


def assign(target: str, value: Any, frame: Optional[FrameType], default_globals: dict) -> None:
    """``target = value`` in a frame (or in default_globals without frame).
    `target` is a name, an attribute (``obj.attr``) or a subscript
    (``obj[key]``); ``obj`` and ``key`` are evaluated in the same place.
    A name that is a local of the frame's function is set there; any other
    name is set in the frame's globals."""
    try:
        node = ast.parse(target.strip(), mode="eval").body
    except SyntaxError as e:
        raise DebugError(f"invalid expression: {e}") from None
    if frame is None:
        globs = locs = default_globals
    else:
        globs, locs = frame.f_globals, frame.f_locals

    def ev(expr: ast.expr) -> Any:
        return eval(compile(ast.Expression(expr), "<debugger>", "eval"), globs, locs)

    if isinstance(node, ast.Name):
        if frame is None or frame.f_locals is frame.f_globals:
            globs[node.id] = value
        elif node.id in _function_variables(frame.f_code):
            frame.f_locals[node.id] = value
            save_locals(frame)
        else:
            frame.f_globals[node.id] = value
    elif isinstance(node, ast.Attribute):
        setattr(ev(node.value), node.attr, value)
    elif isinstance(node, ast.Subscript):
        ev(node.value)[ev(node.slice)] = value
    else:
        raise DebugError(f"cannot assign to {target!r}")


def _function_variables(code) -> tuple:
    return code.co_varnames + code.co_cellvars + code.co_freevars


def save_locals(frame: FrameType) -> None:
    """Make writes to frame.f_locals visible to the running function."""
    if sys.version_info >= (3, 13):
        return  # PEP 667: f_locals is a write-through proxy
    try:
        import ctypes

        ctypes.pythonapi.PyFrame_LocalsToFast(ctypes.py_object(frame), ctypes.c_int(0))
    except Exception:
        pass  # e.g. no ctypes.pythonapi on this platform: the write is lost
