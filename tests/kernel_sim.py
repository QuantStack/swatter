"""A toy kernel: runs cells the way a Jupyter kernel does. The tests hide
this file from the debugger (Debugger(hidden_paths=...))."""


class Kernel:
    def __init__(self):
        self.user_ns = {"__name__": "__main__"}

    def run_cell(self, source: str, filename: str) -> None:
        exec(compile(source, filename, "exec"), self.user_ns)
