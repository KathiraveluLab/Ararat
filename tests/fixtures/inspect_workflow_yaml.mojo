from std.collections import List
from std.python import Python, PythonObject
from src.core.hyperedge import Hyperedge
from src.core.workflow_node import WorkflowNode
from src.infra.parser import WorkflowParser


def print_nodes(nodes: List[WorkflowNode], emit: PythonObject) raises:
    for i in range(len(nodes)):
        var node = nodes[i].copy()
        emit("NODE", node.id, node.name, node.platform, node.image, node.join_mode, sep="|")
        ref policy = node.run_policy
        emit("LIMITS", node.id, policy.timeout_ms, policy.max_attempts, policy.retry_delay_ms, sep="|")
        emit("NEEDS", node.id, node.cpu, node.memory, node.bandwidth, sep="|")


def print_edges(edges: List[Hyperedge], emit: PythonObject) raises:
    for i in range(len(edges)):
        var edge = edges[i].copy()
        var sources = String("")
        for j in range(len(edge.source_ids)):
            if j > 0:
                sources += ","
            sources += String(edge.source_ids[j])
        var destinations = String("")
        for j in range(len(edge.destination_ids)):
            if j > 0:
                destinations += ","
            destinations += String(edge.destination_ids[j])
        var feedback = String("auto")
        if edge.is_feedback is not None:
            feedback = String(edge.is_feedback.value())
        emit("EDGE", edge.id, edge.label, sources, destinations, edge.is_blocking, feedback, sep="|")


def inspect(mode: String, path: String, emit: PythonObject) raises:
    var parser = WorkflowParser()

    if mode == "nodes":
        print_nodes(parser.load_nodes_from_yaml(path), emit)
    elif mode == "edges":
        print_edges(parser.load_edges_from_yaml(path), emit)
    elif mode == "policy":
        emit("POLICY", parser.load_policy_from_yaml(path), sep="|")
    else:
        var workflow = parser.load_with_policy_from_yaml(path)
        print_nodes(workflow[0], emit)
        print_edges(workflow[1], emit)
        emit("POLICY", workflow[2], sep="|")


def main() raises:
    var input = Python.import_module("sys").stdin
    var json = Python.import_module("json")
    var emit = Python.import_module("builtins").print
    # Keep the JIT-loaded parser alive across cases so the suite compiles it once.
    while True:
        var line = input.readline()
        if len(line) == 0:
            break
        var args = json.loads(line)
        try:
            inspect(String(args[0]), String(args[1]), emit)
            emit("RESULT|0", flush=True)
        except err:
            emit(String(err))
            emit("RESULT|1", flush=True)
