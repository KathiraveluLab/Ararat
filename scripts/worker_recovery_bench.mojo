from std import sys
from std.python import Python
from src.controller.neo4j_orchestrator import Neo4jOrchestrator


def main() raises:
    var args = sys.argv()
    var mode = args[1]
    var worker = args[2]
    var slot = atol(args[3])
    var lease_ms = atol(args[4])
    var completed_before_crash = atol(args[5])
    var os = Python.import_module("os")
    var clock = Python.import_module("time")
    var emit = Python.import_module("builtins").print
    var python_sys = Python.import_module("sys")
    var engine = Neo4jOrchestrator(
        String(os.environ["NEO4J_URI"]), String(os.environ["NEO4J_USER"]),
        String(os.environ["NEO4J_PASSWORD"]), lease_ms,
    )

    try:
        if not engine.has_workflow():
            raise Error("Crash benchmark requires a seeded workflow")
        emit("READY", flush=True)
        if len(python_sys.stdin.readline()) == 0:
            return

        if mode == "hold":
            for _ in range(completed_before_crash):
                if not engine.run_orchestration_loop(worker, slot):
                    raise Error("Crash benchmark ran out of work before the crash")
            var session = engine.driver.session()
            try:
                var claim = engine.claim_next_ready_node(session, worker, slot)
                if claim is None:
                    raise Error("Expected an in-flight claim to abandon")
                emit("CLAIMED", String(claim["id"]), flush=True)
                Python.import_module("signal").pause()
            finally:
                session.close()
        elif mode == "drain":
            while True:
                var started = Int(py=clock.monotonic_ns())
                if engine.run_orchestration_loop(worker, slot):
                    emit("SAMPLE", Int(py=clock.monotonic_ns()) - started, flush=True)
                elif engine.has_pending_worker_activity():
                    clock.sleep(0.05)
                else:
                    break
            if not engine.report_failed_nodes():
                raise Error("An expired worker claim was not recovered")
        else:
            raise Error("Unknown crash benchmark mode")
    finally:
        engine.close()
