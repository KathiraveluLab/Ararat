from std import sys
from std.python import Python
from src.controller.neo4j_orchestrator import Neo4jOrchestrator
from src.controller.worker_lease import WorkerLease


def main() raises:
    var args = sys.argv()
    var os = Python.import_module("os")
    var emit = Python.import_module("builtins").print
    var engine = Neo4jOrchestrator(
        String(os.environ["ARARAT_RECOVERY_TEST_URI"]),
        String(os.getenv("ARARAT_RECOVERY_TEST_USER", "neo4j")),
        String(os.environ["ARARAT_RECOVERY_TEST_PASSWORD"]),
        atol(args[2]),
    )
    var session = engine.driver.session()
    try:
        var command = args[1]
        if command == "claim" or command == "hold":
            var record = engine.claim_next_ready_node(session, args[3])
            if record is None:
                emit("CLAIM none", flush=True)
                return
            emit("CLAIM", String(record["id"]), String(record["claim_token"]), flush=True)
            if command == "hold":
                Python.import_module("signal").pause()
        elif command == "recover":
            var count = engine.recover_expired_claims(session)
            emit("RECOVERED", count, flush=True)
        elif command == "report":
            var okay = engine.report_failed_nodes()
            emit("REPORT", okay, flush=True)
        elif command == "run":
            var ran = engine.run_orchestration_loop(args[3])
            emit("RAN", ran, flush=True)
        else:
            var node_id = atol(args[3])
            var token = args[4]
            if command == "renew":
                var lease = WorkerLease(session, node_id, token, atol(args[2]))
                emit("RENEWED", lease.renew(), flush=True)
            elif command == "complete":
                emit("COMPLETED", engine._mark_node_completed(session, node_id, token, "test output"), flush=True)
            elif command == "fail":
                emit("FAILED", engine._mark_node_failed(session, node_id, token), flush=True)
            else:
                raise Error("Unknown worker probe operation")
    finally:
        session.close()
        engine.close()
