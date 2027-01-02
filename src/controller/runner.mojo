"""Runs a workflow file on either backend. main.mojo and the sweeps share it."""

from std.collections import Dict, List
from std.python import Python
from src.controller.neo4j_orchestrator import Neo4jOrchestrator
from src.controller.database_wait import wait_for_database
from src.controller.neo4j_results import Neo4jResults
from src.controller.run_plan import plan_run, print_plan
from src.controller.run_summary import NodeState
from src.controller.sdn import AraratOrchestrator
from src.controller.worker_pool import MAX_WORKERS, WorkerPool, serve
from src.core.feedback import detect_feedback_edges
from src.infra.interrupts import Interrupts, exit_by_signal
from src.infra.parser import WorkflowParser
from src.infra.saved_results import FileResults
from src.infra.worker_processes import WorkerProcesses


struct RunOptions(Copyable, Movable):
    var iterations: Int
    var backend: String
    var place_topology: Bool
    var resume: Bool
    var lease_ms: Int
    var stop_on_failure: Bool
    var reconnect_ms: Int
    var use_saved: Bool  # Take saved results of nodes that set reuse.
    var settings: Dict[String, String]  # Parameter name -> value for this run.
    var replace: Bool  # Load the workflow even if the saved one is still running (neo4j).
    var member: String  # Set by a sweep: its runs follow each other without letting another workflow in between.
    var more_follow: Bool  # Set by a sweep: this is not its last run.
    var workers: Int  # How many services may run at the same time (neo4j).

    def __init__(out self, iterations: Int = 5, backend: String = "memory"):
        self.iterations = iterations
        self.backend = backend
        self.place_topology = False
        self.resume = False
        self.lease_ms = 30_000
        self.stop_on_failure = False
        self.reconnect_ms = 60_000
        self.use_saved = True
        self.settings = Dict[String, String]()
        self.replace = False
        self.member = ""
        self.more_follow = False
        self.workers = 1

    def check(self, yaml_path: String) raises:
        var os = Python.import_module("os")
        if self.workers < 1 or self.workers > MAX_WORKERS:
            raise Error("[Configuration Error] --workers must be between 1 and " + String(MAX_WORKERS) + ".")
        if self.workers > 1 and self.backend == "memory":
            raise Error("[Configuration Error] --workers needs --backend neo4j. The in-memory backend runs one service at a time.")
        if self.resume:
            if self.backend != "neo4j" or self.place_topology:
                raise Error("[Configuration Error] --resume requires the Neo4j backend and cannot be combined with --place.")
            if len(self.settings) > 0:
                raise Error("[Configuration Error] --resume continues with the parameters of the saved workflow and cannot be combined with --set.")
            if self.replace:
                raise Error("[Configuration Error] --resume continues the saved workflow and cannot be combined with --replace.")
            return
        if not (yaml_path.endswith(".yaml") or yaml_path.endswith(".yml")):
            raise Error("[Security Error] Workflow file must have a .yaml or .yml extension: " + yaml_path)
        if not Bool(os.path.exists(yaml_path)):
            raise Error("[Error] Specified workflow file does not exist: " + yaml_path)
        if self.backend != "memory" and self.backend != "neo4j":
            raise Error("[Configuration Error] Backend must be 'memory' or 'neo4j'.")


struct RunResult(Copyable, Movable):
    var succeeded: Bool  # No node failed.
    var outputs: Dict[Int, String]  # Node ID -> its latest JSON output.
    var nodes: List[NodeState]

    def __init__(out self, succeeded: Bool, outputs: Dict[Int, String], nodes: List[NodeState]):
        self.succeeded = succeeded
        self.outputs = outputs.copy()
        self.nodes = nodes.copy()

    def reused(self) -> Int:
        var count = 0
        for k in range(len(self.nodes)):
            count += self.nodes[k].reused
        return count

    def completed(self) -> Int:
        var count = 0
        for k in range(len(self.nodes)):
            count += self.nodes[k].runs
        return count


def _connect(options: RunOptions) raises -> Neo4jOrchestrator:
    var os = Python.import_module("os")
    var password = String(os.getenv("NEO4J_PASSWORD", ""))
    if password == "":
        raise Error("[Configuration Error] NEO4J_PASSWORD environment variable must be set for neo4j backend.")
    return Neo4jOrchestrator(
        String(os.getenv("NEO4J_URI", "bolt://localhost:7687")), String(os.getenv("NEO4J_USER", "neo4j")), password,
        options.lease_ms, options.reconnect_ms, options.use_saved,
    )


def run(yaml_path: String, options: RunOptions) raises -> RunResult:
    """
    Load and execute a workflow file on the in-memory orchestrator or the Neo4j graph state machine.
    A failed node only holds back the nodes that depend on it, unless stop_on_failure is set.
    """
    options.check(yaml_path)
    print("[Ararat Framework] Initializing workflow execution (backend=" + options.backend + ")...")
    if options.backend == "neo4j":
        # Every worker runs at least one service or has none to run, so more than --iterations are of no use.
        if min(options.workers, options.iterations) > 1:
            return _run_neo4j_workers(yaml_path, options)
        return _run_neo4j(yaml_path, options)

    var parser = WorkflowParser(options.settings)
    var graph = parser.load_from_yaml(yaml_path)
    var orchestrator = AraratOrchestrator(options.use_saved)
    orchestrator.initialize_workflow(graph[0], graph[1])
    var succeeded = orchestrator.run_simulation(options.iterations, options.stop_on_failure)
    return RunResult(succeeded, orchestrator.json_outputs, orchestrator.node_states())


def _prepare_workflow(mut neo: Neo4jOrchestrator, yaml_path: String, options: RunOptions) raises:
    if not options.resume:
        neo.initialize_workflow_from_yaml(yaml_path, options.place_topology, options.settings, options.replace)
    elif not neo.join_workflow():
        raise Error("[Configuration Error] There is no saved Neo4j workflow to resume.")


def _run_neo4j(yaml_path: String, options: RunOptions) raises -> RunResult:
    var neo = _connect(options)
    try:
        # Provenance has to tell a worker that was lost from the one that took over.
        var worker_id = "cli-worker-" + String(Python.import_module("uuid").uuid4().hex[:8])
        neo.run.worker_id = worker_id
        if options.member != "":
            neo.run.member = options.member
            neo.run.wait_for_helpers()
        _prepare_workflow(neo, yaml_path, options)

        var clock = Python.import_module("time")
        var completed = 0
        # A resumed graph can already have failed nodes. Only a new one should stop this run.
        var failed_before = neo.failed_node_count() if options.stop_on_failure else 0
        var ended_because = "--iterations " + String(options.iterations) + " was reached"
        while completed < options.iterations:
            if neo.run_orchestration_loop(worker_id):
                completed += 1
            elif options.stop_on_failure and neo.failed_node_count() > failed_before:
                ended_because = "stopped at the first failure (--stop-on-failure)"
                break
            elif neo.has_pending_worker_activity():
                # Another node is ready, or a claim can still complete or expire.
                clock.sleep(0.1)
            else:
                ended_because = "it is waiting for a node that has not completed"
                break
        neo.wait_for_database()
        var succeeded = neo.report_failed_nodes(ended_because)
        var result = RunResult(succeeded, neo.json_outputs(), neo.node_states())
        neo.run.check()
        if options.more_follow:
            neo.run.stay(now=True)
            neo.run.keep = True
        return result^
    finally:
        neo.close()


def _run_neo4j_workers(yaml_path: String, options: RunOptions) raises -> RunResult:
    """The same with several worker processes. This process only shares out the work and reports."""
    # The driver connects when it is first used, so the workers do not share a connection.
    var neo = _connect(options)
    var interrupts = Interrupts()
    var processes = WorkerProcesses(interrupts.arrived)
    try:
        var ids = List[String]()
        for k in range(min(options.workers, options.iterations)):
            ids.append("cli-worker-" + processes.run_id + "-" + String(k + 1))
            var channel = processes.start()
            if channel:
                serve(neo, channel.value(), ids[k], k)
        print("[Workers] Started " + String(len(ids)) + " workers, " + ids[0] + " to " + ids[len(ids) - 1])

        neo.run.worker_id = "cli-worker-" + processes.run_id
        _prepare_workflow(neo, yaml_path, options)
        processes.tell_run(neo.run.run_id)
        var failed_before = neo.failed_node_count() if options.stop_on_failure else 0
        var pool = WorkerPool(ids, options.iterations, options.stop_on_failure, failed_before)
        var ended = pool.run(neo, processes, interrupts)
        processes.stop()
        wait_for_database(neo.driver, neo.reconnect_ms, interrupts.arrived)
        var succeeded = neo.report_failed_nodes(ended.ended_because) and ended.had_workers
        var result = RunResult(succeeded, neo.json_outputs(), neo.node_states())
        neo.run.check()
        return result^
    except error:
        interrupts.ignore()
        var signal = interrupts.received()
        if signal != 0:
            print("[Workers] Interrupted. Stopping " + String(processes.alive()) + " workers and their services.")
        processes.kill()
        if signal != 0:
            exit_by_signal(signal)
        raise Error(String(error))
    finally:
        interrupts.end()
        neo.close()


def run_workflow(yaml_path: String, iterations: Int = 5) raises -> Bool:
    """Run a workflow file in memory. Returns False if a node failed."""
    return run(yaml_path, RunOptions(iterations)).succeeded


def explain(yaml_path: String, options: RunOptions) raises:
    """Print which services a run would start and which results it would reuse. Starts and changes nothing."""
    options.check(yaml_path)
    var parser = WorkflowParser(options.settings)
    var graph = parser.load_from_yaml(yaml_path)
    var feedback_ids = detect_feedback_edges(graph[1])
    if options.backend == "memory":
        print_plan(graph[0], plan_run(graph[0], graph[1], feedback_ids, FileResults()))
        return
    var neo = _connect(options)
    try:
        print_plan(graph[0], plan_run(graph[0], graph[1], feedback_ids, Neo4jResults(neo.driver)))
    finally:
        neo.close()


def clear_results(options: RunOptions) raises:
    var count: Int
    if options.backend == "memory":
        count = FileResults().clear()
    else:
        var neo = _connect(options)
        try:
            count = Neo4jResults(neo.driver).clear()
        finally:
            neo.close()
    print("Removed " + String(count) + " saved result(s).")
