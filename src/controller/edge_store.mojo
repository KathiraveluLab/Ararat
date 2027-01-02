from std.collections import Dict, List
from std.python import Python, PythonObject
from src.core.feedback import detect_feedback_edges
from src.core.hyperedge import Hyperedge
from src.core.loop_goal import LoopProgress, check_loop_goals


def check_endpoints(edges: List[Hyperedge], node_ids: List[Int]) raises:
    """Raise an error for a hyperedge without sources or destinations, or with an unknown one."""
    var known = Dict[Int, Bool]()
    for i in range(len(node_ids)):
        known[node_ids[i]] = True
    for i in range(len(edges)):
        var context = "[Neo4j Orchestrator Error] Hyperedge '" + edges[i].label + "' (ID " + String(edges[i].id) + ")"
        if len(edges[i].source_ids) == 0:
            raise Error(context + " has empty sources")
        if len(edges[i].destination_ids) == 0:
            raise Error(context + " has empty destinations")
        for j in range(len(edges[i].source_ids)):
            if edges[i].source_ids[j] not in known:
                raise Error(context + " references unknown source node ID: " + String(edges[i].source_ids[j]))
        for j in range(len(edges[i].destination_ids)):
            if edges[i].destination_ids[j] not in known:
                raise Error(context + " references unknown destination node ID: " + String(edges[i].destination_ids[j]))


def _python_ids(ids: List[Int]) raises -> PythonObject:
    var values = Python.list()
    for i in range(len(ids)):
        values.append(ids[i])
    return values


def hotswap_feedback_ids(saved: PythonObject, edges: List[Hyperedge]) raises -> List[Int]:
    """Reuse feedback choices when the routing and explicit overrides are unchanged."""
    var feedback = List[Int]()
    if len(edges) == 0:
        return feedback^
    var builtins = Python.import_module("builtins")
    if len(saved) != len(edges):
        return detect_feedback_edges(edges)
    var previous = Python.dict()
    for row in saved:
        if row["effective"] is None:
            return detect_feedback_edges(edges)
        previous[row["id"]] = Python.list(
            builtins.sorted(row["sources"]), builtins.sorted(row["destinations"]), row["override"],
        )
        if Bool(row["effective"]):
            feedback.append(Int(py=row["id"]))
    var requested = Python.dict()
    for i in range(len(edges)):
        ref edge = edges[i]
        var override = Python.none()
        if edge.is_feedback is not None:
            override = edge.is_feedback.value()
        requested[edge.id] = Python.list(
            builtins.sorted(_python_ids(edge.source_ids)), builtins.sorted(_python_ids(edge.destination_ids)), override,
        )
    if len(previous) == len(edges) and Bool(previous.__eq__(requested)):
        return feedback^
    return detect_feedback_edges(edges)


def replace_edges(tx: PythonObject, edges: List[Hyperedge], feedback_ids: List[Int]) raises:
    """
    Replace all hyperedges in the caller's transaction, with two queries however many there are. Forward
    hyperedges start IDLE, or ACTIVE if all their sources have completed. Feedback hyperedges start
    ACTIVE, so that a loop can begin. A loop that keeps the ID of its feedback
    hyperedge keeps its round count, so a hot-swap does not give it more rounds than it may have. The value
    of its last round is not kept, because the new goal may check another field.
    """
    var builtins = Python.import_module("builtins")
    var progress = Python.dict()
    var names = builtins.list()  # As parameters, so that Neo4j does not warn before the first loop.
    names.append("rounds")
    names.append("loop_ended")
    var stored = Python.dict()
    stored["names"] = names
    for row in builtins.list(tx.run(
        "MATCH (e:Hyperedge) "
        "WITH e, e.id AS id, coalesce(e[$names[0]], 0) AS rounds, coalesce(e[$names[1]], '') AS ended "
        "DETACH DELETE e "
        "WITH id, rounds, ended WHERE rounds > 0 RETURN id, rounds, ended",
        stored,
    )):
        progress[row["id"]] = row

    var rows = builtins.list()
    for i in range(len(edges)):
        ref edge = edges[i]
        var is_feedback = edge.id in feedback_ids
        var row = Python.dict()
        row["id"] = edge.id
        row["label"] = edge.label
        row["status"] = "ACTIVE" if is_feedback else "IDLE"
        row["is_blocking"] = edge.is_blocking
        row["is_feedback"] = is_feedback
        row["override"] = Python.none()
        if edge.is_feedback is not None:
            row["override"] = edge.is_feedback.value()
        row["until"] = edge.until
        row["max_rounds"] = edge.max_rounds
        row["rounds"] = 0
        row["ended"] = ""
        if is_feedback and row["id"] in progress:
            row["rounds"] = progress[row["id"]]["rounds"]
            row["ended"] = progress[row["id"]]["ended"]
        row["sources"] = _python_ids(edge.source_ids)
        row["destinations"] = _python_ids(edge.destination_ids)
        rows.append(row)
    var parameters = Python.dict()
    parameters["edges"] = rows
    tx.run(
        "UNWIND $edges AS edge "
        "CREATE (e:Hyperedge {id: edge.id, label: edge.label, status: edge.status, "
        "is_blocking: edge.is_blocking, is_feedback: edge.is_feedback, "
        "is_feedback_override: edge.override, ack_status: 'NONE', until: edge.until, "
        "max_rounds: edge.max_rounds, rounds: edge.rounds, loop_ended: edge.ended, last_value: ''}) "
        "WITH e, edge UNWIND edge.sources AS id MATCH (n:ServiceNode {id: id}) CREATE (n)-[:OUTFLOW]->(e) "
        "WITH DISTINCT e, edge UNWIND edge.destinations AS id MATCH (n:ServiceNode {id: id}) CREATE (e)-[:INFLOW]->(n) "
        # Feedback edges already start ACTIVE. Keep their bootstrap state.
        "WITH DISTINCT e WHERE e.status = 'IDLE' AND NOT EXISTS { "
        "  MATCH (source:ServiceNode)-[:OUTFLOW]->(e) WHERE coalesce(source.status, '') <> 'COMPLETED' "
        "} "
        "SET e.status = 'ACTIVE', "
        "    e.ack_status = CASE WHEN e.is_blocking THEN 'CONFIRMED' ELSE 'ASYNC_EMITTED' END",
        parameters,
    ).consume()


def check_stored_goals(edges: List[Hyperedge], feedback_ids: List[Int], json_fields: PythonObject) raises:
    """Check the goals of new hyperedges against the [id, json_fields] of the nodes that are already in the graph."""
    var declared = Dict[Int, String]()
    for i in range(len(json_fields)):
        declared[Int(py=json_fields[i][0])] = String(json_fields[i][1])
    check_loop_goals(edges, feedback_ids, declared)


def finish_round(tx: PythonObject, edge: PythonObject, node_id: Int, json_output: Optional[String]) raises -> LoopProgress:
    """
    Count a round of the loop that this feedback hyperedge closes, and save whether it was the last.
    `node_id` is the source that completed just now, with `json_output`.
    """
    var until = String(edge["until"])
    var progress = LoopProgress(Int(py=edge["rounds"]), "", String(edge["last_value"]))
    var output = String("")
    if until != "":
        var goal = Python.import_module("json").loads(until)
        var node = Int(py=goal.get("node", edge["source"]))
        if node == node_id and json_output:
            output = json_output.value()
        else:
            var parameters = Python.dict()
            parameters["id"] = node
            output = String(tx.run("MATCH (n:ServiceNode {id: $id}) RETURN n.json_output AS output", parameters).single()["output"])
    progress.finish_round(until, Int(py=edge["max_rounds"]), output)
    var parameters = Python.dict()
    parameters["id"] = edge["eid"]
    parameters["rounds"] = progress.rounds
    parameters["ended"] = progress.ended
    parameters["last_value"] = progress.last_value
    tx.run(
        "MATCH (e:Hyperedge {id: $id}) SET e.rounds = $rounds, e.loop_ended = $ended, e.last_value = $last_value",
        parameters,
    ).consume()
    return progress^


def reopen_ended_loops(tx: PythonObject) raises:
    """
    An outer loop that starts another round resets the nodes of the loops inside it. Let those
    that had ended count from the start again.
    """
    tx.run(
        "MATCH (:ServiceNode {status: 'PENDING'})-[:OUTFLOW]->(e:Hyperedge) "
        "WHERE coalesce(e.loop_ended, '') <> '' SET e.rounds = 0, e.loop_ended = '', e.last_value = ''"
    ).consume()


def describe_loops(session: PythonObject) raises -> Tuple[List[String], Bool]:
    """One line for each loop with a goal or a limit, and whether all of them have ended."""
    var lines = List[String]()
    var all_ended = True
    for row in Python.import_module("builtins").list(session.run(
        "MATCH (e:Hyperedge) WHERE coalesce(e.until, '') <> '' OR coalesce(e.max_rounds, 0) > 0 "
        "RETURN e.label AS label, e.rounds AS rounds, e.loop_ended AS ended ORDER BY e.id"
    )):
        var progress = LoopProgress(Int(py=row["rounds"]), String(row["ended"]))
        lines.append(progress.describe(String(row["label"])))
        all_ended = all_ended and progress.ended != ""
    return (lines^, all_ended)
