"""Owners of the references given to the client (frameId, variablesReference):
a suspended thread (Suspension), whose references live until it resumes, or
the session (RefOwner), whose references live until the embedder releases
them (e.g. before the kernel runs the next cell)."""

from __future__ import annotations

import threading
from collections import deque
from typing import TYPE_CHECKING, Any, Callable, Optional

from .frames import Stack
from .protocol import DebugError
from .tracer import StepMode, ThreadState
from .variables import Node

if TYPE_CHECKING:
    from .session import Debugger

Job = tuple[dict, Callable[[], Optional[dict]]]  # (request, handler)


class RefTable:
    """Integer handles given to the client (frameId, variablesReference),
    mapped to (owner, target). Never reused, so a stale handle can't alias."""

    def __init__(self):
        self._lock = threading.Lock()
        self._next = 1
        self._table: dict[int, tuple[RefOwner, Any]] = {}

    def add(self, owner: RefOwner, target: Any) -> int:
        with self._lock:
            ref, self._next = self._next, self._next + 1
            self._table[ref] = (owner, target)
        return ref

    def lookup(self, ref: int) -> Optional[tuple[RefOwner, Any]]:
        return self._table.get(ref)

    def drop(self, owner: RefOwner) -> None:
        with self._lock:
            self._table = {k: v for k, v in self._table.items() if v[0] is not owner}


class RefOwner:
    """Creates references and resolves the ones it created. On its own, the
    session-level owner (no frames: nothing is stopped)."""

    stack: Stack = []

    def __init__(self, session: Debugger):
        self.session = session

    def ref(self, target: Any) -> int:
        return self.session.refs.add(self, target)

    def release(self) -> None:
        self.session.refs.drop(self)

    def _target(self, ref: int) -> Any:
        found = self.session.refs.lookup(ref)
        if found is None or found[0] is not self:
            raise DebugError(f"invalid reference {ref}")
        return found[1]

    def frame(self, frame_id: int):
        target = self._target(frame_id)
        if not (isinstance(target, tuple) and target[0] == "frame"):
            raise DebugError(f"{frame_id} is not a frame")
        return self.stack[target[1]][0]

    def node(self, ref: int) -> Node:
        target = self._target(ref)
        if not isinstance(target, Node):
            raise DebugError(f"{ref} is not a variable container")
        return target


class Suspension(RefOwner):
    """Created when a thread stops; runs, on that thread, the requests that
    need its frames, until a resume request (continue / step) arrives."""

    def __init__(self, session: Debugger, thread: ThreadState, stack: Stack,
                 exc: Optional[BaseException] = None, unhandled: bool = False):
        super().__init__(session)
        self.thread = thread
        self.stack = stack
        self.exc = exc
        self.unhandled = unhandled  # stack comes from a traceback: frames are dead
        self.mailbox: deque[Job] = deque()
        self.resumed = False
        self.closed = False
        self.frame_ids = [self.ref(("frame", i)) for i in range(len(stack))]

    # ----------------------------------------------------------- control

    def resume(self, mode: StepMode, step_frame=None) -> None:
        if self.unhandled:
            mode, step_frame = StepMode.NONE, None  # can't step in dead frames
        self.session.tracer.set_mode(self.thread, mode, step_frame)
        self.resumed = True

    def run(self) -> None:
        """The wait loop. Runs on the suspended thread."""
        pump = self.session.pump
        while not self.resumed:
            pump.wait_until(lambda: self.mailbox or self.resumed)
            with pump.cond:
                job = self.mailbox.popleft() if self.mailbox else None
            if job is not None:
                self.session.execute(*job)

    def close(self) -> list[Job]:
        """Stop accepting jobs; return those that will never run."""
        with self.session.pump.cond:
            self.closed = True
            leftovers = list(self.mailbox)
            self.mailbox.clear()
        self.release()
        return leftovers
