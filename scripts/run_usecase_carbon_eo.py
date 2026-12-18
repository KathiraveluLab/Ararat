#!/usr/bin/env python3
"""
End-to-End Federated Carbon-Aware & FAIR Earth-Observation (EO) Use Case Runner.
Validates:
  1. Compiled Mojo multi-policy placement (LATENCY_FIRST, ENERGY_AWARE, CARBON_AWARE,
     COST_AWARE, BALANCED_GREEN) across the 6 EO services on the 12-city European backbone.
  2. Live Neo4j 5.26 Fork-Join + Async Thin Edge + Cyclic Feedback orchestration across
     4 stateless Contention-Spread workers invoking real EO Python data-plane agents.
  3. Constant-time Bearer-token protection (HTTP 401 -> HTTP 200) and mid-run POST /policy
     transition (LATENCY_FIRST -> CARBON_AWARE) via Northbound HTTP API with atomic :MAPPED_TO rebind.
  4. Workflow Run RO-Crate 1.1 JSON-LD export (GET /provenance) preserving 36 SHA-256 lineage
     activities cleanly tagged across both policies.
Exports scripts/usecase_eo_results.json.
"""

import datetime
import hashlib
import http.client
import json
import os
import statistics
import subprocess
import sys
import threading
import time

import yaml
from neo4j import GraphDatabase
from neo4j.exceptions import TransientError

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))
from scripts.northbound_api import detect_feedback_edges, make_handler  # noqa: E402
from http.server import HTTPServer  # noqa: E402

NEO4J_URI = os.getenv("NEO4J_URI", "bolt://localhost:7697")
NEO4J_USER = os.getenv("NEO4J_USER", "neo4j")
NEO4J_PASS = os.getenv("NEO4J_PASSWORD", "araratbench")
REPO_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))


def run_mojo_eo_placement():
    cmd = ["mojo", "-I", ".", "scripts/bench_eo_placement.mojo"]
    if os.path.exists(os.path.expanduser("~/.pixi/bin/pixi")):
        cmd = [os.path.expanduser("~/.pixi/bin/pixi"), "run", "mojo", "-I", ".", "scripts/bench_eo_placement.mojo"]
    res = subprocess.run(cmd, cwd=REPO_ROOT, capture_output=True, text=True, check=True)
    # Grab last JSON line from stdout
    for line in reversed(res.stdout.strip().splitlines()):
        line = line.strip()
        if line.startswith("{"):
            return json.loads(line)
    raise RuntimeError(f"Could not parse Mojo placement JSON from:\n{res.stdout}")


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
    elapsed_ms = round((time.perf_counter_ns() - t0) / 1e6, 3)
    conn.close()
    return resp.status, json.loads(resp_body), len(resp_body.encode("utf-8")), elapsed_ms


def init_eo_neo4j(driver, wf_data, initial_policy, placement_map):
    with driver.session() as s:
        s.run("CREATE INDEX service_node_id IF NOT EXISTS FOR (n:ServiceNode) ON (n.id)")
        s.run("CREATE INDEX service_node_status IF NOT EXISTS FOR (n:ServiceNode) ON (n.status)")
        s.run("CREATE INDEX hyperedge_id IF NOT EXISTS FOR (e:Hyperedge) ON (e.id)")
        s.run("CREATE INDEX hyperedge_status IF NOT EXISTS FOR (e:Hyperedge) ON (e.status)")
        s.run("CREATE INDEX network_node_id IF NOT EXISTS FOR (n:NetworkNode) ON (n.id)")
        s.run("CREATE INDEX exec_record_ts IF NOT EXISTS FOR (r:ExecutionRecord) ON (r.timestamp_utc)")

        s.run("MATCH (n:ServiceNode) DETACH DELETE n")
        s.run("MATCH (e:Hyperedge) DETACH DELETE e")
        s.run("MATCH (r:ExecutionRecord) DETACH DELETE r")
        s.run("MATCH (n:NetworkNode) DETACH DELETE n")
        s.run("MATCH (p:ControlPolicy) DETACH DELETE p")

        # Materialize the 12 European optical backbone PoPs
        cities = [
            "London", "Paris", "Amsterdam", "Berlin", "Vienna", "Warsaw",
            "Prague", "Zurich", "Milan", "Madrid", "Rome", "Frankfurt"
        ]
        for nid, cname in enumerate(cities):
            s.run(
                "CREATE (:NetworkNode {id: $id, name: $name, status: 'ONLINE', node_type: 'EDGE'})",
                id=nid, name=cname,
            )

        for n in wf_data["nodes"]:
            s.run(
                "CREATE (:ServiceNode {id: $id, name: $name, platform: $platform, image: $image, "
                "status: 'PENDING', last_output: ''})",
                id=int(n["id"]), name=str(n["name"]),
                platform=str(n["platform"]), image=str(n["image"]),
            )

        feedback_ids = detect_feedback_edges(wf_data["edges"])
        for e in wf_data["edges"]:
            src = int(e["source"])
            dests = [int(d) for d in e["destinations"]]
            is_fb = e["id"] in feedback_ids
            init_st = "ACTIVE" if is_fb else "IDLE"
            is_blocking = bool(int(e.get("is_blocking", 1)) == 1)
            eid = int(e["id"])
            s.run(
                "CREATE (:Hyperedge {id: $id, label: $label, status: $status, "
                "is_blocking: $is_blocking, is_feedback: $is_feedback, ack_status: 'NONE'})",
                id=eid, label=str(e["label"]), status=init_st,
                is_blocking=is_blocking, is_feedback=is_fb,
            )
            s.run(
                "MATCH (src:ServiceNode {id: $src}), (e:Hyperedge {id: $eid}) CREATE (src)-[:OUTFLOW]->(e)",
                src=src, eid=eid,
            )
            for d in dests:
                s.run(
                    "MATCH (e:Hyperedge {id: $eid}), (dst:ServiceNode {id: $dst}) CREATE (e)-[:INFLOW]->(dst)",
                    eid=eid, dst=d,
                )

        s.run(
            "MERGE (p:ControlPolicy {id: 'active'}) "
            "SET p.policy = $pol, p.lambda_w = 0.5, p.mu_w = 0.01, "
            "p.eta_w = 0.0, p.carbon_w = 0.0, p.kappa_w = 0.0",
            pol=initial_policy,
        )
        rebind_mapped_to(s, placement_map)


def rebind_mapped_to(session, placements):
    t0 = time.perf_counter_ns()
    session.run("MATCH (:ServiceNode)-[r:MAPPED_TO]->(:NetworkNode) DELETE r")
    for p in placements:
        session.run(
            "MATCH (s:ServiceNode {id: $sid}), (n:NetworkNode {id: $nid}) "
            "CREATE (s)-[:MAPPED_TO]->(n)",
            sid=int(p["service_id"]), nid=int(p["node_id"]),
        )
    return round((time.perf_counter_ns() - t0) / 1e6, 3)


def main():
    yaml_path = os.path.join(REPO_ROOT, "workflows", "carbon_aware_eo.yaml")
    with open(yaml_path, "r", encoding="utf-8") as f:
        wf_data = yaml.safe_load(f)

    # 1. Compiled Mojo placement across all 5 policies
    mojo_policies = run_mojo_eo_placement()
    lat_pl = mojo_policies["LATENCY_FIRST"]
    en_pl = mojo_policies["ENERGY_AWARE"]
    carb_pl = mojo_policies["CARBON_AWARE"]
    cost_pl = mojo_policies["COST_AWARE"]
    bal_pl = mojo_policies["BALANCED_GREEN"]

    driver = GraphDatabase.driver(NEO4J_URI, auth=(NEO4J_USER, NEO4J_PASS))
    init_eo_neo4j(driver, wf_data, "LATENCY_FIRST", lat_pl["placements"])

    # 2. Start live Bearer-protected Northbound HTTP Server
    api_token = "ararat-eo-secret"
    port = 18089
    server = HTTPServer(("127.0.0.1", port), make_handler(driver, api_token=api_token))
    srv_thread = threading.Thread(target=server.serve_forever, daemon=True)
    srv_thread.start()

    claim_q = (
        "MATCH (n:ServiceNode {status: 'PENDING'}) "
        "WHERE NOT (n)<-[:INFLOW]-(:Hyperedge {status: 'IDLE'}) "
        "WITH collect(n)[0..$window] AS cands "
        "WITH cands, size(cands) AS sz WHERE sz > 0 "
        "WITH cands[$slot % sz] AS n "
        "SET n._claim_lock = $wid "
        "WITH n WHERE n.status = 'PENDING' "
        "SET n.status = 'RUNNING', n.claimed_by = $wid "
        "REMOVE n._claim_lock "
        "RETURN n.id AS id, n.name AS name, n.image AS image"
    )

    events = []
    ev_lock = threading.Lock()
    cycle_latencies_ms = []
    ingest_bytes = 0
    fusion_bytes = 0
    tile_reduction_pct = 0.0

    def run_single_cycle(cycle_num, num_workers=4):
        stop_ev = threading.Event()
        barrier = threading.Barrier(num_workers)
        cycle_t0 = time.perf_counter_ns()
        claimed_nodes_this_cycle = set()
        dup_found = False

        def worker(slot):
            nonlocal dup_found, ingest_bytes, fusion_bytes, tile_reduction_pct
            wid = f"eo-worker-{slot}"
            barrier.wait()
            with driver.session() as s:
                while not stop_ev.is_set():
                    try:
                        rec = s.run(claim_q, wid=wid, slot=slot, window=16).single()
                    except TransientError:
                        continue
                    if rec is None:
                        rem = s.run(
                            "MATCH (n:ServiceNode) WHERE n.status IN ['PENDING', 'RUNNING'] RETURN count(n) AS c"
                        ).single()["c"]
                        if rem == 0:
                            stop_ev.set()
                            break
                        time.sleep(0.002)
                        continue

                    nid = int(rec["id"])
                    img = str(rec["image"])
                    t_start = time.perf_counter_ns()

                    with ev_lock:
                        if nid in claimed_nodes_this_cycle:
                            dup_found = True
                        claimed_nodes_this_cycle.add(nid)

                    proc = subprocess.run(
                        [sys.executable, img],
                        cwd=REPO_ROOT,
                        shell=False,
                        check=True,
                        capture_output=True,
                        text=True,
                    )
                    stdout_str = proc.stdout.strip()[:256]
                    t_end = time.perf_counter_ns()

                    parsed = json.loads(stdout_str)
                    if nid == 0:
                        ingest_bytes = int(parsed["raw_bytes"])
                    elif nid == 4:
                        fusion_bytes = int(parsed["payload_bytes"])
                        tile_reduction_pct = float(parsed["tile_reduction_pct"])

                    sha_hex = hashlib.sha256(stdout_str.encode("utf-8")).hexdigest()
                    ts_utc = datetime.datetime.now(datetime.timezone.utc).isoformat()

                    s.run(
                        "MATCH (n:ServiceNode {id: $nid}) "
                        "OPTIONAL MATCH (p:ControlPolicy {id: 'active'}) "
                        "SET n.status = 'COMPLETED', n.last_output = $out "
                        "CREATE (n)-[:EXECUTED]->(:ExecutionRecord {"
                        "node_id: n.id, node_name: n.name, worker_id: $wid, "
                        "status: 'COMPLETED', timestamp_utc: $ts, output_sha256: $sha, "
                        "output_bytes: $blen, platform: n.platform, image: n.image, "
                        "policy: coalesce(p.policy, 'LATENCY_FIRST')})",
                        nid=nid, out=stdout_str, wid=wid, ts=ts_utc,
                        sha=sha_hex, blen=len(stdout_str.encode("utf-8")),
                    )
                    edges = list(
                        s.run(
                            "MATCH (n:ServiceNode {id: $nid})-[:OUTFLOW]->(e:Hyperedge) "
                            "SET e.status = 'ACTIVE', "
                            "e.ack_status = CASE WHEN e.is_blocking THEN 'CONFIRMED' ELSE 'ASYNC_EMITTED' END "
                            "RETURN e.is_feedback AS is_fb",
                            nid=nid,
                        )
                    )
                    with ev_lock:
                        events.append((cycle_num, nid, wid, t_start, t_end))

                    if any(bool(e["is_fb"]) for e in edges):
                        # Wait briefly for async Node 3 so all 6 nodes finish this cycle cleanly
                        for _ in range(250):
                            comp = s.run(
                                "MATCH (n:ServiceNode {status: 'COMPLETED'}) RETURN count(n) AS c"
                            ).single()["c"]
                            if comp == 6:
                                break
                            time.sleep(0.002)
                        stop_ev.set()
                        break

        threads = [threading.Thread(target=worker, args=(i,)) for i in range(num_workers)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

        elapsed_ms = round((time.perf_counter_ns() - cycle_t0) / 1e6, 3)
        cycle_latencies_ms.append({"cycle": cycle_num, "elapsed_ms": elapsed_ms, "nodes": len(claimed_nodes_this_cycle)})
        return len(claimed_nodes_this_cycle), dup_found

    def reset_for_next_cycle():
        with driver.session() as s:
            s.run("MATCH (n:ServiceNode) SET n.status = 'PENDING', n.claimed_by = null")
            s.run("MATCH (e:Hyperedge) WHERE coalesce(e.is_feedback, false) = false SET e.status = 'IDLE', e.ack_status = 'NONE'")

    # Cycles 1-3 under LATENCY_FIRST
    total_dup = 0
    for cyc in range(1, 4):
        cnt, dup = run_single_cycle(cyc)
        if dup:
            total_dup += 1
        reset_for_next_cycle()

    # Mid-run Northbound security & policy hot-switch check between Cycle 3 and Cycle 4
    unauth_status, _, _, unauth_ms = http_req(
        "127.0.0.1", port, "POST", "/policy", body={"policy": "CARBON_AWARE"}
    )
    auth_status, auth_body, _, auth_ms = http_req(
        "127.0.0.1", port, "POST", "/policy",
        body={"policy": "CARBON_AWARE"},
        headers={"Authorization": f"Bearer {api_token}"},
    )
    with driver.session() as s:
        rebind_ms = rebind_mapped_to(s, carb_pl["placements"])

    # Cycles 4-6 under CARBON_AWARE
    for cyc in range(4, 7):
        cnt, dup = run_single_cycle(cyc)
        if dup:
            total_dup += 1
        if cyc < 6:
            reset_for_next_cycle()

    # 3. Export Workflow Run RO-Crate 1.1 JSON-LD bundle via GET /provenance
    prov_status, rocrate, rocrate_bytes, prov_ms = http_req("127.0.0.1", port, "GET", "/provenance")
    entities = {g["@id"]: g for g in rocrate.get("@graph", [])}
    actions = [g for g in entities.values() if "prov:Activity" in g.get("@type", [])]  # node executions
    lat_acts = [a for a in actions if a.get("prov:used", {}).get("policy") == "LATENCY_FIRST"]
    carb_acts = [a for a in actions if a.get("prov:used", {}).get("policy") == "CARBON_AWARE"]
    all_sha_valid = all(len(entities[a["result"]["@id"]].get("sha256", "")) == 64 for a in actions)

    # Verify Fork-Join ordering (Node 4 starts only after BOTH Node 1 and Node 2 finish)
    fanin_ok = 0
    for cyc in range(1, 7):
        cyc_evs = {nid: (t0, t1) for c, nid, _w, t0, t1 in events if c == cyc}
        if len(cyc_evs) == 6 and cyc_evs[4][0] >= max(cyc_evs[1][1], cyc_evs[2][1]):
            fanin_ok += 1

    server.shutdown()
    server.server_close()
    driver.close()

    cyc_vals = [c["elapsed_ms"] for c in cycle_latencies_ms]
    carbon_reduction_pct = round(
        ((lat_pl["total_carbon_g_hr"] - carb_pl["total_carbon_g_hr"]) / lat_pl["total_carbon_g_hr"]) * 100.0,
        2,
    )
    power_reduction_pct = round(
        ((lat_pl["total_power_w"] - en_pl["total_power_w"]) / lat_pl["total_power_w"]) * 100.0,
        2,
    )

    output = {
        "workflow": wf_data["workflow_name"],
        "yaml_default_policy": wf_data["placement_policy"],
        "mojo_policy_placement": mojo_policies,
        "carbon_reduction_pct_vs_latency": carbon_reduction_pct,
        "power_reduction_pct_vs_latency": power_reduction_pct,
        "live_execution": {
            "cycles": 6,
            "workers": 4,
            "total_completions": len(events),
            "duplicate_claims": total_dup,
            "fanin_ordering_verified": fanin_ok,
            "cycle_latencies_ms": cycle_latencies_ms,
            "cycle_mean_ms": round(statistics.mean(cyc_vals), 3),
            "cycle_std_ms": round(statistics.stdev(cyc_vals), 3),
            "cycle_median_ms": round(statistics.median(cyc_vals), 3),
            "raw_tile_bytes": ingest_bytes,
            "fused_payload_bytes": fusion_bytes,
            "tile_reduction_pct": tile_reduction_pct,
        },
        "mid_run_policy_switch": {
            "unauthenticated_status": unauth_status,
            "unauthenticated_ms": unauth_ms,
            "authenticated_status": auth_status,
            "authenticated_ms": auth_ms,
            "active_policy_after": auth_body.get("policy"),
            "mapped_to_rebind_ms": rebind_ms,
        },
        "fair_rocrate_export": {
            "http_status": prov_status,
            "export_ms": prov_ms,
            "payload_bytes": rocrate_bytes,
            "graph_entity_count": len(rocrate.get("@graph", [])),
            "activity_count": len(actions),
            "latency_first_activities": len(lat_acts),
            "carbon_aware_activities": len(carb_acts),
            "all_sha256_valid": all_sha_valid,
        },
    }

    out_path = os.path.join(REPO_ROOT, "scripts", "usecase_eo_results.json")
    with open(out_path, "w", encoding="utf-8") as f:
        json.dump(output, f, indent=2)
    print(json.dumps(output, indent=2))


if __name__ == "__main__":
    main()
