from std import sys
from std.python import Python, PythonObject
from src.infra.launcher import LaunchMonitor, ServiceLauncher


struct FileMonitor(LaunchMonitor):
    """Holds the claim until the given file exists."""
    var lost: PythonObject

    def __init__(out self, path: String) raises:
        self.lost = Python.import_module("pathlib").Path(path)

    def renew(self) raises -> Bool:
        return not Bool(py=self.lost.exists())


def main() raises:
    var args = sys.argv()
    var launcher = ServiceLauncher()
    var monitor = FileMonitor(args[3])
    try:
        var result = launcher.launch_monitored(args[1], args[2], 300, monitor)
        print("RESULT", result[0], result[1])
    except error:
        print("RAISED", String(error))
