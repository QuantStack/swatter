"""A scripted DAP client for the tests: plays requests, records replies.

It provides the ``send`` / ``recv`` pair a Debugger is built with.
"""

from __future__ import annotations

import json
import threading
from collections import Counter, deque
from typing import Iterable, Optional


class WaitFor:
    """Script step: block until a new event / response of this name is sent."""

    def __init__(self, kind: str, name: str):
        assert kind in ("event", "response")
        self.kind, self.name = kind, name


class ScriptedClient:
    """Steps are request dicts, callables ``(client) -> dict`` (to build a
    request from earlier replies), or ``WaitFor`` markers.

    The same script works for both kinds of debugger. Multi-threaded: ``recv``
    runs on the debugger's reader thread, so a WaitFor really waits.
    Single-threaded: ``recv`` runs on the debuggee's thread, which is
    parked; nothing can arrive while waiting, so a WaitFor must already be
    satisfied. When the script is exhausted, ``disconnect`` is sent, then EOF.
    """

    def __init__(self, script: Iterable, threaded: bool):
        self.threaded = threaded
        self.sent: list[dict] = []
        self._script = deque(script)
        self._cond = threading.Condition()
        self._consumed: Counter = Counter()
        self._seq = 0
        self._disconnected = False

    # -------------------------------------------------- Debugger-facing I/O

    def send(self, msg: dict) -> None:
        msg = json.loads(json.dumps(msg))  # must be JSON-serializable
        with self._cond:
            self.sent.append(msg)
            self._cond.notify_all()

    def recv(self) -> dict:
        while self._script:
            step = self._script.popleft()
            if isinstance(step, WaitFor):
                self._wait(step)
                continue
            return self._request(step(self) if callable(step) else step)
        if not self._disconnected:
            self._disconnected = True
            return self._request({"command": "disconnect"})
        raise EOFError

    # ------------------------------------------------------------ helpers

    def _request(self, req: dict) -> dict:
        self._seq += 1
        return {"seq": self._seq, "type": "request", **req}

    def _wait(self, step: WaitFor) -> None:
        key = (step.kind, step.name)
        ready = lambda: len(self._find(*key)) > self._consumed[key]
        with self._cond:
            if not self._cond.wait_for(ready, timeout=10 if self.threaded else 0):
                raise TimeoutError(f"no {step.kind} {step.name!r}")
            self._consumed[key] += 1

    def _find(self, kind: str, name: str) -> list[dict]:
        field = "event" if kind == "event" else "command"
        return [m for m in self.sent if m["type"] == kind and m[field] == name]

    def events(self, name: str) -> list[dict]:
        return self._find("event", name)

    def responses(self, command: str) -> list[dict]:
        return self._find("response", command)

    def last(self, kind: str, name: str) -> Optional[dict]:
        found = self._find(kind, name)
        return found[-1] if found else None
