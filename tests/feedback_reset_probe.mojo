from std import sys
from std.python import Python
from src.controller.neo4j_orchestrator import Neo4jOrchestrator


def main() raises:
    var os = Python.import_module("os")
    var engine = Neo4jOrchestrator(
        String(os.environ["ARARAT_ORCHESTRATOR_TEST_URI"]),
        String(os.getenv("ARARAT_ORCHESTRATOR_TEST_USER", "neo4j")),
        String(os.environ["ARARAT_ORCHESTRATOR_TEST_PASSWORD"]),
    )
    var session = engine.driver.session()
    var args = sys.argv()
    for i in range(1, len(args), 2):
        var operation = args[i]
        var value = args[i + 1]
        if operation == "step":
            for _ in range(atol(value)):
                if not engine.run_orchestration_loop():
                    raise Error("Expected a ready service node")
        elif operation == "claim":
            var record = engine.claim_next_ready_node(session)
            if record is None:
                raise Error("Expected a ready service node")
            print("CLAIMED=" + String(record["id"]))
        elif operation == "expect-unready":
            var record = engine.claim_next_ready_node(session)
            if record is not None:
                raise Error("Expected no ready service node, but claimed node " + String(record["id"]))
        elif operation == "finish":
            engine._mark_node_completed(session, atol(value), "synthetic output")
        elif operation == "swap":
            engine.hot_swap_from_yaml(value)
        else:
            raise Error("Unknown probe operation: " + operation)
    session.close()
    engine.close()
