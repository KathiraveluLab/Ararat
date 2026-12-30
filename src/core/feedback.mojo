from std.collections import Dict, List
from src.core.hyperedge import Hyperedge


def _check_true_flags(edges: List[Hyperedge]) raises:
    """
    Raises an error if an edge marked is_feedback=True is not part of a loop, i.e. none of its
    destinations leads back to one of its sources.
    """
    var neighbours = Dict[Int, List[Int]]()
    for i in range(len(edges)):
        for s in range(len(edges[i].source_ids)):
            var src = edges[i].source_ids[s]
            if src not in neighbours:
                neighbours[src] = List[Int]()
            for d in range(len(edges[i].destination_ids)):
                neighbours[src].append(edges[i].destination_ids[d])
    for i in range(len(edges)):
        if edges[i].is_feedback is None or not edges[i].is_feedback.value():
            continue
        var reached = Dict[Int, Bool]()
        var to_visit = List[Int]()
        for d in range(len(edges[i].destination_ids)):
            reached[edges[i].destination_ids[d]] = True
            to_visit.append(edges[i].destination_ids[d])
        while len(to_visit) > 0:
            var node = to_visit.pop()
            if node not in neighbours:
                continue
            for k in range(len(neighbours[node])):
                var nxt = neighbours[node][k]
                if nxt not in reached:
                    reached[nxt] = True
                    to_visit.append(nxt)
        var in_loop = False
        for s in range(len(edges[i].source_ids)):
            if edges[i].source_ids[s] in reached:
                in_loop = True
        if not in_loop:
            raise Error(
                "Hyperedge " + String(edges[i].id) + " has 'is_feedback' set to true but is not part of a loop."
            )


def _find_back_edges(
    edges: List[Hyperedge],
    feedback: List[Bool],
    mut back_edges: List[Bool],
    mut replacements: List[Bool],
) raises -> Bool:
    """
    Runs one DFS over the workflow, ignoring the edges already in feedback. The lists hold one
    value per edge. Fills back_edges with the unflagged edges that close a loop, and replacements
    with the edges to use instead when a loop closes on an edge marked is_feedback=False.
    Returns True if there are replacements. Uses a stack instead of recursion so long workflows
    do not overflow the call stack.
    """
    var node_ids = List[Int]()
    for i in range(len(edges)):
        for j in range(len(edges[i].source_ids)):
            node_ids.append(edges[i].source_ids[j])
        for j in range(len(edges[i].destination_ids)):
            node_ids.append(edges[i].destination_ids[j])
    sort(node_ids)

    # Number the nodes 0..n-1 in id order, so the lowest id comes first
    var index = Dict[Int, Int]()
    for i in range(len(node_ids)):
        if node_ids[i] not in index:
            index[node_ids[i]] = len(index)
    var n = len(index)

    var arrow_nodes = List[List[Int]]()  # for each node: the nodes it points to
    var arrow_edges = List[List[Int]]()  # for each node: the edge used for each arrow
    for _ in range(n):
        arrow_nodes.append(List[Int]())
        arrow_edges.append(List[Int]())
    var in_degree = List[Int](length=n, fill=0)
    for i in range(len(edges)):
        if feedback[i]:
            continue
        for s in range(len(edges[i].source_ids)):
            var src = index[edges[i].source_ids[s]]
            for d in range(len(edges[i].destination_ids)):
                var dst = index[edges[i].destination_ids[d]]
                arrow_nodes[src].append(dst)
                arrow_edges[src].append(i)
                in_degree[dst] += 1

    var state = List[Int](length=n, fill=0)  # 0 = white (unvisited), 1 = grey (on path), 2 = black (done)
    var next_arrow = List[Int](length=n, fill=0)
    var replaced = False
    for step in range(2 * n):  # first the nodes with no incoming edges, then all the others
        var start = step % n
        if state[start] != 0 or (step < n and in_degree[start] != 0):
            continue
        state[start] = 1
        var path = List[Int]()  # nodes on the current path
        var path_edges = List[Int]()  # path_edges[k] leads from path[k] to path[k + 1]
        path.append(start)
        while len(path) > 0:
            var node = path[len(path) - 1]
            if next_arrow[node] == len(arrow_nodes[node]):  # every arrow of this node is checked
                state[node] = 2
                _ = path.pop()
                if len(path_edges) > 0:
                    _ = path_edges.pop()
                continue
            var nxt = arrow_nodes[node][next_arrow[node]]
            var e = arrow_edges[node][next_arrow[node]]
            next_arrow[node] += 1
            if state[nxt] == 0:
                state[nxt] = 1
                path.append(nxt)
                path_edges.append(e)
            elif state[nxt] == 1 and edges[e].is_feedback is None:
                back_edges[e] = True
            elif state[nxt] == 1:
                # Marked false: walk back along the loop to the nearest unflagged edge
                var choice = -1
                var already_replaced = False
                var k = len(path) - 1
                while path[k] != nxt:
                    k -= 1
                    if replacements[path_edges[k]]:
                        already_replaced = True
                    if choice == -1 and edges[path_edges[k]].is_feedback is None:
                        choice = path_edges[k]
                if already_replaced:
                    continue
                if choice == -1:
                    raise Error("A loop has 'is_feedback' set to false on every edge, so it can never start.")
                replacements[choice] = True
                replaced = True
    return replaced


def detect_feedback_edges(edges: List[Hyperedge]) raises -> List[Int]:
    """
    Returns the ids of the hyperedges that close a loop.
    An explicit is_feedback value is respected; otherwise back-edges are found with DFS,
    starting from nodes with no incoming edges, then from the lowest unvisited node id.
    Raises an error if an edge marked true is not in a loop, or a loop has only false edges.
    Must stay consistent with detect_feedback_edges in scripts/northbound_api.py.
    """
    _check_true_flags(edges)
    var feedback = List[Bool]()
    for i in range(len(edges)):
        feedback.append(edges[i].is_feedback is not None and edges[i].is_feedback.value())
    while True:
        var back_edges = List[Bool](length=len(edges), fill=False)
        var replacements = List[Bool](length=len(edges), fill=False)
        var replaced = _find_back_edges(edges, feedback, back_edges, replacements)
        for i in range(len(edges)):
            if replacements[i] or (not replaced and back_edges[i]):
                feedback[i] = True
        if not replaced:
            break
    var feedback_ids = List[Int]()
    for i in range(len(edges)):
        if feedback[i]:
            feedback_ids.append(edges[i].id)
    return feedback_ids^
