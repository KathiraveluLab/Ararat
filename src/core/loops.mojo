"""Finds the loops of a workflow. Used to check feedback hyperedges and to report loops when a workflow is loaded."""

from std.collections import Dict, List
from src.core.hyperedge import Hyperedge


struct Loops(Copyable, Movable):
    """
    The loops of a workflow, as groups of nodes. Two nodes are in the same group if each of them can be
    reached from the other, so loops that share a node, or that are inside another loop, form one group.
    """

    var groups: List[List[Int]]  # Node IDs, both the groups and their members ordered by lowest ID.
    var group_of: Dict[Int, Int]  # Node ID -> its position in groups. Nodes outside of a loop are missing.

    def __init__(out self):
        self.groups = List[List[Int]]()
        self.group_of = Dict[Int, Int]()

    def closed_by(self, edge: Hyperedge) raises -> Int:
        """The group in which this hyperedge leads from one member to another one, or -1."""
        for s in range(len(edge.source_ids)):
            var group = self.group_of.get(edge.source_ids[s], -1)
            if group == -1:
                continue
            for d in range(len(edge.destination_ids)):
                if self.group_of.get(edge.destination_ids[d], -1) == group:
                    return group
        return -1


def find_loops(edges: List[Hyperedge]) raises -> Loops:
    """
    Tarjan's algorithm for strongly connected components. It visits each node and connection once, so there is
    no limit on the length of a loop, and it uses a stack instead of recursion, like detect_feedback_edges.
    """
    var ids = List[Int]()
    for i in range(len(edges)):
        ids.extend(edges[i].source_ids.copy())
        ids.extend(edges[i].destination_ids.copy())
    sort(ids)
    var index = Dict[Int, Int]()  # Node ID -> 0..n-1 in ID order.
    var nodes = List[Int]()
    for i in range(len(ids)):
        if ids[i] not in index:
            index[ids[i]] = len(nodes)
            nodes.append(ids[i])
    var n = len(nodes)

    var targets = List[List[Int]]()
    for _ in range(n):
        targets.append(List[Int]())
    var leads_to_itself = List[Bool](length=n, fill=False)
    for i in range(len(edges)):
        for s in range(len(edges[i].source_ids)):
            var source = index[edges[i].source_ids[s]]
            for d in range(len(edges[i].destination_ids)):
                var target = index[edges[i].destination_ids[d]]
                targets[source].append(target)
                if source == target:
                    leads_to_itself[source] = True

    var visited_as = List[Int](length=n, fill=-1)  # Its position in the order of visits.
    var lowest = List[Int](length=n, fill=0)  # The earliest open node that can be reached from here.
    var component = List[Int](length=n, fill=-1)  # Set once all nodes of the component are known.
    var next_target = List[Int](length=n, fill=0)
    var sizes = List[Int]()  # Of the components.
    var open = List[Int]()  # Visited nodes without a component yet.
    var visited = 0
    for start in range(n):
        if visited_as[start] != -1:
            continue
        var path = List[Int]()
        path.append(start)
        while len(path) > 0:
            var node = path[len(path) - 1]
            if visited_as[node] == -1:
                visited_as[node] = visited
                lowest[node] = visited
                visited += 1
                open.append(node)
            if next_target[node] < len(targets[node]):
                var target = targets[node][next_target[node]]
                next_target[node] += 1
                if visited_as[target] == -1:
                    path.append(target)
                elif component[target] == -1:
                    lowest[node] = min(lowest[node], visited_as[target])
                continue
            _ = path.pop()
            if len(path) > 0:
                var before = path[len(path) - 1]
                lowest[before] = min(lowest[before], lowest[node])
            if lowest[node] == visited_as[node]:
                var size = 0
                while component[node] == -1:
                    component[open.pop()] = len(sizes)
                    size += 1
                sizes.append(size)

    var loops = Loops()
    var group_of_component = Dict[Int, Int]()
    for k in range(n):  # In ID order, which also orders the groups.
        if sizes[component[k]] == 1 and not leads_to_itself[k]:
            continue
        if component[k] not in group_of_component:
            group_of_component[component[k]] = len(loops.groups)
            loops.groups.append(List[Int]())
        var group = group_of_component[component[k]]
        loops.groups[group].append(nodes[k])
        loops.group_of[nodes[k]] = group
    return loops^
