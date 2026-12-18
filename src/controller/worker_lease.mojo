from std.python import Python, PythonObject
from src.infra.launcher import LaunchMonitor


def claim_parameters(node_id: Int, token: String) raises -> PythonObject:
    var parameters = Python.dict()
    parameters["node_id"] = node_id
    parameters["claim_token"] = token
    return parameters^


def lock_claim(tx: PythonObject, node_id: Int, token: String, expired: Bool) raises -> PythonObject:
    """Take the write lock before comparing the token and deadline."""
    var parameters = claim_parameters(node_id, token)
    parameters["expired"] = expired
    var query = (
        "MATCH (n:ServiceNode {id: $node_id}) "
        "SET n._lease_lock = true REMOVE n._lease_lock "
        "WITH n WHERE n.status = 'RUNNING' AND n.claim_token = $claim_token "
        "AND (n.claim_expires_ms <= datetime.realtime().epochMillis) = $expired "
        "RETURN n.claimed_by AS worker, "
        "coalesce(n.retry_on_worker_loss, false) AND coalesce(n.crash_replays, 0) = 0 AS can_replay"
    )
    return tx.run(query, parameters).single()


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
