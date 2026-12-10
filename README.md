# swatter

A framework for writing DAP debuggers on `sys.monitoring` (Python 3.12+).
The same code serves multi-threaded runtimes (regular CPython) and
single-threaded ones (WASM).

## Installing

`pip install .` (Python 3.12+, no dependencies).

## Tests

```
python -m unittest discover tests     # or: pytest tests
```

Plain Python, no client or runtime needed: `tests/client.py` is a scripted
DAP client providing `send` / `recv`. Every scenario runs in
`SingleThreadedTest` and `MultiThreadedTest`; the latter adds the scenarios
that need several threads (breakpoint in a worker, pause, all-stop,
`singleThread` continue, untracked thread). `test_kernel_session` drives a
toy Jupyter kernel (`tests/kernel_sim.py`) in both modes, as do the tests of
idle references and of requests added by the embedder.

## Usage

The embedder only provides the I/O:

```python
from swatter import Debugger

debugger = Debugger(
    send,           # send(message: dict) -> None: deliver a response / event
    recv,           # recv() -> dict | None: block for the next request; EOFError when closed
    threaded=True,  # False on a single-threaded runtime
)
debugger.run_file("main.py")      # or run_code(code, globals)
```

* `threaded=True`: `recv()` is called in a loop by a reader thread the
  debugger starts. Wrap a socket, pipe, queue, ...
* `threaded=False`: there is no other thread, so `recv()` is only called by
  the debuggee's thread while it waits (before `configurationDone`, or while
  stopped). It must block that thread until a request arrives, e.g. through
  JSPI (`pyodide.ffi.run_sync`) or `Atomics.wait` in a Web Worker. Requests
  sent while the program runs are read at its next stop, so `pause` can't
  interrupt a running program.

## Embedding in an interactive host

A host that runs code itself (a REPL, a notebook, a Jupyter kernel, an
application with an embedded interpreter) keeps the debug session open
across the pieces of code it runs:

```python
debugger = Debugger(send, recv, threaded=..., hidden_paths=[host_dir])
debugger.start(user_ns)          # begin: code run from now on stops on breakpoints
debugger.handle(request)         # push each DAP request (initialize, setBreakpoints, ...)
...                              # run code as usual
debugger.stop()                  # on disconnect; start() again for a new session
```

* **Pushed requests.** `handle(request)` can be called from any thread; the
  replies go through `send()` before it returns. Requests that need a
  stopped thread are run by that thread.
* **Multi-threaded host** (native): `recv` can be `None`. The thread that
  receives the requests calls `untrack_thread()` once, then pushes every
  request with `handle()`, including while the code is stopped.
* **Single-threaded host** (WASM): push requests with `handle()` while no
  code is stopped. While it is stopped, its thread is parked in the
  debugger and calls `recv()`: the host must deliver the next request there
  (e.g. resolve the promise `recv()` waits on with JSPI) instead of calling
  into Python. A pending `recv()` tells the host which of the two to do. If
  the host must process the request itself first (as the xeus-python
  Jupyter kernel does), `recv()` can push it with `handle()` and return
  `None`: requests about the stopped thread then run right away, on it, so
  the host can wait for the response before `recv()` returns.
* **`hidden_paths`**: the host's own code is treated like the debugger's:
  never stopped in and not shown in stacks. A step that leaves user code
  into hidden code goes on until user code runs again: e.g. the next
  statement of a Jupyter cell (IPython runs each one as separate code), or
  the next piece of code the host runs.

## Layout

| Module | Responsibility |
|---|---|
| `pump.py` | **The only multi/single-threaded difference.** `wait_until(pred)`: sleep while the reader thread works, or call `recv()` and handle requests yourself. |
| `session.py` | `Debugger`: wiring, request routing, `suspend()`, run / detach / terminate. |
| `context.py` | The handler API: `Context` (frames, evaluation, references, variables) and `RunOn` (which thread runs a handler). |
| `commands.py` | The built-in handlers, one per DAP request, each registered with its `RunOn`. |
| `suspension.py` | Reference owners: a parked thread (`Suspension`: wait loop, mailbox, references valid while parked) or the session (references made while nothing is stopped). |
| `tracer.py` | `sys.monitoring` callbacks, per-thread stepping state, deciding when to stop. |
| `breakpoints.py` | Line/function/exception breakpoints, conditions, hit counts, logpoints. |
| `variables.py` | Resolvers: children of dicts, sequences, sets, objects; `setVariable`. |
| `frames.py` | Stacks, "is this our code", evaluating in a frame, writing locals back. |

## Request flow

```
recv() ─▶ Pump ─▶ Debugger.handle
                  ├─ RunOn.RECEIVER, or nothing stopped ─▶ run now
                  ├─ about the current thread, stopped ─▶ run now (single-threaded)
                  └─ about another stopped thread ─▶ Suspension.mailbox ─▶ run by the parked thread
user code ─▶ Tracer callback ─▶ Debugger.suspend ─▶ Suspension.run()   (wait loop)
```

Multi-threaded: a reader thread does `recv → handle` forever; parked threads
sleep on a condition until their mailbox has work. Single-threaded: the
parked thread itself does `recv → handle`, running requests about itself
right away, until it is resumed.

## Adding requests

Embedders add requests (or replace built-in ones) without touching the
framework, e.g. the Jupyter debug protocol's `inspectVariables` or
`richInspectVariables`:

```python
from swatter import Context, DebugError, RunOn

def rich_inspect(ctx: Context, args: dict) -> dict:
    value = ctx.evaluate(args["variableName"], args.get("frameId"))
    return {"data": {"text/plain": repr(value)}}

debugger.add_request("richInspectVariables", rich_inspect, RunOn.STOPPED_THREAD_IF_ANY)
debugger.capabilities["supportsSomething"] = True   # sent in the initialize response
```

A handler returns the response body, or raises `DebugError` for a failed
response. `RunOn` says where it runs:

| `RunOn` | Runs on |
|---|---|
| `RECEIVER` (default) | the thread that received the request |
| `STOPPED_THREAD` | the stopped thread designated by `threadId`, `frameId` or `variablesReference`; error if none |
| `STOPPED_THREAD_IF_ANY` | that stopped thread if the arguments designate one, else the receiver |

Only the stopped thread may touch its frames, hence `RunOn`. The thread is
found from the arguments `threadId`, `frameId` or `variablesReference`, or
from the one named by `add_request(..., designated_by="srcFrameId")`.

`debugger.initialized_after` names the request after whose response the
`initialized` event is sent (`"initialize"` by default; clients modelled on
debugpy, like the Jupyter kernels based on xeus, expect `"attach"`).

`Context` gives a handler: `frame(frame_id)`, `evaluate(expression,
frame_id=None)`, `reference(value)` / `describe(name, value)` (DAP variables,
expandable with the built-in `variables` request), `user_namespace`,
`stopped` and `debugger`.

References (`frameId`, `variablesReference`) made about a stopped thread are
valid until it resumes. Those made while nothing is stopped (e.g. `evaluate`
without frame, `inspectVariables`) stay valid until
`debugger.release_references()`, which an interactive host calls before
running new code (e.g. a Jupyter kernel, before each cell).

## Stepping

`next` / `stepOut` continue in the caller when the current frame returns.
When that caller is hidden or library code (stdlib, site-packages), the step
goes on until the next line of user code: e.g. the next statement of a
Jupyter cell, which IPython runs as separate code.

## All-stop

When a thread stops (breakpoint, step, pause, exception), every other user
thread parks at the next line of user code it runs (not in the standard
library or installed packages, where it could hold locks others need),
without sending a `stopped` event, and can be inspected like the stopped
one. `continue` / `next` / `stepIn` / `stepOut` resume every thread unless
the request has `singleThread: true`. A thread blocked in C code (sleep,
lock, I/O) only parks once it returns to Python, so until then `stackTrace`
on it fails with "thread is not suspended".

## Untracked threads

`debugger.untrack_thread(thread=None)` (default: the calling thread) makes a
thread invisible to the debugger: it never stops (breakpoints, steps,
exceptions, all-stop) and is not listed in `threads`. Use it for the
embedder's own threads that must keep running while the program is stopped,
e.g. the thread receiving the debug requests, which may run Python code
during a debug session (the control channel of a Jupyter kernel).
`track_thread()` undoes it. `thread` is a started `threading.Thread` or a
thread ident, so threads created in C/C++ can untrack themselves by calling
it from their first Python call.
