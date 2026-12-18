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
