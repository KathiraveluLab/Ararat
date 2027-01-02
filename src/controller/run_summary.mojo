from std.collections import Dict, List
from src.core.hyperedge import Hyperedge


struct NodeState(Copyable, Movable):
    """What a backend knows about one node when a run, or one pass of it, is over."""

    var id: Int
    var name: String
    var join_mode: String
    var status: String  # PENDING, RUNNING, COMPLETED, FAILED or BLOCKED
    var runs: Int  # How often the node has completed.
    var ready: Bool  # It can start now, whatever failed before it.
    var reused: Int  # How often it completed with a saved result, without starting its service.

    def __init__(
        out self, id: Int, name: String, join_mode: String, status: String, runs: Int = 0, ready: Bool = False,
        reused: Int = 0,
    ):
        self.id = id
        self.name = name
        self.join_mode = join_mode
        self.status = status
        self.runs = runs
        self.ready = ready
        self.reused = reused

    def label(self) -> String:
        return "Node " + String(self.id) + " (" + self.name + ")"

    def is_waiting(self) -> Bool:
        return self.status == "PENDING" or self.status == "BLOCKED"


struct RunOutcome(Copyable, Movable):
    """How a run ended. Both the summary and the table of a sweep go by this."""

    var succeeded: Bool  # No node failed.
    var finished: Bool  # Nothing was cut short. Only says something if no node failed.

    def __init__(out self, succeeded: Bool, finished: Bool):
        self.succeeded = succeeded
        self.finished = finished

    def title(self) -> String:
        if not self.succeeded:
            return "WORKFLOW COMPLETED WITH FAILURES"
        return "WORKFLOW COMPLETED SUCCESSFULLY" if self.finished else "WORKFLOW NOT FINISHED"


def find_blockers(nodes: List[NodeState], edges: List[Hyperedge], feedback: List[Bool]) raises -> List[List[Int]]:
    """
    For each node, the positions of the failed nodes that keep it from running.

    An ALL node cannot run once one of its hyperedges is dead, an ANY node once all of them
    are. A hyperedge is dead if one of its sources failed or cannot run. Feedback hyperedges
    never hold a node back, so they are left out. They can let an ANY node start, which the
    backend reports as ready, and a ready node is never blocked.
    """
    var index = Dict[Int, Int]()
    for k in range(len(nodes)):
        index[nodes[k].id] = k
    var outgoing = List[List[Int]]()
    var alive_in = List[Int](length=len(nodes), fill=0)
    for _ in range(len(nodes)):
        outgoing.append(List[Int]())
    for e in range(len(edges)):
        if feedback[e]:
            continue
        for j in range(len(edges[e].source_ids)):
            outgoing[index[edges[e].source_ids[j]]].append(e)
        for j in range(len(edges[e].destination_ids)):
            alive_in[index[edges[e].destination_ids[j]]] += 1

    # Spread from the failed nodes to every node that can no longer run.
    var stuck = List[Bool](length=len(nodes), fill=False)
    var dead = List[Bool](length=len(edges), fill=False)
    var queue = List[Int]()
    for k in range(len(nodes)):
        if nodes[k].status == "FAILED":
            queue.append(k)
    while len(queue) > 0:
        var source = queue.pop()
        for j in range(len(outgoing[source])):
            var e = outgoing[source][j]
            if dead[e]:
                continue
            dead[e] = True
            for d in range(len(edges[e].destination_ids)):
                var k = index[edges[e].destination_ids[d]]
                alive_in[k] -= 1
                if stuck[k] or nodes[k].ready or not nodes[k].is_waiting():
                    continue
                if nodes[k].join_mode != "ANY" or alive_in[k] == 0:
                    stuck[k] = True
                    queue.append(k)

    # A node can have several failures upstream. Walk from each one, through stuck nodes only.
    var blockers = List[List[Int]]()
    for _ in range(len(nodes)):
        blockers.append(List[Int]())
    for failed in range(len(nodes)):
        if nodes[failed].status != "FAILED":
            continue
        queue.append(failed)
        while len(queue) > 0:
            var source = queue.pop()
            for j in range(len(outgoing[source])):
                var e = outgoing[source][j]
                for d in range(len(edges[e].destination_ids)):
                    var k = index[edges[e].destination_ids[d]]
                    var found = len(blockers[k])
                    if stuck[k] and (found == 0 or blockers[k][found - 1] != failed):
                        blockers[k].append(failed)
                        queue.append(k)
    return blockers^


def describe_blockers(nodes: List[NodeState], blockers: List[Int]) -> String:
    var text = String("blocked by failed ")
    for i in range(len(blockers)):
        if i > 0:
            text += ", "
        text += nodes[blockers[i]].label()
    return text^


def describe_unfinished(
    nodes: List[NodeState], edges: List[Hyperedge], feedback: List[Bool], ended_because: String
) raises -> List[String]:
    """
    One line for each node that a failure keeps from running, and for each that never had its
    turn. A node of a loop that has run and only waits for the next round needs no line.
    """
    var blockers = find_blockers(nodes, edges, feedback)
    var lines = List[String]()
    for k in range(len(nodes)):
        if not nodes[k].is_waiting():
            continue
        var reason: String
        if len(blockers[k]) > 0:
            reason = describe_blockers(nodes, blockers[k])
        elif nodes[k].status == "BLOCKED":
            reason = "blocked by an earlier failure"  # The hyperedges changed since then.
        elif nodes[k].runs == 0:
            reason = ended_because
        else:
            continue
        var what = String(" did not run: ")
        if nodes[k].runs > 0:
            what = " ran " + String(nodes[k].runs) + "x and then stopped: "
        lines.append(nodes[k].label() + what + reason)
    return lines^


def print_run_summary(title: String, lines: List[String], nodes: List[NodeState]):
    var completed = 0
    var reused = 0
    var runs = 0
    for k in range(len(nodes)):
        reused += nodes[k].reused
        runs += nodes[k].runs
        if nodes[k].runs > 0:
            completed += 1
    print("\n" + "="*40)
    print(" " + title)
    for i in range(len(lines)):
        print("   -> " + lines[i])
    if len(nodes) > 0:
        print("   " + String(completed) + " of " + String(len(nodes)) + " nodes completed at least once")
    if reused > 0:
        print("   " + String(reused) + " of " + String(runs) + " results were reused from earlier executions")
    print("="*40)
