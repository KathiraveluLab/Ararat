from std import sys
from std.collections import List
from src.controller.sdn import AraratOrchestrator
from src.core.hyperedge import Hyperedge
from src.core.workflow_node import WorkflowNode


def edge(id: Int, source: Int, destination: Int, is_feedback: Optional[Bool] = None) -> Hyperedge:
    var destinations = List[Int]()
    destinations.append(destination)
    return Hyperedge(id, "E" + String(id), source, destinations, True, is_feedback)


def main() raises:
    """Run A -> B, hot-swap to B -> A with A -> B as the feedback, and run again. Arguments: the two scripts."""
    var args = sys.argv()
    var nodes = List[WorkflowNode]()
    nodes.append(WorkflowNode(0, "a", "local", args[1], "ALL", False, True))
    nodes.append(WorkflowNode(1, "b", "local", args[2], "ALL", False, True))
    var edges = List[Hyperedge]()
    edges.append(edge(1, 0, 1))
    var orchestrator = AraratOrchestrator()
    orchestrator.initialize_workflow(nodes, edges)
    orchestrator.orchestrate_pass()

    var swapped = List[Hyperedge]()
    swapped.append(edge(2, 1, 0))
    swapped.append(edge(3, 0, 1, True))
    orchestrator.update_topology(swapped)
    orchestrator.orchestrate_pass()

    # Loading a workflow starts over: nothing of the runs above may reach it.
    orchestrator.initialize_workflow(nodes, swapped)
    orchestrator.orchestrate_pass()
