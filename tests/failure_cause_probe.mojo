from std import sys
from src.infra.launcher import LaunchMonitor, ServiceLauncher


struct HeldClaim(LaunchMonitor):
    def __init__(out self):
        pass

    def renew(self) raises -> Bool:
        return True


def main() raises:
    """Runs a service the way each backend does: `memory` or `neo4j`, then the platform and the image."""
    var args = sys.argv()
    var launcher = ServiceLauncher()
    if args[1] == "neo4j":
        var result = launcher.launch_monitored(args[2], args[3], 3_000, HeldClaim())
        print("SUCCEEDED" if result[0] else "CAUSE", result[1])
        return
    try:
        var output = launcher.launch_container(args[2], args[3], "")
        print("SUCCEEDED", output)
    except error:
        print("CAUSE", String(error))
