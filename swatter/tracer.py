"""sys.monitoring backend: per-thread stepping state, deciding when to stop.

Events are global (all threads) in sys.monitoring; per-thread state lives in
ThreadState. Locations that can't stop are silenced by returning DISABLE and
re-armed with restart_events() whenever breakpoints or stepping change.
Callbacks are not re-entered for code run inside them (e.g. evaluations).
"""

from __future__ import annotations

import enum
import itertools
import sys
import threading
from types import CodeType, FrameType
from typing import TYPE_CHECKING, Optional

from .frames import canonical, is_internal, is_library, live_stack

if TYPE_CHECKING:
    from .session import Debugger
    from .suspension import Suspension

monitoring = sys.monitoring
events = monitoring.events
DEBUGGER_ID = monitoring.DEBUGGER_ID
DISABLE = monitoring.DISABLE
_IGNORED_EXCEPTIONS = (StopIteration, StopAsyncIteration, GeneratorExit)


class StepMode(enum.Enum):
    NONE = 0  # run: stop on breakpoints only
    INTO = 1  # stop at the next line anywhere
    OVER = 2  # stop at the next line of step_frame
    OUT = 3  # stop once step_frame has exited
    USER = 4  # stop at the next line of user code (a step left it through hidden or library code)


class ThreadState:
    def __init__(self, ident: int, id: int, name: str, tracked: bool):
        self.ident = ident
        self.id = id  # DAP threadId
        self.name = name
        # False: never stops, not even when another thread stops (the
        # debugger's own threads, and those the embedder untracked).
        self.tracked = tracked
        self.mode = StepMode.NONE
        self.step_frame: Optional[FrameType] = None
        self.pause_requested = False
        self.busy = False  # suspended: ignore events from evaluations
        self.suspension: Optional[Suspension] = None


class Tracer:
    def __init__(self, session: Debugger):
        self.s = session
        self.threads: dict[int, ThreadState] = {}  # ident -> state
        self._ids = itertools.count(1)
        self._armed: set[int] = set()  # idents stepping or pausing
        self._files: dict[CodeType, Optional[str]] = {}  # None: internal code
        self._library: dict[CodeType, bool] = {}
        self._installed = False
        self._old_excepthook = None
        self.thread(threading.main_thread().ident)  # the main thread is threadId 1

    # ----------------------------------------------------------- threads

    def thread(self, ident: Optional[int] = None) -> ThreadState:
        ident = threading.get_ident() if ident is None else ident
        st = self.threads.get(ident)
        if st is None:
            with self.s.pump.cond:
                st = self.threads.get(ident)
                if st is None:
                    name = next((t.name for t in threading.enumerate() if t.ident == ident), f"Thread {ident}")
                    st = ThreadState(ident, next(self._ids), name, ident not in self.s.pump.internal_idents)
                    self.threads[ident] = st
        return st

    def by_id(self, thread_id: int) -> Optional[ThreadState]:
        return next((st for st in self.threads.values() if st.id == thread_id), None)

    def user_threads(self) -> list[ThreadState]:
        return [st for st in (self.thread(t.ident) for t in threading.enumerate()) if st.tracked]

    def set_mode(self, st: ThreadState, mode: StepMode, frame: Optional[FrameType] = None) -> None:
        st.mode, st.step_frame = mode, frame
        self._update_armed(st)

    def pause(self, st: ThreadState) -> None:
        st.pause_requested = True
        self._update_armed(st)
        self.refresh()

    def clear_pause(self, st: ThreadState) -> None:
        st.pause_requested = False
        self._update_armed(st)

    def _update_armed(self, st: ThreadState) -> None:
        if st.mode is not StepMode.NONE or st.pause_requested:
            self._armed.add(st.ident)
        else:
            self._armed.discard(st.ident)

    # ------------------------------------------------------------- setup

    def install(self) -> None:
        monitoring.use_tool_id(DEBUGGER_ID, "swatter")
        for ev, cb in self._callbacks():
            monitoring.register_callback(DEBUGGER_ID, ev, cb)
        self._old_excepthook, threading.excepthook = threading.excepthook, self._on_thread_exception
        self._installed = True
        self.refresh()

    def uninstall(self) -> None:
        if not self._installed:
            return
        self._installed = False
        monitoring.set_events(DEBUGGER_ID, 0)
        for ev, _ in self._callbacks():
            monitoring.register_callback(DEBUGGER_ID, ev, None)
        monitoring.free_tool_id(DEBUGGER_ID)
        threading.excepthook = self._old_excepthook

    def _callbacks(self):
        return (
            (events.LINE, self._on_line),
            (events.PY_START, self._on_start),
            (events.PY_RETURN, self._on_return),
            (events.PY_YIELD, self._on_return),
            (events.PY_UNWIND, self._on_unwind),
            (events.RAISE, self._on_raise),
        )

    def refresh(self, restart: bool = True) -> None:
        """Apply the current breakpoints / stepping state to sys.monitoring."""
        if not self._installed:
            return
        if self.s.detached:
            monitoring.set_events(DEBUGGER_ID, 0)
            return
        mask = events.LINE | events.PY_START | events.PY_RETURN | events.PY_YIELD
        if self._hot():
            mask |= events.PY_UNWIND  # can't be DISABLEd: only while stepping
        if self.s.breakpoints.break_raised:
            mask |= events.RAISE
        monitoring.set_events(DEBUGGER_ID, mask)
        if restart:
            monitoring.restart_events()

    def _hot(self) -> bool:
        """Must every line be seen (some thread stepping / pausing / halted /
        terminating)?"""
        return bool(self._armed) or self.s.halted or self.s.terminating

    # --------------------------------------------------------- callbacks

    def _is_library(self, code: CodeType) -> bool:
        try:
            return self._library[code]
        except KeyError:
            result = self._library[code] = is_library(code.co_filename)
            return result

    def _filename(self, code: CodeType) -> Optional[str]:
        try:
            return self._files[code]
        except KeyError:
            fn = None if is_internal(code.co_filename) else canonical(code.co_filename)
            self._files[code] = fn
            return fn

    def _on_line(self, code: CodeType, line: int):
        filename = self._filename(code)
        if filename is None:
            return DISABLE
        bp = self.s.breakpoints.line_at(filename, line)
        if bp is None and not self._hot():
            return DISABLE
        st = self.thread()
        if not st.tracked or st.busy:
            return None
        if self.s.terminating:
            raise SystemExit
        frame = sys._getframe(1)
        if st.pause_requested:
            return self._stop(st, frame, "pause")
        if (st.mode is StepMode.INTO or (st.mode is StepMode.OVER and frame is st.step_frame)
                or (st.mode is StepMode.USER and not self._is_library(code))):
            return self._stop(st, frame, "step")
        if bp is not None and bp.hit(frame, self.s.output):
            return self._stop(st, frame, "breakpoint", [bp.id])
        if self.s.halted and not self._is_library(code):
            # Another thread stopped: park, but only in user code. Library
            # code (e.g. threading) may be run by the debugger's own callers
            # before they are untracked, or hold locks others need.
            return self._stop(st, frame, None)
        return None

    def _on_start(self, code: CodeType, offset: int):
        if not self.s.breakpoints.functions or self._filename(code) is None:
            return DISABLE
        bp = self.s.breakpoints.function_at(code)
        if bp is None:
            return DISABLE
        st = self.thread()
        if not st.tracked or st.busy:
            return None
        frame = sys._getframe(1)
        if bp.hit(frame, self.s.output):
            return self._stop(st, frame, "function breakpoint", [bp.id])
        return None

    def _on_return(self, code: CodeType, offset: int, retval):
        if not self._armed or self._filename(code) is None:
            return DISABLE
        self._frame_exits(sys._getframe(1))
        return None

    def _on_unwind(self, code: CodeType, offset: int, exc: BaseException):
        if self._armed:  # PY_UNWIND can't return DISABLE
            self._frame_exits(sys._getframe(1))

    def _on_raise(self, code: CodeType, offset: int, exc: BaseException):
        if (not self.s.breakpoints.break_raised or isinstance(exc, _IGNORED_EXCEPTIONS)
                or self._filename(code) is None):
            return
        tb = exc.__traceback__
        if tb is not None and tb.tb_next is not None:
            return  # RAISE fires again in each frame it propagates through: stop at the origin only
        st = self.thread()
        if st.tracked and not st.busy:
            self._stop(st, sys._getframe(1), "exception", exc=exc)

    def _on_thread_exception(self, args) -> None:
        if args.exc_value is not None and not issubclass(args.exc_type, SystemExit):
            self.s.on_uncaught(args.exc_value, self.thread())
        self._old_excepthook(args)

    # ----------------------------------------------------------- helpers

    def _frame_exits(self, frame: FrameType) -> None:
        """A frame is exiting: if it is the one stepped over / out of, go on
        in its caller. A step that leaves user code, into hidden or library
        code (e.g. the kernel, which runs each statement of a cell as separate
        code), resumes at the next line of user code."""
        st = self.threads.get(threading.get_ident())
        if st is None:
            return
        caller = frame.f_back
        if st.mode is StepMode.USER:
            if caller is None:
                self.set_mode(st, StepMode.NONE)  # the thread ends
            return
        if frame is not st.step_frame or st.mode not in (StepMode.OVER, StepMode.OUT):
            return
        if caller is None:
            self.set_mode(st, StepMode.NONE)  # the thread ends
        elif self._filename(caller.f_code) is None or self._is_library(caller.f_code):
            self.set_mode(st, StepMode.USER)
        else:
            self.set_mode(st, StepMode.OVER, caller)

    def _stop(self, st: ThreadState, frame: FrameType, reason: Optional[str], hit_ids=None, exc=None):
        self.s.suspend(st, live_stack(frame), reason, hit_ids=hit_ids, exc=exc)
        if self.s.terminating:
            raise SystemExit
        return None
