"""
Times the orchestrators of one version of Ararat. compare_versions.py compiles this file against the sources of
each version, so it may only use what all of them have: 0.0.2 is the oldest.
"""

from std import sys
from std.collections import List
from std.python import Python, PythonObject
from src.controller.neo4j_orchestrator import Neo4jOrchestrator
from src.controller.sdn import AraratOrchestrator
from src.core.hyperedge import Hyperedge
from src.core.workflow_node import WorkflowNode


struct Samples:
    """Writes when each measurement began and ended to a file, because the orchestrators print to stdout."""

    var clock: PythonObject
    var file: PythonObject
    var started: PythonObject

    def __init__(out self, path: String) raises:
        self.clock = Python.import_module("time")
        self.file = Python.import_module("builtins").open(path, "w")
        self.started = self.clock.perf_counter_ns()

    def start(mut self) raises:
        self.started = self.clock.perf_counter_ns()

    def stop(mut self) raises:
        var ended = self.clock.perf_counter_ns()
        self.file.write(String(self.started) + " " + String(ended) + "\n")


def tasks(count: Int, platform: String = "", image: String = "") -> List[WorkflowNode]:
    var nodes = List[WorkflowNode]()
    for i in range(count):
        nodes.append(WorkflowNode(i, "Task " + String(i), platform, image))
    return nodes^


def to(id: Int, source: Int, destination: Int, is_blocking: Bool = True) -> Hyperedge:
    var destinations = List[Int]()
    destinations.append(destination)
    return Hyperedge(id, "EDGE " + String(id), source, destinations, is_blocking)


def fork_joins(count: Int, is_blocking: Bool = True) -> List[Hyperedge]:
    """For 4 * count + 1 tasks: each block forks into three and joins them again before the next one."""
    var edges = List[Hyperedge]()
    for block in range(count):
        var first = 4 * block
        var forks = List[Int]()
        for i in range(3):
            forks.append(first + 1 + i)
        edges.append(Hyperedge(10 * block, "FORK " + String(block), first, forks, is_blocking))
        for i in range(3):
            edges.append(to(10 * block + 1 + i, first + 1 + i, first + 4, is_blocking))
    return edges^


def ring(count: Int) -> List[Hyperedge]:
    """The last hyperedge closes the loop."""
    var edges = List[Hyperedge]()
    for i in range(count):
        edges.append(to(i, i, (i + 1) % count))
    return edges^


def run_steps(mut neo: Neo4jOrchestrator, mut samples: Samples, count: Int) raises:
    for i in range(count):
        samples.start()
        var completed = neo.run_orchestration_loop("probe")
        samples.stop()
        if not completed:
            raise Error("Step " + String(i) + " did not complete a node")


def measure(workload: String, repeats: Int, mut neo: Neo4jOrchestrator, mut samples: Samples, service: String) raises:
    var blocks = 5
    var no_edges = List[Hyperedge]()
    if workload == "load":
        for _ in range(repeats):
            samples.start()
            neo.initialize_workflow(tasks(4 * blocks + 1), fork_joins(blocks))
            samples.stop()
    elif workload == "independent":
        neo.initialize_workflow(tasks(repeats), no_edges)
        run_steps(neo, samples, repeats)
    elif workload == "fork_join":
        neo.initialize_workflow(tasks(4 * repeats + 1), fork_joins(repeats))
        run_steps(neo, samples, 4 * repeats + 1)
    elif workload == "loop":
        neo.initialize_workflow(tasks(4), ring(4))
        run_steps(neo, samples, repeats)
    elif workload == "service":
        neo.initialize_workflow(tasks(repeats, "local", service), no_edges)
        run_steps(neo, samples, repeats)
    elif workload == "hot_swap":
        neo.initialize_workflow(tasks(4 * blocks + 1), fork_joins(blocks))
        for i in range(repeats):
            samples.start()
            neo.hot_swap_topology(fork_joins(blocks, i % 2 == 1))
            samples.stop()
    elif workload == "cycle_check":
        neo.initialize_workflow(tasks(4), ring(4))
        for _ in range(repeats):
            samples.start()
            var found = neo.check_cycles()
            samples.stop()
            if not found:
                raise Error("The loop was not found")
    elif workload == "isolate_failure":
        neo.initialize_workflow(tasks(4 * blocks + 1), fork_joins(blocks))
        var session = neo.driver.session()
        for _ in range(repeats):
            session.run("MATCH (n:ServiceNode) SET n.status = CASE n.id WHEN 0 THEN 'FAILED' ELSE 'PENDING' END").consume()
            samples.start()
            neo.prune_downstream(session, 0)
            samples.stop()
        session.close()
    else:
        raise Error("Unknown workload " + workload)


def is_work_left(neo: Neo4jOrchestrator) raises -> Bool:
    var session = neo.driver.session()
    var task = session.run("MATCH (n:ServiceNode {status: 'PENDING'}) RETURN n.id AS id LIMIT 1").single()
    session.close()
    return task is not None


def drain(mut neo: Neo4jOrchestrator, mut samples: Samples, slot: Int, name: String) raises:
    """
    One of several workers. Starts on a signal and writes when it began and ended, and how many tasks it did. Goes on
    until no task is left, because a pass can also end without one if other workers were faster.
    """
    Python.import_module("builtins").print("READY", flush=True)
    _ = Python.import_module("sys").stdin.readline()
    var began = samples.clock.perf_counter_ns()
    var ended = began
    var completed = 0
    while True:
        if neo.run_orchestration_loop(name, slot):
            ended = samples.clock.perf_counter_ns()
            completed += 1
        elif not is_work_left(neo):
            break
    samples.file.write(String(began) + " " + String(ended) + " " + String(completed) + "\n")


def main() raises:
    """
    `<workload> <repeats> <file for the samples> <script to run as a service>`, or for one of several workers
    `drain <worker slot> <file for the samples> <worker ID>`.
    """
    var args = sys.argv()
    var workload = String(args[1])
    var samples = Samples(args[3])
    try:
        if workload == "memory":
            for _ in range(atol(args[2])):
                var engine = AraratOrchestrator()
                engine.initialize_workflow(tasks(21), fork_joins(5))
                samples.start()
                _ = engine.run_simulation(20)
                samples.stop()
            return
        var env = Python.import_module("os").environ
        var neo = Neo4jOrchestrator(String(env["NEO4J_URI"]), String(env["NEO4J_USER"]), String(env["NEO4J_PASSWORD"]))
        try:
            if workload == "prepare":
                neo.initialize_workflow(tasks(atol(args[2])), List[Hyperedge]())
            elif workload == "drain":
                drain(neo, samples, atol(args[2]), String(args[4]))
            else:
                measure(workload, atol(args[2]), neo, samples, String(args[4]))
        finally:
            neo.close()
    finally:
        samples.file.close()
