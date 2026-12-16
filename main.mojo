from std import sys
from std.python import Python
from src.controller.sdn import AraratOrchestrator
from src.controller.neo4j_orchestrator import Neo4jOrchestrator
from src.infra.parser import WorkflowParser


def run_workflow(yaml_path: String, iterations: Int = 5, backend: String = "memory", place_topology: Bool = False) raises -> Bool:
    """
    Utility function to load and execute a user-developed workflow safely.
    Supports both the in-memory orchestrator ('memory') and the Neo4j graph state machine ('neo4j').
    Returns False if a node failed.
    """
    var os = Python.import_module("os")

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
        var neo = Neo4jOrchestrator(uri, user, password)
        neo.initialize_workflow_from_yaml(yaml_path, place_topology)
        for _ in range(iterations):
            if not neo.run_orchestration_loop("cli-worker"):
                break
        var succeeded = neo.report_failed_nodes()
        neo.close()
        return succeeded

    var parser = WorkflowParser()
    var orchestrator = AraratOrchestrator()

    var nodes = parser.load_nodes_from_yaml(yaml_path)
    var edges = parser.load_edges_from_yaml(yaml_path)

    orchestrator.initialize_workflow(nodes^, edges^)
    return orchestrator.run_simulation(iterations)


def main() raises:
    var args = sys.argv()
    if len(args) < 2:
        print("====================================================")
        print(" Ararat Software-Defined Workflow Framework")
        print("====================================================")
        print("Usage:")
        print("  pixi run mojo main.mojo <workflow_yaml_path> [--iterations <N>] [--backend memory|neo4j] [--place]")
        print("\nExample:")
        print("  pixi run mojo main.mojo workflows/neuromodulation.yaml --iterations 5 --backend neo4j --place")
        print("====================================================")
        return

    var yaml_path = args[1]
    var iterations = 5
    var backend = String("memory")
    var place_topology = False

    var idx = 2
    while idx < len(args):
        if args[idx] == "--iterations" and idx + 1 < len(args):
            try:
                iterations = atol(args[idx + 1])
            except:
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
        else:
            idx += 1

    if not run_workflow(yaml_path, iterations, backend, place_topology):
        raise Error("[Ararat Framework] Workflow run failed: one or more nodes did not complete.")
