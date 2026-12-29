from std import sys
from std.python import Python
from src.controller.sdn import AraratOrchestrator
from src.controller.neo4j_orchestrator import Neo4jOrchestrator
from src.infra.parser import WorkflowParser


def run_workflow(
    yaml_path: String, iterations: Int = 5, backend: String = "memory", place_topology: Bool = False,
    resume: Bool = False, lease_ms: Int = 30_000, stop_on_failure: Bool = False, reconnect_ms: Int = 60_000,
) raises -> Bool:
    """
    Utility function to load and execute a user-developed workflow safely.
    Supports both the in-memory orchestrator ('memory') and the Neo4j graph state machine ('neo4j').
    A failed node only holds back the nodes that depend on it, unless stop_on_failure is set.
    Returns False if a node failed.
    """
    var os = Python.import_module("os")

    if resume:
        if backend != "neo4j" or place_topology:
            raise Error("[Configuration Error] --resume requires the Neo4j backend and cannot be combined with --place.")
    else:
        if not (yaml_path.endswith(".yaml") or yaml_path.endswith(".yml")):
            raise Error("[Security Error] Workflow file must have a .yaml or .yml extension: " + yaml_path)
        if not os.path.exists(yaml_path):
            raise Error("[Error] Specified workflow file does not exist: " + yaml_path)

    if backend != "memory" and backend != "neo4j":
        raise Error("[Configuration Error] Backend must be 'memory' or 'neo4j'.")

    print("[Ararat Framework] Initializing workflow execution (backend=" + backend + ")...")

    if backend == "neo4j":
        var uri = String(os.getenv("NEO4J_URI", "bolt://localhost:7687"))
        var user = String(os.getenv("NEO4J_USER", "neo4j"))
        var password = String(os.getenv("NEO4J_PASSWORD", ""))
        if password == "":
            raise Error("[Configuration Error] NEO4J_PASSWORD environment variable must be set for neo4j backend.")
        var neo = Neo4jOrchestrator(uri, user, password, lease_ms, reconnect_ms)
        try:
            if resume:
                if not neo.has_workflow():
                    raise Error("[Configuration Error] There is no saved Neo4j workflow to resume.")
            else:
                neo.initialize_workflow_from_yaml(yaml_path, place_topology)

            # Provenance has to tell a worker that was lost from the one that took over.
            var worker_id = "cli-worker-" + String(Python.import_module("uuid").uuid4().hex[:8])
            var clock = Python.import_module("time")
            var completed = 0
            # A resumed graph can already have failed nodes. Only a new one should stop this run.
            var failed_before = neo.failed_node_count() if stop_on_failure else 0
            var ended_because = "--iterations " + String(iterations) + " was reached"
            while completed < iterations:
                if neo.run_orchestration_loop(worker_id):
                    completed += 1
                elif stop_on_failure and neo.failed_node_count() > failed_before:
                    ended_because = "stopped at the first failure (--stop-on-failure)"
                    break
                elif neo.has_pending_worker_activity():
                    # Another node is ready, or a claim can still complete or expire.
                    clock.sleep(0.1)
                else:
                    ended_because = "it is waiting for a node that has not completed"
                    break
            neo.wait_for_database()
            return neo.report_failed_nodes(ended_because)
        finally:
            neo.close()

    var parser = WorkflowParser()
    var orchestrator = AraratOrchestrator()

    var graph = parser.load_from_yaml(yaml_path)
    orchestrator.initialize_workflow(graph[0], graph[1])
    return orchestrator.run_simulation(iterations, stop_on_failure)


def _milliseconds(option: String, value: String) raises -> Int:
    try:
        return Int(py=Python.import_module("builtins").int(value))
    except:
        raise Error("[Configuration Error] " + option + " requires an integer number of milliseconds.")


def main() raises:
    var args = sys.argv()
    if len(args) < 2:
        print("====================================================")
        print(" Ararat Software-Defined Workflow Framework")
        print("====================================================")
        print("Usage:")
        print("  pixi run mojo main.mojo <workflow_yaml_path> [--iterations <N>] [--backend memory|neo4j] [--place] [--lease-ms <milliseconds>] [--reconnect-ms <milliseconds>] [--stop-on-failure]")
        print("  pixi run mojo main.mojo --resume [--iterations <N>] [--lease-ms <milliseconds>] [--reconnect-ms <milliseconds>] [--stop-on-failure]")
        print("\nExample:")
        print("  pixi run mojo main.mojo workflows/neuromodulation.yaml --iterations 5 --backend neo4j --place")
        print("====================================================")
        return

    var yaml_path = args[1]
    var resume = yaml_path == "--resume"
    var iterations = 5
    var backend = String("neo4j") if resume else String("memory")
    var place_topology = False
    var lease_ms = 30_000
    var reconnect_ms = 60_000
    var stop_on_failure = False

    var idx = 2
    while idx < len(args):
        if args[idx] == "--iterations":
            if idx + 1 >= len(args) or args[idx + 1].startswith("--"):
                raise Error("[Configuration Error] --iterations requires a number of iterations.")
            try:
                iterations = atol(args[idx + 1])
            except:
                if resume:
                    raise Error("[Configuration Error] --iterations requires a number of iterations.")
                print("[Warning] Invalid iteration count format. Defaulting to 5.")
            idx += 2
        elif args[idx] == "--backend" and idx + 1 < len(args):
            backend = args[idx + 1]
            idx += 2
        elif args[idx] == "--backend":
            raise Error("[Configuration Error] Backend must be 'memory' or 'neo4j'.")
        elif args[idx] == "--place":
            place_topology = True
            idx += 1
        elif args[idx] == "--stop-on-failure":
            stop_on_failure = True
            idx += 1
        elif args[idx] == "--lease-ms":
            lease_ms = _milliseconds(args[idx], args[idx + 1] if idx + 1 < len(args) else "")
            idx += 2
        elif args[idx] == "--reconnect-ms":
            reconnect_ms = _milliseconds(args[idx], args[idx + 1] if idx + 1 < len(args) else "")
            idx += 2
        elif args[idx] == "--resume" or (resume and not args[idx].startswith("--")):
            raise Error("[Configuration Error] --resume continues the saved Neo4j workflow and cannot be combined with a workflow file.")
        else:
            idx += 1

    if not run_workflow(yaml_path, iterations, backend, place_topology, resume, lease_ms, stop_on_failure, reconnect_ms):
        raise Error("[Ararat Framework] Workflow run failed: one or more nodes did not complete.")
