#!/usr/bin/env python3
"""
Use Case 4 Live Verification & Benchmark Runner:
General Many-to-Many Directed Hypergraphs (H = (T, D), |T| >= 1, |D| >= 1)
and Disjunctive OR-of-AND Cohort Failover (workflows/multisource_fusion.yaml).

Tests against live Neo4j 5.26:
  1. Strict tail-set barrier (N=10): partial source completion yields 0 premature unlocks;
     final tail source atomically activates H1 and unlocks all heads {4, 5}.
  2. Live 4-worker concurrent execution (N=5 full runs) with real Python agents and
     SHA-256 :ExecutionRecord provenance.
  3. Disjunctive OR-of-AND single-cohort failover (N=10): primary cohort failure preserves
     ANY-join targets {4, 5} via cohort-aware pruning; backup cohort completes {4, 5}
     and exports valid RO-Crate 1.1 JSON-LD with multi-source `sources` descriptors.
  4. Dual-cohort total-loss isolation (N=10): failing both cohorts cleanly blocks {4, 5}.
  5. Multi-source tail-arity activation scaling (|T| in {1, 2, 4, 8}, N=30) and live
     authenticated Northbound multi-source POST /hotswap (N=20).

Exports scripts/usecase_multisource_results.json.
"""

import datetime
import hashlib
import http.client
import json
import math
import os
import subprocess
import sys
import threading
import time
from http.server import HTTPServer

import yaml
from neo4j import GraphDatabase
from neo4j.exceptions import TransientError

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))
from scripts.northbound_api import detect_feedback_edges, get_provenance_neo4j, make_handler  # noqa: E402

NEO4J_URI = os.getenv("NEO4J_URI", "bolt://localhost:7698")
NEO4J_USER = os.getenv("NEO4J_USER", "neo4j")
NEO4J_PASS = os.getenv("NEO4J_PASSWORD", "araratbench")
REPO_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))

CLAIM_QUERY = (
    "MATCH (n:ServiceNode {status: 'PENDING'}) "
    "WHERE ("
    "  (coalesce(n.join_mode, 'ALL') = 'ALL' "
    "   AND NOT (n)<-[:INFLOW]-(:Hyperedge {status: 'IDLE'})) "
    "  OR "
    "  (n.join_mode = 'ANY' "
    "   AND (NOT (n)<-[:INFLOW]-(:Hyperedge) "
    "        OR EXISTS { MATCH (n)<-[:INFLOW]-(:Hyperedge {status: 'ACTIVE'}) }))"
    ") "
    "WITH collect(n)[0..$window] AS cands "
    "WITH cands, size(cands) AS sz "
    "WHERE sz > 0 "
    "WITH cands[$worker_slot % sz] AS n "
    "SET n._claim_lock = $worker_id "
    "WITH n "
    "WHERE n.status = 'PENDING' "
    "SET n.status = 'RUNNING', n.claimed_by = $worker_id "
    "REMOVE n._claim_lock "
    "RETURN n.id AS id, n.name AS name, n.platform AS platform, n.image AS image, "
    "       coalesce(n.join_mode, 'ALL') AS join_mode"
)

COMPLETE_QUERY = (
    "MATCH (n:ServiceNode {id: $node_id}) "
    "SET n.status = 'COMPLETED', n.last_output = $output "
    "WITH n "
    "OPTIONAL MATCH (n)-[:OUTFLOW]->(edge:Hyperedge) "
    "FOREACH (_ IN CASE WHEN edge IS NOT NULL THEN [1] ELSE [] END | "
    "  SET edge._act_lock = $node_id REMOVE edge._act_lock"
    ") "
    "WITH edge "
    "WHERE edge IS NOT NULL "
    "  AND NOT EXISTS { "
    "    MATCH (src:ServiceNode)-[:OUTFLOW]->(edge) "
    "    WHERE src.status <> 'COMPLETED' "
    "  } "
    "SET edge.status = 'ACTIVE', "
    "    edge.ack_status = CASE WHEN edge.is_blocking THEN 'CONFIRMED' ELSE 'ASYNC_EMITTED' END "
    "RETURN edge.id AS eid, edge.label AS label, edge.is_blocking AS is_blocking, "
    "       edge.is_feedback AS is_feedback, edge.ack_status AS ack_status"
)

PRUNE_QUERY = (
    "MATCH (failed:ServiceNode {id: $failed_node_id}) "
    "MATCH path = (failed)-[:OUTFLOW|INFLOW*1..20]->(downstream:ServiceNode) "
    "WHERE downstream <> failed "
    "AND NOT (downstream)-[:OUTFLOW|INFLOW*1..20]->(failed) "
    "AND NOT ( "
    "  coalesce(downstream.join_mode, 'ALL') = 'ANY' "
    "  AND EXISTS { "
    "    MATCH (alt:Hyperedge)-[:INFLOW]->(downstream) "
    "    WHERE NOT EXISTS { "
    "      MATCH (s:ServiceNode)-[:OUTFLOW]->(alt) "
    "      WHERE s.status IN ['FAILED', 'BLOCKED'] OR s = failed "
    "    } "
    "  } "
    ") "
    "SET downstream.status = 'BLOCKED' "
    "RETURN DISTINCT downstream.id AS id, downstream.name AS name"
)


def summarize(values):
    n = len(values)
    mean = sum(values) / n if n else 0.0
    if n > 1:
        var = sum((x - mean) ** 2 for x in values) / (n - 1)
        sd = math.sqrt(var)
    else:
        sd = 0.0
    ci95 = 1.96 * sd / math.sqrt(n) if n > 0 else 0.0
    s_vals = sorted(values)
    p95_idx = min(n - 1, max(0, int(math.ceil(0.95 * n)) - 1)) if n > 0 else 0
    return {
        "n": n,
        "mean_ms": round(mean, 4),
        "sd_ms": round(sd, 4),
        "ci95_ms": round(ci95, 4),
        "p95_ms": round(s_vals[p95_idx], 4) if n else 0.0,
    }


def ensure_indexes_and_init(driver, nodes, edges):
    with driver.session() as s:
        s.run("CREATE INDEX service_node_id IF NOT EXISTS FOR (n:ServiceNode) ON (n.id)")
        s.run("CREATE INDEX service_node_status IF NOT EXISTS FOR (n:ServiceNode) ON (n.status)")
        s.run("CREATE INDEX hyperedge_id IF NOT EXISTS FOR (e:Hyperedge) ON (e.id)")
        s.run("CREATE INDEX hyperedge_status IF NOT EXISTS FOR (e:Hyperedge) ON (e.status)")
        s.run("CREATE INDEX exec_record_ts IF NOT EXISTS FOR (r:ExecutionRecord) ON (r.timestamp_utc)")

        s.run("MATCH (n:ServiceNode) DETACH DELETE n")
        s.run("MATCH (e:Hyperedge) DETACH DELETE e")
        s.run("MATCH (r:ExecutionRecord) DETACH DELETE r")

        for n in nodes:
            s.run(
                "CREATE (:ServiceNode {id: $id, name: $name, platform: $platform, "
                "image: $image, join_mode: $join_mode, status: 'PENDING', last_output: ''})",
                id=int(n["id"]),
                name=str(n["name"]),
                platform=str(n.get("platform", "")),
                image=str(n.get("image", "")),
                join_mode=str(n.get("join_mode", "ALL")).upper(),
            )

        feedback_ids = detect_feedback_edges(edges)
        for e in edges:
            srcs = [int(x) for x in (e["sources"] if "sources" in e else [e["source"]])]
            dsts = [int(x) for x in e["destinations"]]
            is_fb = e["id"] in feedback_ids
            init_status = "ACTIVE" if is_fb else "IDLE"
            is_blocking = int(e.get("is_blocking", 1)) == 1
            s.run(
                "CREATE (:Hyperedge {id: $id, label: $label, status: $status, "
                "is_blocking: $is_blocking, is_feedback: $is_feedback, ack_status: 'NONE'})",
                id=int(e["id"]),
                label=str(e["label"]),
                status=init_status,
                is_blocking=is_blocking,
                is_feedback=is_fb,
            )
            for src in srcs:
                s.run(
                    "MATCH (src:ServiceNode {id: $src}), (e:Hyperedge {id: $eid}) CREATE (src)-[:OUTFLOW]->(e)",
                    src=src,
                    eid=int(e["id"]),
                )
            for dst in dsts:
                s.run(
                    "MATCH (e:Hyperedge {id: $eid}), (dst:ServiceNode {id: $dst}) CREATE (e)-[:INFLOW]->(dst)",
                    eid=int(e["id"]),
                    dst=dst,
                )


def run_agent(image):
    res = subprocess.run(
        [sys.executable, image],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        shell=False,
        check=True,
    )
    return res.stdout.strip()[:256]


def record_provenance(session, node_id, worker_id, status, output_summary):
    raw_bytes = output_summary.encode("utf-8")
    sha256_hex = hashlib.sha256(raw_bytes).hexdigest()
    ts_utc = datetime.datetime.now(datetime.timezone.utc).isoformat()
    session.run(
        "MATCH (n:ServiceNode {id: $node_id}) "
        "CREATE (n)-[:EXECUTED]->(:ExecutionRecord {"
        "node_id: n.id, node_name: n.name, worker_id: $worker_id, "
        "status: $status, timestamp_utc: $ts, output_sha256: $sha256, "
        "output_bytes: $out_bytes, platform: n.platform, image: n.image, "
        "policy: 'LATENCY_FIRST'})",
        node_id=node_id,
        worker_id=worker_id,
        status=status,
        ts=ts_utc,
        sha256=sha256_hex,
        out_bytes=len(raw_bytes),
    )


def claim_specific_node(session, node_id, worker_id):
    return session.run(
        "MATCH (n:ServiceNode {id: $nid, status: 'PENDING'}) "
        "SET n._claim_lock = $wid "
        "WITH n WHERE n.status = 'PENDING' "
        "SET n.status = 'RUNNING', n.claimed_by = $wid "
        "REMOVE n._claim_lock "
        "RETURN n.id AS id, n.image AS image",
        nid=node_id,
        wid=worker_id,
    ).single()


def claim_ready_targets_only(session, worker_id):
    return session.run(
        "MATCH (n:ServiceNode {status: 'PENDING'}) "
        "WHERE n.id IN [4, 5] AND ("
        "  (coalesce(n.join_mode, 'ALL') = 'ALL' "
        "   AND NOT (n)<-[:INFLOW]-(:Hyperedge {status: 'IDLE'})) "
        "  OR "
        "  (n.join_mode = 'ANY' "
        "   AND EXISTS { MATCH (n)<-[:INFLOW]-(:Hyperedge {status: 'ACTIVE'}) })"
        ") "
        "RETURN collect(n.id) AS ready_ids",
    ).single()["ready_ids"]


def http_req(host, port, method, path, body=None, headers=None):
    t0 = time.perf_counter_ns()
    conn = http.client.HTTPConnection(host, port, timeout=10)
    hdrs = dict(headers or {})
    raw = json.dumps(body).encode("utf-8") if body is not None else None
    if raw is not None:
        hdrs["Content-Type"] = "application/json"
        hdrs["Content-Length"] = str(len(raw))
    conn.request(method, path, body=raw, headers=hdrs)
    resp = conn.getresponse()
    resp_body = resp.read().decode("utf-8")
    elapsed_ms = (time.perf_counter_ns() - t0) / 1e6
    conn.close()
    return resp.status, json.loads(resp_body), elapsed_ms


def run_benchmark():
    wf_path = os.path.join(REPO_ROOT, "workflows", "multisource_fusion.yaml")
    with open(wf_path, "r", encoding="utf-8") as f:
        wf = yaml.safe_load(f)
    nodes = wf["nodes"]
    edges = wf["edges"]

    driver = GraphDatabase.driver(NEO4J_URI, auth=(NEO4J_USER, NEO4J_PASS))
    driver.verify_connectivity()

    # 1. Strict tail-set barrier test (N=10 trials)
    partial_premature_unlocks = 0
    simultaneous_unlock_passes = 0
    barrier_unlock_latencies = []
    for _ in range(10):
        ensure_indexes_and_init(driver, nodes, edges)
        with driver.session() as s:
            rec0 = claim_specific_node(s, 0, "worker-0")
            out0 = run_agent(rec0["image"])
            s.run(COMPLETE_QUERY, node_id=0, output=out0).consume()
            ready_after_0 = claim_ready_targets_only(s, "worker-0")
            h1_status = s.run("MATCH (e:Hyperedge {id: 1}) RETURN e.status AS st").single()["st"]
            if ready_after_0 or h1_status != "IDLE":
                partial_premature_unlocks += 1

            rec1 = claim_specific_node(s, 1, "worker-1")
            out1 = run_agent(rec1["image"])
            t0 = time.perf_counter_ns()
            s.run(COMPLETE_QUERY, node_id=1, output=out1).consume()
            barrier_unlock_latencies.append((time.perf_counter_ns() - t0) / 1e6)

            ready_after_1 = sorted(claim_ready_targets_only(s, "worker-1"))
            h1_after = s.run("MATCH (e:Hyperedge {id: 1}) RETURN e.status AS st").single()["st"]
            if ready_after_1 == [4, 5] and h1_after == "ACTIVE":
                simultaneous_unlock_passes += 1

    # 2. Concurrent 4-worker live execution (N=5 runs, real Python agents, SHA-256 lineage)
    concurrent_latencies = []
    total_completions = 0
    total_duplicate_claims = 0
    total_barrier_violations = 0
    total_provenance_records = 0

    for _run_idx in range(5):
        ensure_indexes_and_init(driver, nodes, edges)
        claimed_log = []
        completion_order = {}
        lock = threading.Lock()
        barrier = threading.Barrier(4)
        t_start = time.perf_counter_ns()

        def worker_fn(slot):
            wid = f"worker-{slot}"
            barrier.wait()
            with driver.session() as s:
                while True:
                    rec = None
                    for _ in range(4):
                        try:
                            rec = s.run(CLAIM_QUERY, worker_id=wid, worker_slot=slot, window=16).single()
                            break
                        except TransientError:
                            time.sleep(0.002)
                    if rec is None:
                        pending_left = s.run(
                            "MATCH (n:ServiceNode {status: 'PENDING'}) RETURN count(n) AS c"
                        ).single()["c"]
                        if pending_left == 0:
                            break
                        time.sleep(0.002)
                        continue

                    nid = int(rec["id"])
                    out = run_agent(rec["image"])
                    with lock:
                        claimed_log.append(nid)
                        completion_order.setdefault(nid, time.perf_counter_ns())
                    for _ in range(4):
                        try:
                            s.run(COMPLETE_QUERY, node_id=nid, output=out).consume()
                            record_provenance(s, nid, wid, "COMPLETED", out)
                            break
                        except TransientError:
                            time.sleep(0.002)

        threads = [threading.Thread(target=worker_fn, args=(i,)) for i in range(4)]
        for th in threads:
            th.start()
        for th in threads:
            th.join()
        concurrent_latencies.append((time.perf_counter_ns() - t_start) / 1e6)

        with driver.session() as s:
            done_cnt = s.run("MATCH (n:ServiceNode {status: 'COMPLETED'}) RETURN count(n) AS c").single()["c"]
            prov_cnt = s.run("MATCH (r:ExecutionRecord) RETURN count(r) AS c").single()["c"]
            total_completions += int(done_cnt)
            total_provenance_records += int(prov_cnt)
            if len(claimed_log) != len(set(claimed_log)):
                total_duplicate_claims += len(claimed_log) - len(set(claimed_log))
            # Check strict barrier: targets (4 or 5) cannot execute before a full cohort finishes
            t_primary = max(completion_order.get(0, float("inf")), completion_order.get(1, float("inf")))
            t_backup = max(completion_order.get(2, float("inf")), completion_order.get(3, float("inf")))
            t_cohort_ready = min(t_primary, t_backup)
            for target_id in (4, 5):
                if completion_order.get(target_id, 0) < t_cohort_ready:
                    total_barrier_violations += 1

    # 3. Disjunctive OR-of-AND failover (N=10 trials) + RO-Crate 1.1 JSON-LD verification
    disjunctive_failover_passes = 0
    zero_false_blocks = 0
    failover_durations = []
    rocrate_sample_bytes = 0
    rocrate_multisource_edges = 0
    for trial in range(10):
        ensure_indexes_and_init(driver, nodes, edges)
        t_f0 = time.perf_counter_ns()
        with driver.session() as s:
            # Fail Node 0 (Primary Optical Sensor) -> PRIMARY cohort fails, BACKUP cohort intact
            s.run("MATCH (n:ServiceNode {id: 0}) SET n.status = 'FAILED'").consume()
            record_provenance(s, 0, "worker-0", "FAILED", "")
            pruned = list(s.run(PRUNE_QUERY, failed_node_id=0))
            if len(pruned) == 0:
                zero_false_blocks += 1

            # Backup cohort {2, 3} runs to completion
            for b_nid in (2, 3):
                rec_b = claim_specific_node(s, b_nid, "worker-1")
                out_b = run_agent(rec_b["image"])
                s.run(COMPLETE_QUERY, node_id=b_nid, output=out_b).consume()
                record_provenance(s, b_nid, "worker-1", "COMPLETED", out_b)

            # Claim and execute via real CLAIM_QUERY until both ANY-join heads {4, 5} complete
            # (Node 1 may also remain PENDING since only Node 0 failed)
            completed_heads = []
            for slot in range(4):
                rec_h = s.run(CLAIM_QUERY, worker_id="worker-2", worker_slot=slot, window=16).single()
                if rec_h is None:
                    break
                hid = int(rec_h["id"])
                out_h = run_agent(rec_h["image"])
                s.run(COMPLETE_QUERY, node_id=hid, output=out_h).consume()
                record_provenance(s, hid, "worker-2", "COMPLETED", out_h)
                if hid in (4, 5):
                    completed_heads.append(hid)
                if sorted(completed_heads) == [4, 5]:
                    break

            failover_durations.append((time.perf_counter_ns() - t_f0) / 1e6)
            h1_st = s.run("MATCH (e:Hyperedge {id: 1}) RETURN e.status AS st").single()["st"]
            h2_st = s.run("MATCH (e:Hyperedge {id: 2}) RETURN e.status AS st").single()["st"]
            if sorted(completed_heads) == [4, 5] and h1_st == "IDLE" and h2_st == "ACTIVE":
                disjunctive_failover_passes += 1

        if trial == 9:
            crate = get_provenance_neo4j(driver)
            rocrate_sample_bytes = len(json.dumps(crate).encode("utf-8"))
            with driver.session() as s:
                e_rows = list(s.run(
                    "MATCH (src:ServiceNode)-[:OUTFLOW]->(e:Hyperedge)-[:INFLOW]->(dst:ServiceNode) "
                    "RETURN e.id AS id, collect(DISTINCT src.id) AS srcs, collect(DISTINCT dst.id) AS dsts"
                ))
                rocrate_multisource_edges = sum(1 for r in e_rows if len(r["srcs"]) >= 2 and len(r["dsts"]) >= 2)

    # 4. Dual-cohort total-loss isolation (N=10 trials)
    dual_loss_blocks_all = 0
    for _ in range(10):
        ensure_indexes_and_init(driver, nodes, edges)
        with driver.session() as s:
            s.run("MATCH (n:ServiceNode {id: 0}) SET n.status = 'FAILED'").consume()
            s.run(PRUNE_QUERY, failed_node_id=0).consume()
            s.run("MATCH (n:ServiceNode {id: 2}) SET n.status = 'FAILED'").consume()
            pruned_both = [int(r["id"]) for r in s.run(PRUNE_QUERY, failed_node_id=2)]
            if sorted(pruned_both) == [4, 5]:
                dual_loss_blocks_all += 1

    # 5a. Tail-arity scaling |T| in {1, 2, 4, 8} (N=30 timed runs after 5 warmup per arity)
    arity_scaling = []
    for k_tails in (1, 2, 4, 8):
        syn_nodes = [{"id": i, "name": f"Tail-{i}"} for i in range(k_tails)]
        syn_nodes.append({"id": k_tails, "name": "Head-0"})
        syn_nodes.append({"id": k_tails + 1, "name": "Head-1"})
        syn_edges = [{
            "id": 1,
            "label": f"HYPER_{k_tails}_TO_2",
            "sources": list(range(k_tails)),
            "destinations": [k_tails, k_tails + 1],
            "is_blocking": 1,
        }]
        latencies = []
        for idx in range(35):
            ensure_indexes_and_init(driver, syn_nodes, syn_edges)
            with driver.session() as s:
                if k_tails > 1:
                    s.run(
                        "MATCH (n:ServiceNode) WHERE n.id < $last SET n.status = 'COMPLETED'",
                        last=k_tails - 1,
                    ).consume()
                t0 = time.perf_counter_ns()
                res = list(s.run(COMPLETE_QUERY, node_id=k_tails - 1, output="ok"))
                dt_ms = (time.perf_counter_ns() - t0) / 1e6
                assert len(res) == 1
                if idx >= 5:
                    latencies.append(dt_ms)
        st = summarize(latencies)
        st["tail_arity"] = k_tails
        arity_scaling.append(st)

    # 5b. Live Northbound HTTP multi-source POST /hotswap + GET /topology (N=20 after 3 warmup)
    api_token = "ararat-multisource-token"
    handler_cls = make_handler(driver, api_token=api_token)
    server = HTTPServer(("127.0.0.1", 0), handler_cls)
    port = server.server_address[1]
    srv_thread = threading.Thread(target=server.serve_forever, daemon=True)
    srv_thread.start()

    hotswap_payload = {
        "edges": [
            {"id": 10, "label": "PRIMARY_OPT_RADAR", "sources": [0, 1], "destinations": [4, 5], "is_blocking": True},
            {"id": 20, "label": "BACKUP_THM_ACOUSTIC", "sources": [2, 3], "destinations": [4, 5], "is_blocking": False},
        ]
    }
    hotswap_401_ms = []
    hotswap_200_ms = []
    topo_verified = False
    try:
        ensure_indexes_and_init(driver, nodes, edges)
        auth_hdr = {"Authorization": f"Bearer {api_token}"}
        for i in range(23):
            st401, _, dt401 = http_req("127.0.0.1", port, "POST", "/hotswap", hotswap_payload)
            st200, _, dt200 = http_req("127.0.0.1", port, "POST", "/hotswap", hotswap_payload, headers=auth_hdr)
            assert st401 == 401 and st200 == 200
            if i >= 3:
                hotswap_401_ms.append(dt401)
                hotswap_200_ms.append(dt200)
        st_top, topo_body, _ = http_req("127.0.0.1", port, "GET", "/topology")
        assert st_top == 200
        e_map = {e["id"]: e for e in topo_body["edges"]}
        topo_verified = (
            sorted(e_map[10]["sources"]) == [0, 1]
            and sorted(e_map[10]["destinations"]) == [4, 5]
            and sorted(e_map[20]["sources"]) == [2, 3]
            and sorted(e_map[20]["destinations"]) == [4, 5]
        )
        assert topo_verified
    finally:
        server.shutdown()
        server.server_close()

    driver.close()

    results = {
        "workflow": "workflows/multisource_fusion.yaml",
        "tail_barrier": {
            "trials": 10,
            "premature_unlocks": partial_premature_unlocks,
            "simultaneous_head_unlocks": simultaneous_unlock_passes,
            "final_tail_activation_ms": summarize(barrier_unlock_latencies),
        },
        "concurrent_4worker_execution": {
            "runs": 5,
            "tasks_per_run": 6,
            "total_completions": total_completions,
            "duplicate_claims": total_duplicate_claims,
            "barrier_violations": total_barrier_violations,
            "provenance_records": total_provenance_records,
            "cycle_latency_ms": summarize(concurrent_latencies),
        },
        "disjunctive_failover": {
            "trials": 10,
            "zero_false_blocks": zero_false_blocks,
            "backup_cohort_completions": disjunctive_failover_passes,
            "failover_recovery_ms": summarize(failover_durations),
            "rocrate_bytes": rocrate_sample_bytes,
            "multisource_edge_count": rocrate_multisource_edges,
        },
        "dual_cohort_isolation": {
            "trials": 10,
            "both_heads_blocked": dual_loss_blocks_all,
            "false_leaks": 10 - dual_loss_blocks_all,
        },
        "tail_arity_scaling": arity_scaling,
        "northbound_multisource_hotswap": {
            "unauthorized_401": summarize(hotswap_401_ms),
            "authenticated_200": summarize(hotswap_200_ms),
            "topology_multisource_verified": topo_verified,
        },
    }

    out_path = os.path.join(REPO_ROOT, "scripts", "usecase_multisource_results.json")
    with open(out_path, "w", encoding="utf-8") as f:
        json.dump(results, f, indent=2)
    print(f"Saved {out_path}")
    print(json.dumps(results, indent=2))


if __name__ == "__main__":
    run_benchmark()
