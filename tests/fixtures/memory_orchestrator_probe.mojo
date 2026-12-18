from std.collections import List
from std.sys import argv
from src.controller.sdn import AraratOrchestrator
from src.core.hyperedge import Hyperedge
from src.core.workflow_node import WorkflowNode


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
