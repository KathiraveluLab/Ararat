from std.collections import List
from std.sys import argv
from src.controller.sdn import AraratOrchestrator
from src.core.hyperedge import Hyperedge
from src.core.workflow_node import WorkflowNode


def edge(id: Int, source: Int, destination: Int) -> Hyperedge:
    var sources = List[Int]()
    sources.append(source)
    var destinations = List[Int]()
    destinations.append(destination)
    return Hyperedge(id, "E" + String(id), sources^, destinations^)


def run(nodes: List[WorkflowNode], edges: List[Hyperedge]) raises:
    var orchestrator = AraratOrchestrator()
    orchestrator.initialize_workflow(nodes, edges)
    orchestrator.orchestrate_pass()


def main() raises:
    var scenario = String(argv()[1])
    var nodes = List[WorkflowNode]()
    var edges = List[Hyperedge]()
    if scenario == "duplicate-id":
        nodes.append(WorkflowNode(0, "first", "", ""))
        nodes.append(WorkflowNode(0, "second", "", ""))
        run(nodes, edges)
    elif scenario == "join-mode":
        # The joiner should run if its join mode lets one healthy source through.
        nodes.append(WorkflowNode(0, "broken", "local", "/nonexistent/agent.py"))
        nodes.append(WorkflowNode(1, "backup", "", ""))
        nodes.append(WorkflowNode(2, "joiner", "", "", String(argv()[2])))
        edges.append(edge(1, 0, 2))
        edges.append(edge(2, 1, 2))
        run(nodes, edges)
    elif scenario == "reversed-chain":
        # A long chain listed last node first, so every node is listed before its producer.
        var n = atol(String(argv()[2]))
        for i in range(n - 1, -1, -1):
            nodes.append(WorkflowNode(i, "n" + String(i), "", ""))
        for i in range(n - 1):
            edges.append(edge(i + 1, i, i + 1))
        run(nodes, edges)
    elif scenario == "hot-swap":
        nodes.append(WorkflowNode(0, "a", "", ""))
        nodes.append(WorkflowNode(1, "b", "", ""))
        nodes.append(WorkflowNode(2, "c", "", ""))
        edges.append(edge(1, 0, 1))
        edges.append(edge(2, 1, 2))
        var orchestrator = AraratOrchestrator()
        orchestrator.initialize_workflow(nodes, edges)
        print("PASS")
        orchestrator.orchestrate_pass()
        var reversed = List[Hyperedge]()
        reversed.append(edge(3, 2, 1))
        reversed.append(edge(4, 1, 0))
        orchestrator.update_topology(reversed)
        print("PASS")
        orchestrator.orchestrate_pass()
        var loop = List[Hyperedge]()
        loop.append(edge(5, 0, 1))
        loop.append(edge(6, 1, 2))
        loop.append(edge(7, 2, 0))
        orchestrator.update_topology(loop)
        print("PASS")
        orchestrator.orchestrate_pass()
