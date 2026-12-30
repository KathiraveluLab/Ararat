"""Says before a run which services would start, and why."""

from std.collections import Dict, List
from src.core.hyperedge import Hyperedge
from src.core.workflow_node import WorkflowNode
from src.infra.fingerprint import Fingerprint, describe_changes, fingerprint_of
from src.infra.json_exchange import JsonProducer, add_producer, combine_inputs
from src.infra.saved_results import ResultStore


struct PlannedNode(Copyable, Movable):
    var action: String  # reuse, run, maybe or "" while it is not decided yet.
    var reason: String
    var output: Optional[String]  # The JSON output, if it is known before the run.

    def __init__(out self, action: String = "", reason: String = "", output: Optional[String] = None):
        self.action = action
        self.reason = reason
        self.output = output.copy()


def _explain_miss[S: ResultStore](store: S, node: WorkflowNode, fingerprint: Fingerprint) raises -> String:
    """Compare with the most similar result of the same service."""
    var closest = List[String]()
    for earlier in store.similar(node.image):
        var changes = describe_changes(earlier.parts, fingerprint.parts)
        if len(closest) == 0 or len(changes) < len(closest):
            closest = changes^
    if len(closest) == 0:
        return "no saved result yet"
    var text = String("")
    for i in range(len(closest)):
        text += (", " if i > 0 else "") + closest[i]
    return text^


def _plan_node[S: ResultStore](
    store: S, node: WorkflowNode, producers: List[JsonProducer], unknown: String, forward_edges: Int
) raises -> PlannedNode:
    if node.platform == "" or node.image == "":
        return PlannedNode("run", "it has no service")
    if not node.reuse.enabled:
        return PlannedNode("run", "it does not set 'reuse: true'")
    if node.join_mode == "ANY" and forward_edges > 1:
        return PlannedNode("maybe", "it reads whatever has arrived when it starts (join_mode: ANY)")
    if unknown != "":
        return PlannedNode("maybe", "only if node(s) " + unknown + " write the same output as before")
    var fingerprint = fingerprint_of(node, combine_inputs(producers, node.json_input))
    if fingerprint.key == "":
        return PlannedNode("run", fingerprint.problem)
    var saved = store.find(fingerprint.key)
    if saved:
        return PlannedNode("reuse", "the result of " + saved.value().when(), saved.value().output)
    return PlannedNode("run", _explain_miss(store, node, fingerprint))


def plan_run[S: ResultStore](
    nodes: List[WorkflowNode], edges: List[Hyperedge], feedback_ids: List[Int], store: S
) raises -> List[PlannedNode]:
    """
    What the first round of a run would do, one entry per node. Goes through the nodes in the order of
    their hyperedges: a result that is reused gives the input of the nodes behind it.
    """
    var index = Dict[Int, Int]()
    for k in range(len(nodes)):
        index[nodes[k].id] = k
    var plan = List[PlannedNode](length=len(nodes), fill=PlannedNode())
    var progress = True
    while progress:
        progress = False
        for k in range(len(nodes)):
            if plan[k].action != "":
                continue
            var producers = List[JsonProducer]()
            var unknown = String("")
            var forward_edges = 0
            var waiting = False
            for e in range(len(edges)):
                if nodes[k].id not in edges[e].destination_ids:
                    continue
                var feedback = edges[e].id in feedback_ids  # Has not delivered anything in the first round.
                forward_edges += 0 if feedback else 1
                for j in range(len(edges[e].source_ids)):
                    var source = index[edges[e].source_ids[j]]
                    waiting = waiting or (not feedback and plan[source].action == "")
                    if not nodes[source].json_io:
                        continue
                    var producer = JsonProducer(nodes[source].id)
                    if not feedback:
                        producer.output = plan[source].output.copy()
                        if not producer.output:
                            unknown += (", " if unknown != "" else "") + String(nodes[source].id)
                    add_producer(producers, producer)
            if waiting:
                continue
            plan[k] = _plan_node(store, nodes[k], producers, unknown, forward_edges)
            progress = True
    return plan^


def print_plan(nodes: List[WorkflowNode], plan: List[PlannedNode]):
    var counts = Dict[String, Int]()
    print("\nWhat a run would do:")
    for k in range(len(nodes)):
        var action = plan[k].action
        counts[action] = counts.get(action, 0) + 1
        var gap = " " * (7 - action.count_codepoints())
        print("   " + action + gap + "Node " + String(nodes[k].id) + " (" + nodes[k].name + "): " + plan[k].reason)
    print(
        "   " + String(counts.get("reuse", 0)) + " reused, " + String(counts.get("run", 0)) + " run, "
        + String(counts.get("maybe", 0)) + " depend on the output of others"
    )
