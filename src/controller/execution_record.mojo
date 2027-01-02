from std.python import Python, PythonObject
from src.infra.saved_results import SavedResult


def create_execution_record() -> String:
    """
    Cypher that appends an immutable :ExecutionRecord to the node `n`, with a :USED relationship to
    each execution whose JSON output it read. It takes $record (see execution_record) and the
    variable `worker`, and leaves only `n`, in one row.
    The record names the host the node was placed on, and the policy that chose it. That is not always
    the active one, because a running node keeps its host when the policy is switched. A node that was
    not placed has no host, and gets the active policy. A reused result has no host either: nothing ran.
    """
    return (
        "OPTIONAL MATCH (p:ControlPolicy {id: 'active'}) "
        "CREATE (n)-[:EXECUTED]->(r:ExecutionRecord {"
        "node_id: n.id, node_name: n.name, worker_id: worker, "
        "status: $record.status, timestamp_utc: $record.timestamp_utc, output_sha256: $record.output_sha256, "
        "output_bytes: $record.output_bytes, platform: n.platform, image: n.image, "
        "policy: coalesce(n[$record.placement[0]], p.policy, 'LATENCY_FIRST'), "
        "policy_weights: n[$record.placement[1]], "
        "host: CASE WHEN $record.reused_from = '' THEN n[$record.placement[2]] END, "
        "failure_reason: $record.failure_reason, "
        "failure_detail: $record.failure_detail, "
        "execution_id: n.execution_id, json_sha256: $record.json_sha256, json_bytes: $record.json_bytes, "
        "arguments: coalesce(n.arguments, ''), parameters: coalesce(n.parameters, ''), "
        "reused_from: $record.reused_from, reused_worker: $record.reused_worker, reused_time: $record.reused_time}) "
        "WITH n, r "
        "OPTIONAL MATCH (used:ExecutionRecord) WHERE used.execution_id IN n.json_input_executions "
        "FOREACH (_ IN CASE WHEN used IS NULL THEN [] ELSE [1] END | CREATE (r)-[:USED]->(used)) "
        "WITH DISTINCT n "
    )


def execution_record(
    status: String, output: String, failure_reason: String = "", failure_detail: String = "",
    json_output: Optional[String] = None, reused: Optional[SavedResult] = None,
) raises -> PythonObject:
    """
    The $record of create_execution_record: size and SHA-256 digest of the complete output, and the
    UTC time. A failed attempt has no output, so its record has no digest or size. A json_io node's
    record also has the size and digest of its JSON output. A reused result has the digest of what the
    service printed when it ran, and `reused_from` says which execution that was.
    """
    var hashlib = Python.import_module("hashlib")
    var clock = Python.import_module("datetime")
    var builtins = Python.import_module("builtins")
    var record = Python.dict()
    record["status"] = status
    record["timestamp_utc"] = clock.datetime.now(clock.timezone.utc).isoformat()
    record["failure_reason"] = failure_reason
    record["failure_detail"] = failure_detail
    # A graph that was never placed lacks these keys, which Neo4j would warn about.
    record["placement"] = Python.list("placement_policy", "placement_weights", "placement_host")

    record["output_sha256"] = Python.none()
    record["output_bytes"] = Python.none()
    if reused:
        record["output_sha256"] = reused.value().stdout_sha256
        record["output_bytes"] = reused.value().stdout_bytes
    elif status == "COMPLETED":
        var raw = builtins.str(output).encode("utf-8")
        record["output_sha256"] = hashlib.sha256(raw).hexdigest()
        record["output_bytes"] = builtins.len(raw)

    record["json_sha256"] = Python.none()
    record["json_bytes"] = Python.none()
    if json_output:
        var raw = builtins.str(json_output.value()).encode("utf-8")
        record["json_sha256"] = hashlib.sha256(raw).hexdigest()
        record["json_bytes"] = builtins.len(raw)

    record["reused_from"] = reused.value().execution_id if reused else String("")
    record["reused_worker"] = reused.value().worker_id if reused else String("")
    record["reused_time"] = reused.value().finished_at if reused else String("")
    return record^
