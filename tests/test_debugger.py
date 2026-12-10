"""Scenario tests, run against a single-threaded debugger (requests read by
the debuggee's thread, as in WASM) and a multi-threaded one (requests read
by a reader thread, as in regular CPython).

Run with: python -m unittest discover tests   (or pytest tests)
"""

import os
import sys
import threading
import time
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))

from swatter import Debugger, RunOn  # noqa: E402
import client  # noqa: E402
from client import ScriptedClient, WaitFor  # noqa: E402
import kernel_sim  # noqa: E402

TARGET = os.path.join(HERE, "target.py")
THREADS = os.path.join(HERE, "target_threads.py")
VARS = os.path.join(HERE, "target_vars.py")
EXC = os.path.join(HERE, "target_exc.py")
ALLSTOP = os.path.join(HERE, "target_allstop.py")
CONTROL = os.path.join(HERE, "target_control.py")
CELL1 = os.path.join(HERE, "cell-1.py")  # cells: no file needed
CELL2 = os.path.join(HERE, "cell-2.py")


# ------------------------------------------------------------------ DSL

def req(command, **arguments):
    return {"command": command, "arguments": arguments}


def bps(path, *lines, **options):
    return req("setBreakpoints", source={"path": path}, breakpoints=[{"line": l, **options} for l in lines])


def on_stop(command, **arguments):
    """Request about the thread of the last 'stopped' event."""
    return lambda t: req(command, threadId=t.last("event", "stopped")["body"]["threadId"], **arguments)


def on_top_frame(command, **arguments):
    return lambda t: req(command, frameId=t.last("response", "stackTrace")["body"]["stackFrames"][0]["id"], **arguments)


def stopped():
    """Wait for a stop, then fetch its stack."""
    return [WaitFor("event", "stopped"), on_stop("stackTrace"), WaitFor("response", "stackTrace")]


def call(command, **arguments):
    """Send a request and wait for its response (needed when multi-threaded)."""
    return [req(command, **arguments), WaitFor("response", command)]


def locals_of_top_frame():
    return [on_top_frame("scopes"), WaitFor("response", "scopes"),
            lambda t: req("variables", variablesReference=t.last("response", "scopes")["body"]["scopes"][0]["variablesReference"]),
            WaitFor("response", "variables")]


def expand(name):
    """Expand the variable `name` from the last variables response."""
    def make(t):
        for var in t.last("response", "variables")["body"]["variables"]:
            if var["name"] == name:
                return req("variables", variablesReference=var["variablesReference"])
        raise AssertionError(f"no variable {name}")
    return [make, WaitFor("response", "variables")]


def evaluate(expression, **arguments):
    return [on_top_frame("evaluate", expression=expression, **arguments), WaitFor("response", "evaluate")]


def run(path, script, threaded):
    t = ScriptedClient([req("initialize")] + script, threaded=threaded)
    Debugger(t.send, t.recv, threaded=threaded).run_file(path)
    assert t.events("terminated"), "program did not terminate"
    return t


def stop_lines(t):
    return [r["body"]["stackFrames"][0]["line"] for r in t.responses("stackTrace")]


def top_names(t):
    return [r["body"]["stackFrames"][0]["name"] for r in t.responses("stackTrace")]


def last_vars(t):
    return {v["name"]: v["value"] for v in t.last("response", "variables")["body"]["variables"]}


def results(t):
    return [r["body"].get("result") if r["success"] else r["message"] for r in t.responses("evaluate")]


def after(seconds, step):
    """Wait a bit (in the client) before sending `step`."""
    def make(t):
        time.sleep(seconds)
        return step(t) if callable(step) else step
    return make


def on_thread(name, command, **arguments):
    """Request about the thread called `name` (from the last threads response)."""
    def make(t):
        threads = t.last("response", "threads")["body"]["threads"]
        return req(command, threadId=next(th["id"] for th in threads if th["name"] == name), **arguments)
    return make


class KernelHarness:
    """A kernel embedding the debugger. It pushes requests with handle()
    while no cell is stopped. While a cell is stopped, requests come from
    `script`: through recv() when single-threaded, or pushed by the kernel's
    control thread when multi-threaded (the debugger then has no recv)."""

    def __init__(self, script, threaded):
        self.kernel = kernel_sim.Kernel()
        self.client = ScriptedClient(script, threaded=threaded)
        # Everything above the cells is the kernel: here, kernel_sim and the test harness.
        self.debugger = Debugger(self.client.send, None if threaded else self.client.recv, threaded=threaded,
                                 hidden_paths=[kernel_sim.__file__, __file__, client.__file__])
        self._control = None
        if threaded:
            self._control = threading.Thread(target=self._control_loop, name="control")
            self._control.start()

    def _control_loop(self):
        self.debugger.untrack_thread()
        while (request := self.client.recv())["command"] != "disconnect":
            self.debugger.handle(request)

    def push(self, command, **arguments) -> dict:
        """Send a request while no cell is stopped; return its response."""
        self.debugger.handle({"seq": 0, "type": "request", **req(command, **arguments)})
        return self.client.last("response", command)

    def start(self, breakpoints=()):
        """A client session: start, initialize, breakpoints [(path, line)], configurationDone."""
        self.debugger.start(self.kernel.user_ns)
        self.push("initialize")
        for path in {p for p, _ in breakpoints}:
            self.push("setBreakpoints", source={"path": path},
                      breakpoints=[{"line": line} for p, line in breakpoints if p == path])
        self.push("configurationDone")

    def run_cell(self, source, path):
        self.debugger.release_references()  # as a kernel does before each cell
        self.kernel.run_cell(source, path)

    def close(self):
        self.debugger.stop()
        if self._control is not None:
            self._control.join()


# ------------------------------------------------------------------ tests

class Scenarios:
    """Scenarios valid for both kinds of debugger (mixed into the TestCases)."""

    threaded: bool

    def debug(self, path, script):
        return run(path, script, self.threaded)

    def test_breakpoint_continue(self):
        t = self.debug(TARGET, [bps(TARGET, 8), req("configurationDone")]
                       + [*stopped(), on_stop("continue")] * 3)
        assert stop_lines(t) == [8, 8, 8]

    def test_stepping(self):
        t = self.debug(TARGET, [bps(TARGET, 8), req("configurationDone"),
                                *stopped(), on_stop("stepIn"),   # 8 -> into add
                                *stopped(), on_stop("next"),     # 2 -> 3
                                *stopped(), on_stop("next"),     # 3 -> back in main: loop header
                                *stopped(), on_stop("next"),     # 7 -> 8
                                *stopped(), on_stop("next"),     # 8 -> over add() -> 7
                                *stopped(), on_stop("stepIn"),   # 7 -> 8
                                *stopped(), on_stop("stepIn"),   # 8 -> 2
                                *stopped(), on_stop("stepOut"),  # back in main -> 7
                                *stopped(), bps(TARGET), on_stop("continue")])
        assert stop_lines(t) == [8, 2, 3, 7, 8, 7, 8, 2, 7]
        assert top_names(t) == ["main", "add", "add", "main", "main", "main", "main", "add", "main"]

    def test_function_breakpoint(self):
        t = self.debug(TARGET, [req("setFunctionBreakpoints", breakpoints=[{"name": "add"}]), req("configurationDone")]
                       + [*stopped(), on_stop("continue")] * 3)
        assert top_names(t) == ["add"] * 3

    def test_condition_hit_condition_and_logpoint(self):
        t = self.debug(TARGET, [req("setBreakpoints", source={"path": TARGET},
                                    breakpoints=[{"line": 8, "condition": "i > 0", "hitCondition": "2"},
                                                 {"line": 2, "logMessage": "a={a} b={b}"}]),
                                req("configurationDone"),
                                *stopped(), *evaluate("i"), on_stop("continue"),
                                WaitFor("event", "exited")])  # multi-threaded: don't disconnect early
        assert len(t.events("stopped")) == 1
        assert results(t) == ["2"]  # 2nd hit where i > 0
        logs = [e["body"]["output"] for e in t.events("output")]
        assert logs == ["a=0 b=0\n", "a=0 b=1\n", "a=1 b=2\n"]

    def test_nested_variables(self):
        t = self.debug(VARS, [bps(VARS, 10), req("configurationDone"), *stopped(),
                              *locals_of_top_frame(), *expand("data"), *expand("'langs'"), on_stop("continue")])
        first, data, langs = (r["body"]["variables"] for r in t.responses("variables"))
        assert [v["name"] for v in first] == ["data", "count"]
        assert first[1]["value"] == "3" and first[1]["variablesReference"] == 0
        assert first[0]["variablesReference"] > 0
        assert [v["name"] for v in data] == ["len()", "'name'", "'langs'", "'where'"]
        assert {v["name"]: v["value"] for v in langs} == {"len()": "2", "0": "'en'", "1": "'fr'"}
        assert langs[1]["evaluateName"] == "data['langs'][0]"
        # objects expand to their attributes
        where = next(v for v in data if v["name"] == "'where'")
        assert where["variablesReference"] > 0

    def test_object_attributes(self):
        t = self.debug(VARS, [bps(VARS, 10), req("configurationDone"), *stopped(),
                              *locals_of_top_frame(), *expand("data"), *expand("'where'"), on_stop("continue")])
        assert last_vars(t) == {"x": "1", "y": "2"}

    def test_set_variable(self):
        def set_local(name, value):  # in the Locals scope
            return [lambda t: req("setVariable", name=name, value=value,
                                  variablesReference=t.last("response", "scopes")["body"]["scopes"][0]["variablesReference"]),
                    WaitFor("response", "setVariable")]

        def set_child_of(parent, name, value):  # parent: a variable of the last variables response
            def make(t):
                ref = next(v for v in t.last("response", "variables")["body"]["variables"] if v["name"] == parent)
                return req("setVariable", variablesReference=ref["variablesReference"], name=name, value=value)
            return [make, WaitFor("response", "setVariable")]

        t = self.debug(VARS, [bps(VARS, 10), req("configurationDone"), *stopped(),
                              *locals_of_top_frame(), *set_local("count", "10"), *set_child_of("data", "'name'", "'Bob'"),
                              *evaluate("(count, data['name'])"), on_stop("continue")])
        assert all(r["success"] for r in t.responses("setVariable")), t.responses("setVariable")
        assert results(t) == ["(10, 'Bob')"]

    def test_evaluate_repl_and_errors(self):
        t = self.debug(TARGET, [bps(TARGET, 8), req("configurationDone"), *stopped(),
                                *evaluate("zz = i + 40", context="repl"),
                                *evaluate("zz"),
                                *evaluate("add(10, 20)"),        # calls user code: must not stop at bp
                                *evaluate("undefined_name"),
                                bps(TARGET), on_stop("continue")])
        r = results(t)
        assert r[1:3] == ["40", "30"]
        assert "NameError" in r[3]
        assert len(t.events("stopped")) == 1

    def test_completions(self):
        t = self.debug(TARGET, [bps(TARGET, 8), req("configurationDone"), *stopped(),
                                on_top_frame("completions", text="tot", column=4), WaitFor("response", "completions"),
                                bps(TARGET), on_stop("continue")])
        labels = [c["label"] for c in t.last("response", "completions")["body"]["targets"]]
        assert "total" in labels

    def test_exception_raised(self):
        t = self.debug(EXC, [req("setExceptionBreakpoints", filters=["raised"]), req("configurationDone"),
                             *stopped(), on_stop("exceptionInfo"), WaitFor("response", "exceptionInfo"), on_stop("continue"),
                             *stopped(), on_stop("continue")])
        assert stop_lines(t) == [3, 3]
        info = t.last("response", "exceptionInfo")["body"]
        assert (info["exceptionId"], info["description"], info["breakMode"]) == ("ValueError", "bad 5", "always")

    def test_exception_uncaught(self):
        t = self.debug(EXC, [req("setExceptionBreakpoints", filters=["uncaught"]), req("configurationDone"),
                             *stopped(), *locals_of_top_frame(), on_stop("exceptionInfo"), WaitFor("response", "exceptionInfo"),
                             on_stop("next")])  # stepping in dead frames == continue
        assert stop_lines(t) == [3]
        assert [f["name"] for f in t.last("response", "stackTrace")["body"]["stackFrames"]] == ["fail", "main", "<module>"]
        assert last_vars(t) == {"x": "7"}
        assert t.last("response", "exceptionInfo")["body"]["breakMode"] == "unhandled"
        assert "ValueError: bad 7" in "".join(e["body"]["output"] for e in t.events("output"))

    def test_terminate(self):
        t = self.debug(TARGET, [bps(TARGET, 2), req("configurationDone"), *stopped(), req("terminate")])
        assert len(t.events("stopped")) == 1

    def test_requests_without_suspension(self):
        t = self.debug(TARGET, [*call("threads"), *call("stackTrace", threadId=1),
                                *call("evaluate", expression="1 + 1"), req("configurationDone")])
        assert [th["name"] for th in t.last("response", "threads")["body"]["threads"]] == ["MainThread"]
        assert t.last("response", "stackTrace")["success"] is False
        assert results(t) == ["2"]


    def test_kernel_session(self):
        """start() / stop() around cells run by a (hidden) kernel."""
        cell = "x = 1\ny = x + 1\nz = y * 2\n"
        h = KernelHarness([*stopped(), *evaluate("x"), on_stop("next"),  # 2 -> 3
                           *stopped(), on_stop("next"),  # 3 -> out of the cell, through the
                           *stopped(), on_stop("continue"),  # (hidden) kernel, into the next cell
                           *stopped(), on_stop("continue")],  # second session
                          self.threaded)
        h.start(breakpoints=[(CELL1, 2)])
        h.run_cell(cell, CELL1)
        h.push("setBreakpoints", source={"path": CELL1}, breakpoints=[])
        h.run_cell(cell, CELL1)  # no breakpoint, but the step goes on: stops at line 1
        h.push("disconnect")
        h.debugger.stop()

        h.start(breakpoints=[(CELL2, 1)])  # a new client session
        h.run_cell("w = z + 1\n", CELL2)
        h.close()

        client = h.client
        assert stop_lines(client) == [2, 3, 1, 1]
        assert [e["body"]["reason"] for e in client.events("stopped")] == ["breakpoint", "step", "step", "breakpoint"]
        stack = client.responses("stackTrace")[0]["body"]["stackFrames"]
        assert [f["name"] for f in stack] == ["<module>"], "kernel / test frames must be hidden"
        assert results(client) == ["1"]
        assert (h.kernel.user_ns["z"], h.kernel.user_ns["w"]) == (4, 5)
        assert not client.events("terminated")

    def test_set_expression(self):
        def set_expression(expression, value):
            return [on_top_frame("setExpression", expression=expression, value=value),
                    WaitFor("response", "setExpression")]
        t = self.debug(VARS, [bps(VARS, 10), req("configurationDone"), *stopped(),
                              *set_expression("count", "count * 2"),             # a local
                              *set_expression("data['name']", "'Zoe'"),          # a subscript
                              *set_expression("data['where'].x", "42"),          # an attribute
                              *set_expression("globals()['copied']", "count"),   # copyToGlobals
                              *set_expression("1 + 2", "0"),                     # not assignable
                              *evaluate("(count, data['name'], data['where'].x, copied)"),
                              on_stop("continue")])
        replies = t.responses("setExpression")
        assert [r["success"] for r in replies] == [True, True, True, True, False], replies
        assert replies[0]["body"]["value"] == "6"
        assert results(t) == ["(6, 'Zoe', 42, 6)"]

    def test_idle_references(self):
        """Values evaluated while nothing is stopped can be expanded and
        changed, until release_references()."""
        h = KernelHarness([], self.threaded)
        h.start()
        h.run_cell("data = {'a': [1, 2]}\n", CELL1)
        ref = h.push("evaluate", expression="data")["body"]["variablesReference"]
        assert ref > 0
        children = h.push("variables", variablesReference=ref)["body"]["variables"]
        assert [v["name"] for v in children] == ["len()", "'a'"]
        a_ref = children[1]["variablesReference"]
        assert [v["value"] for v in h.push("variables", variablesReference=a_ref)["body"]["variables"]] == ["2", "1", "2"]
        assert h.push("setVariable", variablesReference=a_ref, name="0", value="10")["success"]
        assert h.kernel.user_ns["data"]["a"] == [10, 2]
        h.debugger.release_references()
        stale = h.push("variables", variablesReference=ref)
        assert not stale["success"] and "invalid reference" in stale["message"]
        h.close()

    def test_custom_requests(self):
        """Requests added by the embedder (as xeus-python would add Jupyter's)."""
        calls = []

        def inspect_variables(ctx, args):
            return {"variables": [ctx.describe(name, value, name) for name, value in ctx.user_namespace.items()
                                  if not name.startswith("__")]}

        def rich_inspect(ctx, args):
            calls.append((ctx.stopped, threading.get_ident()))
            return {"data": {"text/plain": repr(ctx.evaluate(args["variableName"], args.get("frameId")))}}

        h = KernelHarness([*stopped(), on_top_frame("richInspectVariables", variableName="x"),
                           WaitFor("response", "richInspectVariables"), on_stop("continue")], self.threaded)
        h.debugger.add_request("inspectVariables", inspect_variables)
        h.debugger.add_request("richInspectVariables", rich_inspect, RunOn.STOPPED_THREAD_IF_ANY)
        h.debugger.capabilities["supportsRichInspection"] = True
        h.start(breakpoints=[(CELL1, 2)])
        h.run_cell("x = [1, 2]\ny = len(x)\n", CELL1)  # stops at line 2

        listed = h.push("inspectVariables")["body"]["variables"]
        assert [v["name"] for v in listed] == ["x", "y"]
        x_ref = listed[0]["variablesReference"]
        assert [v["value"] for v in h.push("variables", variablesReference=x_ref)["body"]["variables"]] == ["2", "1", "2"]
        assert h.push("richInspectVariables", variableName="y")["body"]["data"] == {"text/plain": "2"}
        assert not h.push("nope")["success"]
        h.close()

        assert h.client.last("response", "initialize")["body"]["supportsRichInspection"] is True
        stop_reply = h.client.responses("richInspectVariables")[0]
        assert stop_reply["body"]["data"] == {"text/plain": "[1, 2]"}
        # while stopped: ran on the stopped (main) thread; then on the receiver
        assert calls == [(True, threading.get_ident()), (False, threading.get_ident())]


class ReentrantSendTest(unittest.TestCase):
    def test_request_handled_while_sending(self):
        # The transport answers an event by sending a request, on the same
        # thread and before send() returns: the response must not deadlock.
        sent = []

        def send(msg):
            sent.append(msg)
            if msg.get("event") == "output":
                d.handle({"seq": 1, "type": "request", "command": "threads"})

        d = Debugger(send, threaded=True)
        worker = threading.Thread(target=d.output, args=("hello",), daemon=True)
        worker.start()
        worker.join(5)
        assert not worker.is_alive(), "send() deadlocked"
        assert [m.get("event") or m.get("command") for m in sent] == ["output", "threads"]
        assert sent[1]["success"]


class BreakpointResponseTest(unittest.TestCase):
    def test_set_breakpoints_returns_source(self):
        # Clients (e.g. JupyterLab) read the source of each breakpoint of the
        # response; it must be the one of the request, not a canonical path.
        sent = []
        d = Debugger(sent.append, threaded=True)
        source = {"path": os.path.join(HERE, "..", "tests", "target.py"), "name": "target.py"}
        d.handle({"seq": 1, "type": "request", "command": "setBreakpoints",
                  "arguments": {"source": source, "breakpoints": [{"line": 8}, {"line": 2}]}})
        response = sent[-1]
        assert response["success"]
        assert [(bp["line"], bp["source"]) for bp in response["body"]["breakpoints"]] == [(8, source), (2, source)]

    def test_function_breakpoints_have_no_source(self):
        sent = []
        d = Debugger(sent.append, threaded=True)
        d.handle({"seq": 1, "type": "request", "command": "setFunctionBreakpoints",
                  "arguments": {"breakpoints": [{"name": "add"}]}})
        assert ["source" in bp for bp in sent[-1]["body"]["breakpoints"]] == [False]


class HostDispatchTest(unittest.TestCase):
    """Single-threaded, the way xeus-lite drives it: the host handles events
    synchronously (a "threads" round trip on "stopped"), and recv() pushes
    each request with handle(), waits for its response, and returns None."""

    def test_recv_dispatches_itself(self):
        responses = {}
        events = []
        stopped_threads = []
        pending = []
        seqs = iter(range(1, 1000))

        def call(command, **arguments):
            seq = next(seqs)
            d.handle({"seq": seq, "type": "request", "command": command, "arguments": arguments})
            assert seq in responses, f"no response to {command} before handle() returned"
            reply = responses.pop(seq)
            assert reply["success"], reply
            return reply.get("body") or {}

        def send(msg):
            if msg["type"] == "response":
                responses[msg["request_seq"]] = msg
                return
            events.append(msg["event"])
            if msg["event"] == "stopped":
                stopped_threads[:] = [t["id"] for t in call("threads")["threads"]]
                pending.extend(["inspect", "continue"])

        def recv():
            step = pending.pop(0)
            thread_id = stopped_threads[0]
            if step == "inspect":
                frame = call("stackTrace", threadId=thread_id)["stackFrames"][0]
                results.append((frame["line"], call("evaluate", expression="i", frameId=frame["id"])["result"]))
            else:
                call("continue", threadId=thread_id)
            return None

        results = []
        d = Debugger(send, recv, threaded=False, hidden_paths=[__file__])
        d.start()
        call("initialize")
        call("setBreakpoints", source={"path": TARGET}, breakpoints=[{"line": 8}])
        call("configurationDone")
        with open(TARGET, encoding="utf-8") as f:
            code = compile(f.read(), TARGET, "exec")
        exec(code, {"__name__": "__main__", "print": lambda *a: None})
        d.stop()
        assert results == [(8, "0"), (8, "1"), (8, "2")]
        assert events.count("stopped") == 3 and events.count("continued") == 3
        assert not pending


class SingleThreadedTest(Scenarios, unittest.TestCase):
    threaded = False


class MultiThreadedTest(Scenarios, unittest.TestCase):
    threaded = True

    # Scenarios with several threads: only possible on a multi-threaded runtime.

    def test_breakpoint_in_worker(self):
        t = self.debug(THREADS, [bps(THREADS, 5), req("configurationDone"), *stopped(),
                                 *evaluate("n"), call("threads")[0], WaitFor("response", "threads"),
                                 on_stop("continue")])
        stop = t.events("stopped")[0]["body"]
        threads = {th["id"]: th["name"] for th in t.last("response", "threads")["body"]["threads"]}
        assert threads[stop["threadId"]] == "worker"
        assert top_names(t) == ["work"]
        assert results(t) == ["21"]

    def test_pause(self):
        def pause_spinner(t):
            threads = t.last("response", "threads")["body"]["threads"]
            return req("pause", threadId=next(th["id"] for th in threads if th["name"] == "spinner"))
        t = self.debug(THREADS, [bps(THREADS, 10, logMessage="spinning"), req("configurationDone"),
                                 WaitFor("event", "output"), *call("threads"), pause_spinner,
                                 *stopped(), on_stop("continue")])
        assert t.events("stopped")[0]["body"]["reason"] == "pause"
        # Pause stops at the next line run by that thread: in spin() or in a
        # stdlib function it calls (threading.Event.is_set).
        assert "spin" in [f["name"] for f in t.last("response", "stackTrace")["body"]["stackFrames"]]

    def test_all_stop(self):
        t = self.debug(ALLSTOP, [bps(ALLSTOP, 15), req("configurationDone"), *stopped(),
                                 after(0.1, on_top_frame("evaluate", expression="state['count']")), WaitFor("response", "evaluate"),
                                 after(0.2, on_top_frame("evaluate", expression="state['count']")), WaitFor("response", "evaluate"),
                                 *call("threads"), on_thread("spinner", "stackTrace"), WaitFor("response", "stackTrace"),
                                 on_stop("continue"), WaitFor("response", "continue")])
        stops = t.events("stopped")
        assert len(stops) == 1 and stops[0]["body"]["allThreadsStopped"] is True
        first, second = results(t)
        assert first == second, "spinner kept running while main was stopped"
        assert t.last("response", "stackTrace")["body"]["stackFrames"][0]["name"] == "spin"
        assert t.last("response", "continue")["body"]["allThreadsContinued"] is True
        # terminated (checked by run): the spinner was resumed and main's join() returned

    def test_single_thread_continue(self):
        t = self.debug(ALLSTOP, [bps(ALLSTOP, 15), req("configurationDone"), *stopped(), *call("threads"),
                                 after(0.1, on_stop("continue", singleThread=True)), WaitFor("response", "continue"),
                                 # main now waits in spinner.join(); the spinner must still be parked
                                 after(0.2, on_thread("spinner", "stackTrace")), WaitFor("response", "stackTrace"),
                                 on_thread("spinner", "continue")])
        assert t.responses("continue")[0]["body"]["allThreadsContinued"] is False
        assert t.last("response", "stackTrace")["success"], t.last("response", "stackTrace")
        assert len(t.events("stopped")) == 1


    def test_untracked_thread(self):
        """An embedder's thread (e.g. a Jupyter control channel) keeps running
        while the program is stopped, and never stops itself."""
        import target_control

        state = {"n": 0, "stop": False}
        samples = []

        def sample(step):
            def make(t):
                samples.append(state["n"])
                return step
            return make

        client = ScriptedClient([req("initialize"), bps(TARGET, 8), bps(CONTROL, 2), req("configurationDone"),
                                 *stopped(),
                                 after(0.1, sample(req("threads"))), WaitFor("response", "threads"),
                                 after(0.2, sample(req("threads"))), WaitFor("response", "threads"),
                                 bps(TARGET), on_stop("continue")], threaded=True)
        debugger = Debugger(client.send, client.recv, threaded=True)
        ready = threading.Event()

        def control():
            debugger.untrack_thread()
            ready.set()
            while not state["stop"]:
                target_control.tick(state)  # has a breakpoint

        thread = threading.Thread(target=control, name="control")
        thread.start()
        ready.wait()
        try:
            debugger.run_file(TARGET)
        finally:
            state["stop"] = True
            thread.join()

        assert client.events("terminated")
        stops = client.events("stopped")
        assert len(stops) == 1 and top_names(client) == ["main"]
        assert samples[1] > samples[0], "control thread was parked while main was stopped"
        names = [th["name"] for th in client.last("response", "threads")["body"]["threads"]]
        assert "control" not in names and "MainThread" in names


if __name__ == "__main__":
    unittest.main()
