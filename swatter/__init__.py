"""A framework for DAP debuggers built on sys.monitoring.

The same code serves multi-threaded runtimes (regular CPython) and
single-threaded ones (WASM); the embedder only provides ``send``/``recv``
and says which kind of runtime it is (see Debugger). It can add its own
requests (Debugger.add_request), written against Context.
"""

from .context import Context, RunOn
from .protocol import DebugError
from .session import Debugger

__all__ = ["Debugger", "Context", "RunOn", "DebugError"]
