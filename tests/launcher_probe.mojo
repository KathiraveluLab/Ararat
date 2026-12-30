from std import sys
from std.python import Python, PythonObject
from src.core.run_policy import RunPolicy
from src.infra.json_exchange import JsonExchange
from src.infra.launcher import LaunchMonitor, ServiceLauncher


struct ScriptedMonitor(LaunchMonitor):
    """Answers renewals in order with ok, lost or error; the last answer repeats. `file:<path>` loses the claim once the file exists."""
    var replies: PythonObject

    def __init__(out self, replies: String) raises:
        self.replies = Python.import_module("builtins").str(replies).split(",")

    def renew(self) raises -> Bool:
        var reply = String(self.replies[0])
        if reply.startswith("file:"):
            return not Bool(py=Python.import_module("os").path.exists(self.replies[0][5:]))
        if Int(py=Python.import_module("builtins").len(self.replies)) > 1:
            _ = self.replies.pop(0)
        print("RENEW", reply)
        if reply == "error":
            raise Error("database unavailable")
        return reply == "ok"


def main() raises:
    """
    Runs a service the way each backend does. Arguments: memory or neo4j, platform, image, and optionally
    lease_ms, the monitor's replies, timeout_ms, max_attempts and retry_delay_ms.
    """
    var args = sys.argv()
    var given = len(args)
    var policy = RunPolicy()
    if given > 6:
        policy = RunPolicy(atol(args[6]), atol(args[7]), atol(args[8]))
    var launcher = ServiceLauncher()
    var exchange = JsonExchange()
    try:
        if args[1] == "memory":
            print("RESULT True", launcher.launch_container(args[2], args[3], "", exchange, policy))
            return
        var lease_ms = atol(args[4]) if given > 4 else 3_000
        var monitor = ScriptedMonitor(args[5] if given > 5 else "ok")
        var result = launcher.launch_monitored(args[2], args[3], lease_ms, monitor, exchange, policy)
        print("RESULT", result[0], result[1])
        print("REASON", result[2])
    except error:
        print("RESULT False" if args[1] == "memory" else "RAISED", String(error))
