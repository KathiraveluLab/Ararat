from std import sys
from std.python import Python, PythonObject
from src.infra.launcher import LaunchMonitor, ServiceLauncher


struct ScriptedMonitor(LaunchMonitor):
    """Answers renewals in order with ok, lost or error; the last answer repeats."""
    var replies: PythonObject

    def __init__(out self, replies: String) raises:
        self.replies = Python.import_module("builtins").str(replies).split(",")

    def renew(self) raises -> Bool:
        var reply = String(self.replies[0])
        if Int(py=Python.import_module("builtins").len(self.replies)) > 1:
            _ = self.replies.pop(0)
        print("RENEW", reply)
        if reply == "error":
            raise Error("database unavailable")
        return reply == "ok"


def main() raises:
    var args = sys.argv()
    var launcher = ServiceLauncher()
    var monitor = ScriptedMonitor(args[2])
    try:
        var result = launcher.launch_monitored("local", args[3], atol(args[1]), monitor)
        print("RESULT", result[0], result[1])
    except error:
        print("RAISED", String(error))
