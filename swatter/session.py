r"""The Debugger: wires the parts together, routes requests, suspends threads.

    recv() -> Pump --handle()--> handler   RunOn.RECEIVER: run where received
                                 \-> mailbox  RunOn.STOPPED_THREAD(_IF_ANY):
                                              queued to the stopped thread
    sys.monitoring -> Tracer --suspend()--> Suspension.run() (wait loop)
"""

from __future__ import annotations

import builtins
import copy
import itertools
import os
import threading
import traceback
from types import CodeType
from typing import Callable, Iterable, Optional

from . import commands
from .context import Context, RunOn
from .breakpoints import BreakpointRegistry
from .frames import Stack, hide, traceback_stack
from .protocol import DebugError, error_response, event, response
from .pump import Pump, Recv
from .suspension import RefOwner, RefTable, Suspension
from .tracer import StepMode, ThreadState, Tracer


Send = Callable[[dict], None]


class Debugger:
    """A DAP debugger. The embedder provides the I/O:

    * ``send(message)``: deliver a response / event (a dict) to the client.
    * ``recv()``: block until the next request (a dict) arrives; raise
      EOFError once the client is gone. It may instead dispatch the request
      itself (through ``handle``, e.g. after the embedder's own processing)
      and return None.
    * ``threaded``: True on multi-threaded runtimes; False when there is a
      single thread (WASM).

    Requests reach the debugger in two ways, which can be mixed:

    * pulled: ``recv()`` is called by a reader thread (multi-threaded), or by
      the debuggee's thread while it waits for the client, i.e. while it is
      stopped (single-threaded). There, ``recv()`` must block that thread
      until a request arrives (JSPI, Atomics.wait, ...).
    * pushed: the embedder calls ``handle(request)``, from any thread, e.g.
      a kernel's control channel when the code is not stopped. A request
      about a stopped thread, pushed from that very thread (single-threaded:
      from within ``recv()``), runs before ``handle`` returns.

    Multi-threaded, ``recv`` is optional (everything can be pushed).
    Single-threaded, it is required: nothing else can run while stopped.

    ``hidden_paths``: files / directories whose code is treated like the
    debugger's own (e.g. the kernel running the cells): never stopped in,
    not shown in stacks, and stepping out of user code into it ends the step.

    Two ways to run code:

    * ``run_file`` / ``run_code``: a whole program, for one debug session.
    * ``start()``, then run code by any means (e.g. kernel cells), ``stop()``.
    """

    def __init__(self, send: Send, recv: Optional[Recv] = None, threaded: bool = True,
                 hidden_paths: Iterable[str] = ()):
        if recv is None and not threaded:
            raise ValueError("a single-threaded debugger needs recv() to wait while stopped")
        for path in hidden_paths:
            hide(path)
        self._send = send
        self.pump = Pump(recv, threaded, self.handle, on_closed=self.detach)
        self.breakpoints = BreakpointRegistry()
        self.refs = RefTable()
        self.idle_refs = RefOwner(self)  # references made while nothing is stopped
        self.tracer = Tracer(self)
        self.user_namespace: dict = {}
        # name -> (handler, RunOn, argument designating the stopped thread or None)
        self.requests = {name: (handler, run_on, None) for name, (handler, run_on) in commands.BUILTIN.items()}
        self.capabilities = copy.deepcopy(commands.CAPABILITIES)  # initialize response
        # The "initialized" event is sent after the response to this request.
        # DAP allows any time after "initialize"; some clients (like debugpy's)
        # expect it after "attach".
        self.initialized_after = "initialize"
        self.configured = False
        self.detached = False
        self.terminating = False
        # All-stop: while a thread is stopped, every other user thread parks
        # (silently) at the next line it runs. Cleared by any resume.
        self.halted = False
        # Reentrant: the transport may handle a request while it delivers a
        # message, on the same thread (e.g. xeus on a single-threaded runtime
        # does a "threads" round trip when it gets a "stopped" event).
        self._send_lock = threading.RLock()
        self._seq = itertools.count(1)

    # ---------------------------------------------------------- extending

    def add_request(self, command: str, handler: Callable[[Context, dict], Optional[dict]],
                    run_on: RunOn = RunOn.RECEIVER, designated_by: Optional[str] = None) -> None:
        """Handle `command` with ``handler(ctx, args) -> body`` (or replace the
        built-in one). It raises DebugError for a failed response.

        The stopped thread a request is about is found from its ``threadId``,
        ``frameId`` or ``variablesReference`` argument; `designated_by` names
        another argument holding a frameId or variablesReference (e.g.
        ``srcFrameId`` for Jupyter's copyToGlobals)."""
        self.requests[command] = (handler, run_on, designated_by)

    def release_references(self) -> None:
        """Invalidate the references made while nothing was stopped (e.g.
        by inspectVariables), typically before the kernel runs a cell."""
        self.idle_refs.release()

    # ------------------------------------------------------------ session

    def start(self, user_namespace: Optional[dict] = None) -> None:
        """Begin debugging without running anything: code run afterwards, by
        any means, stops on breakpoints. `user_namespace`: where evaluations
        without a frame run (e.g. the kernel's user namespace)."""
        if user_namespace is not None:
            self.user_namespace = user_namespace
        self.pump.start()
        self.tracer.install()

    def stop(self) -> None:
        """End debugging: resume everything, forget breakpoints and
        references, stop tracing. start() may be called again later (a new
        client session). Don't call it from a stopped thread."""
        self.detach()
        self.tracer.uninstall()
        self.release_references()
        self.detached = self.terminating = self.configured = False

    # ------------------------------------------------------------ running

    def run_file(self, path: str) -> None:
        path = os.path.abspath(path)
        with open(path, encoding="utf-8") as f:
            code = compile(f.read(), path, "exec")
        self.run_code(code, {"__name__": "__main__", "__file__": path, "__builtins__": builtins})

    def run_code(self, code: CodeType, globs: dict) -> None:
        self.pump.start()
        self.pump.wait_until(lambda: self.configured)
        self.start(globs)
        try:
            if not self.terminating:
                exec(code, globs)
        except SystemExit:
            pass
        except BaseException as exc:
            self.output("".join(traceback.format_exception(exc)), "stderr")
            self.on_uncaught(exc, self.tracer.thread())
        finally:
            self.tracer.thread().busy = True  # from here on, it's the debugger running
            self._join_user_threads()
            self.stop()
            self.send(event("exited", {"exitCode": 0}))
            self.send(event("terminated"))

    def _join_user_threads(self) -> None:
        for t in threading.enumerate():
            if t is not threading.current_thread() and not t.daemon and self.tracer.thread(t.ident).tracked:
                t.join(timeout=1 if self.terminating else None)

    # ------------------------------------------------------------ threads

    def untrack_thread(self, thread: threading.Thread | int | None = None) -> None:
        """Never stop `thread` (default: the calling thread): not on its
        breakpoints, steps or exceptions, and not when another thread stops.
        It is not listed in ``threads`` either.

        For threads of the embedder that must keep running while the program
        is stopped, e.g. a Jupyter kernel's control channel, which handles
        requests (and may run Python code) during a debug session. Call it
        before that thread runs Python code while another thread is stopped.
        """
        self._thread_state(thread).tracked = False

    def track_thread(self, thread: threading.Thread | int | None = None) -> None:
        """Undo untrack_thread()."""
        self._thread_state(thread).tracked = True

    def _thread_state(self, thread: threading.Thread | int | None) -> ThreadState:
        if thread is None:
            ident = threading.get_ident()  # not current_thread(): no Python code may run here
        else:
            ident = thread if isinstance(thread, int) else thread.ident
        if ident is None:
            raise ValueError("the thread is not started")
        return self.tracer.thread(ident)

    # ----------------------------------------------------------- messages

    def send(self, msg: dict) -> None:
        with self._send_lock:
            msg["seq"] = next(self._seq)
            try:
                self._send(msg)
            except (OSError, EOFError):
                pass  # client gone

    def output(self, text: str, category: str = "console") -> None:
        self.send(event("output", {"category": category, "output": text}))

    def execute(self, request: dict, handler) -> None:
        try:
            body = handler()
        except DebugError as e:
            self.send(error_response(request, str(e)))
        except Exception as e:
            self.send(error_response(request, f"{type(e).__name__}: {e}"))
        else:
            self.send(response(request, body))

    # ------------------------------------------------------------ routing

    def handle(self, request: dict) -> None:
        """Handle one DAP request, from any thread. Replies go through send().

        Called by the pump for pulled requests; the embedder calls it for
        the requests it pushes."""
        st = self.tracer.thread()
        busy, st.busy = st.busy, True  # never stop inside the debugger's work
        try:
            self._route(request)
        finally:
            st.busy = busy

    def _route(self, request: dict) -> None:
        command = request.get("command", "")
        args = request.get("arguments") or {}
        if command not in self.requests:
            self.send(error_response(request, f"unsupported request: {command}"))
            return
        handler, run_on, designated_by = self.requests[command]

        owner = None if run_on is RunOn.RECEIVER else self._owner_for(args, designated_by)
        if isinstance(owner, Suspension) and owner.thread is self.tracer.thread():
            # Received on the stopped thread itself (single-threaded, from
            # recv() or from the embedder's own dispatch): run it now. The
            # caller may wait for the response before returning to the pump.
            self.execute(request, lambda: handler(Context(self, owner), args))
        elif isinstance(owner, Suspension):
            ctx = Context(self, owner)
            with self.pump.cond:
                if not owner.closed:
                    owner.mailbox.append((request, lambda: handler(ctx, args)))
                    self.pump.cond.notify_all()
                    return
            self.send(error_response(request, "thread is not suspended"))
        elif run_on is RunOn.STOPPED_THREAD:
            self.send(error_response(request, "thread is not suspended"))
        else:
            # A stale reference (owner None) is reported by the handler.
            ctx = Context(self, owner or self.idle_refs)
            self.execute(request, lambda: handler(ctx, args))
            if command == self.initialized_after:
                self.send(event("initialized"))

    def _owner_for(self, args: dict, designated_by: Optional[str] = None) -> Optional[RefOwner]:
        """The owner of what the arguments designate: a stopped thread, or
        the session for references made while nothing was stopped."""
        if args.get("threadId") is not None:
            st = self.tracer.by_id(args["threadId"])
            return st.suspension if st else None
        for key in (designated_by or "frameId", "variablesReference"):
            if args.get(key) is not None:
                found = self.refs.lookup(args[key])
                return found[0] if found else None
        return None

    # --------------------------------------------------------- suspending

    def suspend(self, st: ThreadState, stack: Stack, reason: Optional[str], hit_ids=None,
                exc: Optional[BaseException] = None, unhandled: bool = False) -> None:
        """Park the calling thread until the client resumes it.

        reason=None: the thread is parked because another thread stopped
        (all-stop); no event is sent, but it can be inspected like any other.
        """
        with self.pump.cond:
            if reason is None and not self.halted:
                return  # resumed in the meantime: don't park
            st.busy = True
            susp = Suspension(self, st, stack, exc, unhandled)
            st.suspension = susp
            self.tracer.set_mode(st, StepMode.NONE)
            self.tracer.clear_pause(st)
            halting, self.halted = not self.halted, True
        if halting:
            self.tracer.refresh()  # other threads must see their next line

        if reason is not None:
            body = {"reason": reason, "threadId": st.id, "allThreadsStopped": True}
            if hit_ids:
                body["hitBreakpointIds"] = hit_ids
            if exc is not None:
                body["text"] = type(exc).__qualname__
                body["description"] = str(exc)
            self.send(event("stopped", body))

        try:
            susp.run()
        finally:
            with self.pump.cond:
                st.suspension = None
            for request, _ in susp.close():
                self.send(error_response(request, "thread was resumed"))
            st.busy = False

        if reason is not None:
            self.send(event("continued", {"threadId": st.id, "allThreadsContinued": True}))
        # Stepping needs the locations silenced with DISABLE back.
        self.tracer.refresh(restart=st.mode is not StepMode.NONE)

    def resume(self, susp: Suspension, mode: StepMode, step_frame=None, single_thread: bool = False) -> None:
        """Resume `susp` (stepping or not) and, unless single_thread, all
        other suspended threads (they just run). With single_thread the
        others stay parked, but threads still running no longer park."""
        with self.pump.cond:
            self.halted = False
            if not single_thread:
                for st in self.tracer.threads.values():
                    if st.suspension is not None and st.suspension is not susp:
                        st.suspension.resume(StepMode.NONE)
            susp.resume(mode, step_frame)
            self.pump.cond.notify_all()

    def on_uncaught(self, exc: BaseException, st: ThreadState) -> None:
        if self.breakpoints.break_uncaught and st.tracked and not self.detached:
            stack = traceback_stack(exc.__traceback__)
            if stack:
                self.suspend(st, stack, "exception", exc=exc, unhandled=True)

    # ------------------------------------------------------ session state

    def set_configured(self) -> None:
        self.configured = True
        self.pump.notify()

    def detach(self) -> None:
        """Client gone (or disconnect): stop debugging, let everything run."""
        self.detached = True
        self.breakpoints.clear()
        for st in list(self.tracer.threads.values()):
            self.tracer.clear_pause(st)
            if st.suspension is None:
                self.tracer.set_mode(st, StepMode.NONE)  # was stepping
        self._resume_all()
        self.tracer.refresh()

    def terminate(self) -> None:
        """Every user thread raises SystemExit at its next line."""
        self.terminating = True
        self._resume_all()
        self.tracer.refresh()

    def _resume_all(self) -> None:
        with self.pump.cond:
            self.configured = True
            self.halted = False
            for st in list(self.tracer.threads.values()):
                if st.suspension is not None:
                    st.suspension.resume(StepMode.NONE)
            self.pump.cond.notify_all()
