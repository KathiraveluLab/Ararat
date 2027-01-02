from std.python import Python, PythonObject
from src.controller.execution_record import create_execution_record, execution_record
from src.controller.worker_lease import claim_parameters
from src.infra.launcher import output_summary
from src.infra.saved_results import SavedResult


def save_completion(
    tx: PythonObject, node_id: Int, token: String, output: String,
    json_output: Optional[String] = None, reused: Optional[SavedResult] = None,
) raises -> PythonObject:
    """
    Checks the claim and saves the result, its execution record and the hyperedges it activates in
    one statement of the caller's transaction, because each statement costs a round trip while the
    node is locked. Returns the activated hyperedges, or None if the claim is gone and nothing was
    changed.

    The order of the parts matters:
    - The node is locked before the token and the deadline are compared, so the claim cannot be
      taken away in between.
    - The node is COMPLETED before its hyperedges are locked, and each hyperedge is locked before
      the other sources are looked at. So of several sources that finish at the same time, the last
      one sees all others and activates the hyperedge.
    - The hyperedges are locked in the order of their IDs, so that two workers that share more than
      one do not wait for each other in a circle.
    """
    var parameters = claim_parameters(node_id, token)
    parameters["output"] = output_summary(output)
    parameters["json_output"] = Python.none()
    if json_output:
        parameters["json_output"] = json_output.value()
    parameters["record"] = execution_record("COMPLETED", output, json_output=json_output, reused=reused)
    var query = (
        "MATCH (n:ServiceNode {id: $node_id}) "
        "SET n._lease_lock = true REMOVE n._lease_lock "
        "WITH n, n.claimed_by AS worker "
        "WHERE n.status = 'RUNNING' AND n.claim_token = $claim_token "
        "AND n.claim_expires_ms > datetime.realtime().epochMillis "
        "SET n.status = 'COMPLETED', n.last_output = $output, n.crash_replays = 0, n.saved_token = $claim_token "
        "FOREACH (_ IN CASE WHEN $json_output IS NULL THEN [] ELSE [1] END | "
        "  SET n.json_output = $json_output, n.json_execution_id = n.execution_id) "
        "REMOVE n.claim_token, n.claim_expires_ms, n.claimed_by, n.failure_reason, n.failure_detail "
        "WITH n, worker " + create_execution_record() +
        "OPTIONAL MATCH (n)-[:OUTFLOW]->(edge:Hyperedge) "
        "WITH n, edge ORDER BY edge.id "
        "FOREACH (_ IN CASE WHEN edge IS NULL THEN [] ELSE [1] END | "
        "  SET edge._act_lock = $node_id REMOVE edge._act_lock) "
        "WITH n, edge, edge IS NOT NULL AND NOT EXISTS { "
        "  MATCH (source:ServiceNode)-[:OUTFLOW]->(edge) WHERE coalesce(source.status, '') <> 'COMPLETED' "
        "} AS is_complete "
        "FOREACH (_ IN CASE WHEN is_complete THEN [1] ELSE [] END | "
        "  SET edge.status = 'ACTIVE', "
        "      edge.ack_status = CASE WHEN edge.is_blocking THEN 'CONFIRMED' ELSE 'ASYNC_EMITTED' END) "
        "RETURN n.id AS id, collect(CASE WHEN is_complete THEN {"
        "eid: edge.id, label: edge.label, is_blocking: edge.is_blocking, is_feedback: edge.is_feedback, "
        "ack_status: edge.ack_status, until: coalesce(edge.until, ''), max_rounds: coalesce(edge.max_rounds, 0), "
        "rounds: coalesce(edge.rounds, 0), last_value: coalesce(edge.last_value, ''), source: n.id} END) AS activated"
    )
    var saved = tx.run(query, parameters).single()
    if saved is None:
        return Python.none()
    return saved["activated"]
