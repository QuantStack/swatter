"""The API offered to request handlers, built-in or added by the embedder
(Debugger.add_request).

A handler is ``handler(ctx: Context, args: dict) -> Optional[dict]``: it
returns the response body, or raises DebugError for a failed response.
``RunOn`` says on which thread it runs.
"""

from __future__ import annotations

import enum
from types import FrameType
from typing import TYPE_CHECKING, Any, Optional

from .frames import evaluate as eval_in_frame
from .protocol import DebugError
from .suspension import RefOwner, Suspension
from .variables import Node, has_children, safe_repr

if TYPE_CHECKING:
    from .session import Debugger


class RunOn(enum.Enum):
    # The thread that received the request (reader thread, the embedder's
    # thread calling handle(), or the stopped thread when single-threaded).
    RECEIVER = "receiver"
    # The stopped thread the arguments designate (threadId, frameId or
    # variablesReference): only it may touch its frames. Error if none.
    STOPPED_THREAD = "stopped thread"
    # The designated stopped thread if there is one, else the receiver
    # (e.g. evaluate without frameId, or variables of an idle reference).
    STOPPED_THREAD_IF_ANY = "stopped thread if any"


class Context:
    """What a handler can use while answering one request.

    References created here (``reference``, ``describe``) belong to the
    stopped thread the request is about, and stay valid until it resumes;
    or, when nothing is stopped, to the session, and stay valid until
    ``Debugger.release_references()``.
    """

    def __init__(self, debugger: Debugger, owner: RefOwner):
        self.debugger = debugger
        self.owner = owner  # internal (built-in handlers)

    @property
    def user_namespace(self) -> dict:
        """Where evaluations without a frame run (the kernel's user namespace)."""
        return self.debugger.user_namespace

    @property
    def stopped(self) -> bool:
        """Is this request about a stopped thread (and running on it)?"""
        return isinstance(self.owner, Suspension)

    @property
    def suspension(self) -> Suspension:
        """Internal (built-in handlers): the stopped thread's state."""
        if not isinstance(self.owner, Suspension):
            raise DebugError("thread is not suspended")
        return self.owner

    def frame(self, frame_id: int) -> FrameType:
        """The frame a frameId (from stackTrace) designates."""
        return self.owner.frame(frame_id)

    def evaluate(self, expression: str, frame_id: Optional[int] = None, allow_exec: bool = False) -> Any:
        """eval() in a frame, or in the user namespace without frame_id.
        With allow_exec, statements are executed (and None is returned)."""
        frame = self.frame(frame_id) if frame_id is not None else None
        return eval_in_frame(expression, frame, self.user_namespace, allow_exec)

    def reference(self, value: Any, evaluate_name: str = "", frame: Optional[FrameType] = None) -> int:
        """A variablesReference to expand `value` (0 if it has no children).
        `frame`: where setVariable evaluates new values for its children."""
        if not has_children(value):
            return 0
        return self.owner.ref(Node("value", frame, value, evaluate_name))

    def describe(self, name: str, value: Any, evaluate_name: str = "", frame: Optional[FrameType] = None) -> dict:
        """A DAP Variable for `value`, expandable through a reference."""
        return {
            "name": name,
            "value": safe_repr(value),
            "type": type(value).__name__,
            "evaluateName": evaluate_name,
            "variablesReference": self.reference(value, evaluate_name, frame),
        }
