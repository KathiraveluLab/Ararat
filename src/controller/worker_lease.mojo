from std.python import Python, PythonObject
from src.infra.launcher import LaunchMonitor


def claim_parameters(node_id: Int, token: String) raises -> PythonObject:
    var parameters = Python.dict()
    parameters["node_id"] = node_id
    parameters["claim_token"] = token
    return parameters^


def lock_claim(tx: PythonObject, node_id: Int, token: String, expired: Bool) raises -> PythonObject:
    """
    Take the write lock before comparing the token and deadline. A claim that has not expired
    is locked to save its result, so its token is kept with that result (see result_was_saved).
    """
    var parameters = claim_parameters(node_id, token)
    parameters["expired"] = expired
    var query = (
        "MATCH (n:ServiceNode {id: $node_id}) "
        "SET n._lease_lock = true REMOVE n._lease_lock "
        "WITH n WHERE n.status = 'RUNNING' AND n.claim_token = $claim_token "
        "AND (n.claim_expires_ms <= datetime.realtime().epochMillis) = $expired "
        "FOREACH (_ IN CASE WHEN $expired THEN [] ELSE [1] END | SET n.saved_token = $claim_token) "
        "RETURN n.claimed_by AS worker, "
        "coalesce(n.retry_on_worker_loss, false) AND coalesce(n.crash_replays, 0) = 0 AS can_replay"
    )
    return tx.run(query, parameters).single()


def result_was_saved(session: PythonObject, node_id: Int, token: String) raises -> Bool:
    """Whether the result of this attempt is in the graph. Answers that when the reply to a commit was lost."""
    return session.run(
        "MATCH (n:ServiceNode {id: $node_id}) WHERE n.saved_token = $claim_token RETURN n.id AS id",
        claim_parameters(node_id, token),
    ).single() is not None


def json_inputs() -> String:
    """Cypher for what a json_io node `n` can read: each producer, with its output if a hyperedge delivers it."""
    return (
        "CASE WHEN n.json_io THEN "
        "  [(n)<-[:INFLOW]-(e:Hyperedge)<-[:OUTFLOW]-(source:ServiceNode) WHERE source.json_io | "
        "   {id: source.id, execution_id: source.json_execution_id, "
        "    output: CASE WHEN e.status = 'ACTIVE' THEN source.json_output END}] "
        "ELSE [] END "
    )


def wait_for_json_inputs() -> String:
    """
    Cypher that makes a claim of a json_io node `n` wait until the outputs it will read are completely saved. A
    hyperedge can already be seen as ACTIVE while the commit that activates it still writes the output of its source.
    That commit holds the lock of the hyperedge until it is done. The locks are taken in the order of the IDs, as in
    save_completion.
    """
    return (
        "OPTIONAL MATCH (n)<-[:INFLOW]-(delivering:Hyperedge {status: 'ACTIVE'}) WHERE n.json_io "
        "WITH n, delivering ORDER BY delivering.id "
        "FOREACH (_ IN CASE WHEN delivering IS NULL THEN [] ELSE [1] END | "
        "  SET delivering._read_lock = true REMOVE delivering._read_lock) "
        "WITH DISTINCT n "
    )


def note_json_inputs() -> String:
    """Cypher for SET that keeps, for provenance, which executions the inputs came from."""
    return (
        "n.json_input_executions = CASE WHEN n.json_io THEN "
        "  [p IN json_producers WHERE p.output IS NOT NULL | p.execution_id] END "
    )


def claim_columns() -> String:
    """What a worker needs to know about the node it claimed, and whether claims of others have expired."""
    return (
        "n.id AS id, n.name AS name, n.platform AS platform, n.image AS image, "
        "n.claim_token AS claim_token, coalesce(n.json_io, false) AS json_io, "
        "coalesce(n.json_input, '') AS json_input, coalesce(n.json_fields, '') AS json_fields, json_producers, "
        "coalesce(n.timeout_ms, 0) AS timeout_ms, coalesce(n.max_attempts, 3) AS max_attempts, "
        "coalesce(n.retry_delay_ms, 0) AS retry_delay_ms, coalesce(n.arguments, '') AS arguments, "
        "coalesce(n.reuse, false) AS reuse, coalesce(n.reuse_files, '') AS reuse_files, "
        "EXISTS { MATCH (lost:ServiceNode {status: 'RUNNING'}) WHERE lost.claim_token IS NOT NULL "
        "AND lost.claim_expires_ms <= datetime.realtime().epochMillis } AS expired_claims"
    )


def find_live_claim(session: PythonObject, token: String) raises -> PythonObject:
    """
    The node held by this token, or None. Answers whether a claim was made when its reply was lost.
    The JSON inputs were in that reply, so they are read and noted again.
    """
    var parameters = Python.dict()
    parameters["claim_token"] = token
    return session.run(
        "MATCH (n:ServiceNode {status: 'RUNNING', claim_token: $claim_token}) "
        "WHERE n.claim_expires_ms > datetime.realtime().epochMillis "
        "WITH n, " + json_inputs() + "AS json_producers "
        "SET " + note_json_inputs() +
        "RETURN " + claim_columns(),
        parameters,
    ).single()


struct WorkerLease(LaunchMonitor):
    var session: PythonObject
    var node_id: Int
    var token: String
    var duration_ms: Int

    def __init__(out self, session: PythonObject, node_id: Int, token: String, duration_ms: Int):
        self.session = session.copy()
        self.node_id = node_id
        self.token = token.copy()
        self.duration_ms = duration_ms

    def renew(self) raises -> Bool:
        var parameters = claim_parameters(self.node_id, self.token)
        parameters["lease_ms"] = self.duration_ms
        var query = (
            "MATCH (n:ServiceNode {id: $node_id}) "
            "SET n._lease_lock = true REMOVE n._lease_lock "
            "WITH n, datetime.realtime().epochMillis AS now "
            "WHERE n.status = 'RUNNING' AND n.claim_token = $claim_token "
            "AND n.claim_expires_ms > now "
            "SET n.claim_expires_ms = now + $lease_ms "
            "RETURN n.id AS id"
        )
        return self.session.run(query, parameters).single() is not None
