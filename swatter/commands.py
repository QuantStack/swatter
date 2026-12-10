"""Built-in DAP request handlers.

Each handler is ``handler(ctx: Context, args) -> body`` and is registered
with the thread it must run on (RunOn, see context.py). Every Debugger starts
with a copy of BUILTIN; embedders add or replace handlers with
Debugger.add_request.
"""

from __future__ import annotations

import os
import re
import traceback
from typing import Callable, Optional

from .context import Context, RunOn
from .frames import assign, canonical, evaluate as eval_in_frame
from .protocol import DebugError
from .tracer import StepMode
from .variables import Node, children, set_child

Handler = Callable[[Context, dict], Optional[dict]]
BUILTIN: dict[str, tuple[Handler, RunOn]] = {}


def builtin(name: str, run_on: RunOn = RunOn.RECEIVER):
    def register(fn):
        BUILTIN[name] = (fn, run_on)
        return fn
    return register


# ------------------------------------------------------- session & config

CAPABILITIES = {
    "supportsConfigurationDoneRequest": True,
    "supportsConditionalBreakpoints": True,
    "supportsHitConditionalBreakpoints": True,
    "supportsLogPoints": True,
    "supportsFunctionBreakpoints": True,
    "supportsSetVariable": True,
    "supportsSetExpression": True,
    "supportsEvaluateForHovers": True,
    "supportsExceptionInfoRequest": True,
    "supportsCompletionsRequest": True,
    "supportsTerminateRequest": True,
    "supportsDelayedStackTraceLoading": True,
    "supportsSingleThreadExecutionRequests": True,
    "exceptionBreakpointFilters": [
        {"filter": "raised", "label": "Raised Exceptions", "default": False},
        {"filter": "uncaught", "label": "Uncaught Exceptions", "default": True},
    ],
}


@builtin("initialize")
def initialize(ctx: Context, args):
    return ctx.debugger.capabilities


@builtin("launch")
@builtin("attach")
def launch_or_attach(ctx: Context, args):
    return {}  # the host decides what runs (Debugger.run_file / run_code / start)


@builtin("configurationDone")
def configuration_done(ctx: Context, args):
    ctx.debugger.set_configured()


@builtin("disconnect")
def disconnect(ctx: Context, args):
    if args.get("terminateDebuggee"):
        ctx.debugger.terminate()
    else:
        ctx.debugger.detach()


@builtin("terminate")
def terminate(ctx: Context, args):
    ctx.debugger.terminate()


# ------------------------------------------------------------ breakpoints

def _bp_body(bps, source=None):
    # Clients rely on the source of each breakpoint even though DAP makes it
    # optional (JupyterLab displays breakpoint.source.path). Send the source
    # of the request back as is: the client matches it with its own path.
    return {"breakpoints": [{"id": bp.id, "verified": True,
                             **({"line": bp.line} if bp.line else {}),
                             **({"source": source} if source else {})}
                            for bp in bps]}


@builtin("setBreakpoints")
def set_breakpoints(ctx: Context, args):
    d = ctx.debugger
    bps = d.breakpoints.set_lines(canonical(args["source"]["path"]), args.get("breakpoints", []))
    d.tracer.refresh()
    return _bp_body(bps, args["source"])


@builtin("setFunctionBreakpoints")
def set_function_breakpoints(ctx: Context, args):
    d = ctx.debugger
    bps = d.breakpoints.set_functions(args.get("breakpoints", []))
    d.tracer.refresh()
    return _bp_body(bps)


@builtin("setExceptionBreakpoints")
def set_exception_breakpoints(ctx: Context, args):
    d = ctx.debugger
    filters = args.get("filters", [])
    d.breakpoints.set_exception_filters(filters)
    d.tracer.refresh(restart=False)
    return {"breakpoints": [{"verified": True} for _ in filters]}


# --------------------------------------------------------- threads & run

@builtin("threads")
def threads(ctx: Context, args):
    return {"threads": [{"id": st.id, "name": st.name} for st in ctx.debugger.tracer.user_threads()]}


@builtin("pause")
def pause(ctx: Context, args):
    tracer = ctx.debugger.tracer
    if args.get("threadId") is None:
        targets = tracer.user_threads()
    else:
        st = tracer.by_id(args["threadId"])
        if st is None:
            raise DebugError(f"unknown thread {args['threadId']}")
        targets = [st]
    for st in targets:
        tracer.pause(st)


# Resuming one thread resumes them all, unless the client asks for
# "singleThread" (the other threads then stay parked).

@builtin("continue", RunOn.STOPPED_THREAD)
def continue_(ctx: Context, args):
    single = bool(args.get("singleThread"))
    ctx.debugger.resume(ctx.suspension, StepMode.NONE, single_thread=single)
    return {"allThreadsContinued": not single}


@builtin("next", RunOn.STOPPED_THREAD)
def next_(ctx: Context, args):
    susp = ctx.suspension
    ctx.debugger.resume(susp, StepMode.OVER, susp.stack[0][0], bool(args.get("singleThread")))


@builtin("stepIn", RunOn.STOPPED_THREAD)
def step_in(ctx: Context, args):
    ctx.debugger.resume(ctx.suspension, StepMode.INTO, single_thread=bool(args.get("singleThread")))


@builtin("stepOut", RunOn.STOPPED_THREAD)
def step_out(ctx: Context, args):
    susp = ctx.suspension
    ctx.debugger.resume(susp, StepMode.OUT, susp.stack[0][0], bool(args.get("singleThread")))


# ------------------------------------------------------------ inspection

@builtin("stackTrace", RunOn.STOPPED_THREAD)
def stack_trace(ctx: Context, args):
    susp = ctx.suspension
    start = args.get("startFrame") or 0
    levels = args.get("levels") or len(susp.stack)
    frames = [
        {"id": susp.frame_ids[i], "name": frame.f_code.co_qualname, "line": line, "column": 1,
         "source": {"path": frame.f_code.co_filename, "name": os.path.basename(frame.f_code.co_filename)}}
        for i, (frame, line) in enumerate(susp.stack)
    ]
    return {"stackFrames": frames[start:start + levels], "totalFrames": len(frames)}


@builtin("scopes", RunOn.STOPPED_THREAD)
def scopes(ctx: Context, args):
    frame = ctx.frame(args["frameId"])
    result = [{"name": "Locals", "variablesReference": ctx.owner.ref(Node("locals", frame)), "expensive": False}]
    if frame.f_locals is not frame.f_globals:
        result.append({"name": "Globals", "variablesReference": ctx.owner.ref(Node("globals", frame)),
                       "expensive": False})
    return {"scopes": result}


@builtin("variables", RunOn.STOPPED_THREAD_IF_ANY)
def variables(ctx: Context, args):
    node = ctx.owner.node(args["variablesReference"])
    return {"variables": [ctx.describe(n, v, e, node.frame) for n, v, e in children(node)]}


def _value_body(var: dict) -> dict:
    return {k: var[k] for k in ("value", "type", "variablesReference")}


@builtin("setVariable", RunOn.STOPPED_THREAD_IF_ANY)
def set_variable(ctx: Context, args):
    node = ctx.owner.node(args["variablesReference"])
    value = eval_in_frame(args["value"], node.frame, ctx.user_namespace)
    set_child(node, args["name"], value)
    return _value_body(ctx.describe(args["name"], value, "", node.frame))


@builtin("setExpression", RunOn.STOPPED_THREAD_IF_ANY)
def set_expression(ctx: Context, args):
    frame_id = args.get("frameId")
    frame = ctx.frame(frame_id) if frame_id is not None else None
    value = ctx.evaluate(args["value"], frame_id)
    assign(args["expression"], value, frame, ctx.user_namespace)
    return _value_body(ctx.describe(args["expression"], value, args["expression"], frame))


@builtin("evaluate", RunOn.STOPPED_THREAD_IF_ANY)
def evaluate(ctx: Context, args):
    frame_id = args.get("frameId")
    frame = ctx.frame(frame_id) if frame_id is not None else None
    expression = args["expression"]
    value = ctx.evaluate(expression, frame_id, allow_exec=args.get("context") == "repl")
    var = ctx.describe(expression, value, expression, frame)
    return {"result": var["value"], "type": var["type"], "variablesReference": var["variablesReference"]}


@builtin("completions", RunOn.STOPPED_THREAD_IF_ANY)
def completions(ctx: Context, args):
    import rlcompleter

    frame = ctx.frame(args["frameId"]) if args.get("frameId") is not None else None
    namespace = dict(frame.f_globals) if frame else dict(ctx.user_namespace)
    if frame:
        namespace.update(frame.f_locals)
    text = args["text"][: args.get("column", len(args["text"]) + 1) - 1]
    token = re.search(r"[\w.]*$", text).group(0)
    completer = rlcompleter.Completer(namespace)
    labels = []
    while len(labels) < 200 and (match := completer.complete(token, len(labels))) is not None:
        labels.append(match)
    return {"targets": [{"label": m.rstrip("(").rsplit(".", 1)[-1]} for m in labels]}


@builtin("exceptionInfo", RunOn.STOPPED_THREAD)
def exception_info(ctx: Context, args):
    susp = ctx.suspension
    exc = susp.exc
    if exc is None:
        raise DebugError("thread is not stopped on an exception")
    name = type(exc).__qualname__
    return {
        "exceptionId": name,
        "description": str(exc),
        "breakMode": "unhandled" if susp.unhandled else "always",
        "details": {"typeName": name, "message": str(exc),
                    "stackTrace": "".join(traceback.format_exception(exc))},
    }


@builtin("source")
def source(ctx: Context, args):
    path = (args.get("source") or {}).get("path")
    if not path:
        raise DebugError("source has no path")
    with open(path, encoding="utf-8") as f:
        return {"content": f.read()}
