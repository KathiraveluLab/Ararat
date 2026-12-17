#!/usr/bin/env python3
"""
Live FAIR Provenance & Northbound Security Benchmark Suite for Ararat.
Measures against live Neo4j 5.26:
  1. Immutable :ExecutionRecord provenance append latency (N=50)
  2. Live GET /provenance RO-Crate 1.1 JSON-LD export latency & size (16 lineage records, N=50)
  3. Unauthenticated (401 Unauthorized) vs Bearer-authenticated (200 OK) Northbound
     POST /policy and POST /hotswap latencies (N=50)
Exports scripts/fair_results.json.
"""

import datetime
import hashlib
import json
import math
import os
import statistics
import sys
import threading
import time
import urllib.error
import urllib.request
from http.server import HTTPServer

from neo4j import GraphDatabase

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))
from scripts.northbound_api import make_handler  # noqa: E402

NEO4J_URI = os.getenv("NEO4J_URI", "bolt://localhost:7687")
NEO4J_USER = os.getenv("NEO4J_USER", "neo4j")
NEO4J_PASS = os.getenv("NEO4J_PASSWORD", "araratbench")
BENCH_TOKEN = "ararat-fair-bench-token"


def summarize(samples_ms):
    arr = sorted(samples_ms)
    n = len(arr)
    mean = statistics.mean(arr)
    std = statistics.stdev(arr) if n > 1 else 0.0
    p95_idx = min(n - 1, int(math.ceil(0.95 * n)) - 1)
    p99_idx = min(n - 1, int(math.ceil(0.99 * n)) - 1)
    ci95 = (1.96 * std / math.sqrt(n)) if n > 1 else 0.0
    return {
        "n": n,
        "mean_ms": round(mean, 4),
        "std_ms": round(std, 4),
        "ci95_ms": round(ci95, 4),
        "median_ms": round(statistics.median(arr), 4),
        "p95_ms": round(arr[p95_idx], 4),
        "p99_ms": round(arr[p99_idx], 4),
    }


def setup_workflow_and_provenance(driver):
    with driver.session() as s:
        s.run("CREATE INDEX exec_record_ts IF NOT EXISTS FOR (r:ExecutionRecord) ON (r.timestamp_utc)")
        s.run("MATCH (n) DETACH DELETE n")
        nodes = [
            (0, "Sensing Agent", "docker", "neuromod-pm"),
            (1, "Feature Extractor", "local", "scripts/feature_extractor.py"),
            (2, "Controller (CTL)", "local", "scripts/bayesian_optimizer.py"),
            (3, "Stimulator Agent", "local", "scripts/stimulator.py"),
        ]
        for nid, name, plat, img in nodes:
            s.run(
                "CREATE (:ServiceNode {id: $id, name: $name, platform: $plat, image: $img, status: 'PENDING', last_output: ''})",
                id=nid, name=name, plat=plat, img=img,
            )
        edges = [
            (1, "NEURAL_RECORDING", 0, 1, True),
            (2, "BIOMARKERS", 1, 2, True),
            (3, "STIMULATION_COMMAND", 2, 3, True),
            (4, "FEEDBACK_LOOP", 3, 0, True),
        ]
        for eid, lbl, src, dst, blk in edges:
            s.run(
                "MATCH (a:ServiceNode {id: $src}), (b:ServiceNode {id: $dst}) "
                "CREATE (a)-[:OUTFLOW]->(:Hyperedge {id: $eid, label: $lbl, status: 'ACTIVE', is_blocking: $blk})-[:INFLOW]->(b)",
                src=src, dst=dst, eid=eid, lbl=lbl, blk=blk,
            )

    # Measure immutable :ExecutionRecord provenance write latency (N=50 after 5 warmup),
    # then retain clean 16 execution records (4 closed-loop iterations x 4 services)
    append_times = []
    prov_q = (
        "MATCH (n:ServiceNode {id: $nid}) "
        "OPTIONAL MATCH (p:ControlPolicy {id: 'active'}) "
        "CREATE (n)-[:EXECUTED]->(:ExecutionRecord {"
        "node_id: n.id, node_name: n.name, worker_id: $wid, "
        "status: 'COMPLETED', timestamp_utc: $ts, output_sha256: $sha, "
        "output_bytes: 73, platform: n.platform, image: n.image, "
        "policy: coalesce(p.policy, 'LATENCY_FIRST')})"
    )
    with driver.session() as s:
        for i in range(55):
            sample_out = f"iter={i} gamma=0.4765".encode("utf-8")
            sha = hashlib.sha256(sample_out).hexdigest()
            ts = datetime.datetime.now(datetime.timezone.utc).isoformat()
            t0 = time.perf_counter_ns()
            s.run(prov_q, nid=i % 4, wid=f"worker-{i % 4}", ts=ts, sha=sha).consume()
            dt_ms = (time.perf_counter_ns() - t0) / 1e6
            if i >= 5:
                append_times.append(dt_ms)

        s.run("MATCH (r:ExecutionRecord) DETACH DELETE r")
        for it in range(4):
            for nid in range(4):
                sample_out = f"loop={it} node={nid}".encode("utf-8")
                sha = hashlib.sha256(sample_out).hexdigest()
                ts = datetime.datetime.now(datetime.timezone.utc).isoformat()
                s.run(prov_q, nid=nid, wid=f"worker-{nid}", ts=ts, sha=sha).consume()

    return summarize(append_times)


def bench_fair_http_and_security(driver, n=50, warmup=5):
    server = HTTPServer(("127.0.0.1", 0), make_handler(driver, api_token=BENCH_TOKEN))
    port = server.server_address[1]
    t = threading.Thread(target=server.serve_forever, daemon=True)
    t.start()
    base = f"http://127.0.0.1:{port}"

    def _req(method, path, body=None, token=None):
        data = None
        headers = {}
        if body is not None:
            data = json.dumps(body).encode("utf-8")
            headers["Content-Type"] = "application/json"
        if token is not None:
            headers["Authorization"] = f"Bearer {token}"
        req = urllib.request.Request(f"{base}{path}", data=data, headers=headers, method=method)
        t0 = time.perf_counter_ns()
        try:
            with urllib.request.urlopen(req, timeout=10) as resp:
                code = resp.status
                raw = resp.read()
        except urllib.error.HTTPError as err:
            code = err.code
            raw = err.read()
        dt_ms = (time.perf_counter_ns() - t0) / 1e6
        return code, raw, dt_ms

    hotswap_body = {
        "edges": [
            {"id": 1, "label": "THIN_EDGE_RECORDING", "source": 0, "destinations": [1], "is_blocking": False},
            {"id": 2, "label": "BIOMARKERS", "source": 1, "destinations": [2], "is_blocking": True},
            {"id": 3, "label": "STIMULATION_COMMAND", "source": 2, "destinations": [3], "is_blocking": True},
            {"id": 4, "label": "FEEDBACK_LOOP", "source": 3, "destinations": [0], "is_blocking": True},
        ]
    }
    policy_body = {"policy": "ENERGY_AWARE"}

    try:
        for _ in range(warmup):
            _req("GET", "/provenance")
            _req("POST", "/policy", policy_body, token=BENCH_TOKEN)
            _req("POST", "/hotswap", hotswap_body, token=BENCH_TOKEN)
            _req("POST", "/policy", policy_body, token=None)

        prov_times = []
        pol_401_times = []
        pol_200_times = []
        swap_401_times = []
        swap_200_times = []
        last_crate = None
        last_bytes = 0

        for _ in range(n):
            c_pr, raw_pr, dt_pr = _req("GET", "/provenance")
            assert c_pr == 200
            crate_obj = json.loads(raw_pr.decode("utf-8"))
            assert "@context" in crate_obj and "@graph" in crate_obj
            prov_times.append(dt_pr)
            last_crate = crate_obj
            last_bytes = len(raw_pr)

            c_p401, _, dt_p401 = _req("POST", "/policy", policy_body, token=None)
            assert c_p401 == 401
            pol_401_times.append(dt_p401)

            c_p200, _, dt_p200 = _req("POST", "/policy", policy_body, token=BENCH_TOKEN)
            assert c_p200 == 200
            pol_200_times.append(dt_p200)

            c_s401, _, dt_s401 = _req("POST", "/hotswap", hotswap_body, token="wrong-token")
            assert c_s401 == 401
            swap_401_times.append(dt_s401)

            c_s200, _, dt_s200 = _req("POST", "/hotswap", hotswap_body, token=BENCH_TOKEN)
            assert c_s200 == 200
            swap_200_times.append(dt_s200)

        activities = [e for e in last_crate["@graph"] if "prov:Activity" in e.get("@type", [])]
        return {
            "get_provenance_rocrate": summarize(prov_times),
            "rocrate_payload_bytes": last_bytes,
            "rocrate_entity_count": len(last_crate["@graph"]),
            "rocrate_activity_count": len(activities),
            "post_policy_401": summarize(pol_401_times),
            "post_policy_auth_200": summarize(pol_200_times),
            "post_hotswap_401": summarize(swap_401_times),
            "post_hotswap_auth_200": summarize(swap_200_times),
        }
    finally:
        server.shutdown()
        server.server_close()


def main():
    driver = GraphDatabase.driver(NEO4J_URI, auth=(NEO4J_USER, NEO4J_PASS))
    driver.verify_connectivity()
    print("[FAIR Bench] Benchmarking Neo4j 5.26 provenance lineage & RO-Crate / Bearer auth...")
    prov_append = setup_workflow_and_provenance(driver)
    http_sec = bench_fair_http_and_security(driver, n=50, warmup=5)
    driver.close()

    out = {
        "provenance_append_neo4j": prov_append,
        "http_provenance_and_auth": http_sec,
    }
    out_path = os.path.join(os.path.dirname(__file__), "fair_results.json")
    with open(out_path, "w", encoding="utf-8") as f:
        json.dump(out, f, indent=2)
    print(f"[FAIR Bench] Saved results to {out_path}")
    print(f"  ExecutionRecord append : {prov_append['mean_ms']:.2f} +/- {prov_append['ci95_ms']:.2f} ms (p95={prov_append['p95_ms']:.2f} ms)")
    pr = http_sec["get_provenance_rocrate"]
    print(f"  GET /provenance (16 acts): {pr['mean_ms']:.2f} +/- {pr['ci95_ms']:.2f} ms (p95={pr['p95_ms']:.2f} ms, {http_sec['rocrate_payload_bytes']} B, {http_sec['rocrate_entity_count']} JSON-LD nodes)")
    for k in ("post_policy_401", "post_policy_auth_200", "post_hotswap_401", "post_hotswap_auth_200"):
        v = http_sec[k]
        print(f"  {k:22s}: {v['mean_ms']:.2f} +/- {v['ci95_ms']:.2f} ms (p95={v['p95_ms']:.2f} ms)")


if __name__ == "__main__":
    main()
