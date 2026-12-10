"""The request pump: the ONLY place where multi-threaded and single-threaded
debuggers differ.

Every thread that needs something from the client (the main thread waiting
for ``configurationDone``, a suspended thread waiting for its next command)
calls ``wait_until(predicate)``:

* multi-threaded: a reader thread calls ``recv()`` and handles requests;
  waiting threads sleep on a condition variable until the predicate holds.
* single-threaded (e.g. WASM): there is no reader thread; the waiting thread
  calls ``recv()`` and handles requests itself until the predicate holds.

Handling a request is the same code in both cases (``Debugger.handle``).
The embedder may also push requests itself by calling ``Debugger.handle``
(e.g. a kernel's control channel); ``recv`` is then optional when
multi-threaded, and only used while waiting when single-threaded.
"""

from __future__ import annotations

import threading
from typing import Callable, Optional

# Blocks for the next request; raises EOFError when closed. Returns None when
# it dispatched the request itself (e.g. through Debugger.handle, after its
# own processing): the waiting thread then just re-checks what it waits for.
Recv = Callable[[], Optional[dict]]


class Pump:
    def __init__(self, recv: Optional[Recv], threaded: bool, handle: Callable[[dict], None], on_closed: Callable[[], None]):
        self._recv = recv
        self.threaded = threaded
        self._handle = handle
        self._on_closed = on_closed
        self._closed = False
        self._reading = False
        # Guards all debugger state shared between threads. Reentrant.
        self.cond = threading.Condition()
        # Threads created by the debugger itself: never traced.
        self.internal_idents: set[int] = set()

    def start(self) -> None:
        """Start the reader thread, if there is one to start (idempotent)."""
        if self.threaded and self._recv is not None and not self._reading:
            self._reading = True
            threading.Thread(target=self._read_forever, name="swatter.reader", daemon=True).start()

    def wait_until(self, predicate: Callable[[], bool]) -> None:
        if self.threaded:
            with self.cond:
                self.cond.wait_for(lambda: predicate() or self._closed)
        else:
            while not predicate() and self._read_one():
                pass

    def notify(self) -> None:
        with self.cond:
            self.cond.notify_all()

    def _read_forever(self) -> None:
        self.internal_idents.add(threading.get_ident())
        while self._read_one():
            pass

    def _read_one(self) -> bool:
        if self._closed:
            return False
        try:
            request = self._recv()
        except EOFError:
            self._on_closed()
            with self.cond:
                self._closed = True
                self.cond.notify_all()
            return False
        if request is not None:
            self._handle(request)
        return True
