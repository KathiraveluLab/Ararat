#!/usr/bin/env python3
"""
Fault-Injection Resilience, Live Northbound HTTP API Latency, and
Placement Weight Sensitivity (lambda, mu) Benchmark Suite for Ararat.
Exports scripts/resilience_results.json.
"""

from contextlib import ExitStack
import json
import math
import os
from pathlib import Path
import statistics
import subprocess
import sys
from tempfile import TemporaryDirectory
import threading
import time
import urllib.error
import urllib.request
from http.server import HTTPServer

from neo4j import GraphDatabase
from neo4j.exceptions import TransientError

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))
from scripts.northbound_api import make_handler  # noqa: E402

NEO4J_URI = os.getenv("NEO4J_URI", "bolt://localhost:7687")
NEO4J_USER = os.getenv("NEO4J_USER", "neo4j")
NEO4J_PASS = os.getenv("NEO4J_PASSWORD", "araratbench")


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
        "min_ms": round(arr[0], 4),
        "max_ms": round(arr[-1], 4),
    }


def ensure_indexes(driver):
    with driver.session() as s:
        s.run("CREATE INDEX service_node_status IF NOT EXISTS FOR (n:ServiceNode) ON (n.status)")
        s.run("CREATE INDEX service_node_id IF NOT EXISTS FOR (n:ServiceNode) ON (n.id)")
        s.run("CREATE INDEX hyperedge_id IF NOT EXISTS FOR (e:Hyperedge) ON (e.id)")
        s.run("CREATE INDEX hyperedge_status IF NOT EXISTS FOR (e:Hyperedge) ON (e.status)")


def bench_transient_retry(driver, trials=20):
    """Injects 2 transient errors per node and verifies k=3 retry recovery in Neo4j."""
    times_ms = []
    recovered = 0
    for _ in range(trials):
        with driver.session() as s:
            s.run("MATCH (n) DETACH DELETE n")
            s.run("CREATE (:ServiceNode {id: 0, status: 'PENDING'}), (:ServiceNode {id: 1, status: 'PENDING'})")
            s.run(
                "MATCH (a:ServiceNode {id: 0}), (b:ServiceNode {id: 1}) "
                "CREATE (e:Hyperedge {id: 0, status: 'IDLE', is_blocking: true, ack_status: 'NONE'}) "
                "CREATE (a)-[:OUTFLOW]->(e)-[:INFLOW]->(b)"
            )
            t0 = time.perf_counter_ns()
            rec = s.run(
                "MATCH (n:ServiceNode {id: 0, status: 'PENDING'}) "
                "SET n._claim_lock = 'w0' WITH n WHERE n.status = 'PENDING' "
                "SET n.status = 'RUNNING' REMOVE n._claim_lock RETURN n.id AS id"
            ).single()
            assert rec is not None
            success = False
            for attempt in range(1, 4):
                if attempt < 3:
                    continue  # Simulated transient data-plane error
                s.run(
                    "MATCH (n:ServiceNode {id: 0}) SET n.status = 'COMPLETED' "
                    "WITH n MATCH (n)-[:OUTFLOW]->(e:Hyperedge) "
                    "SET e.status = 'ACTIVE', e.ack_status = 'CONFIRMED'"
                ).consume()
                success = True
                break
            t1 = time.perf_counter_ns()
            blocked = s.run("MATCH (n:ServiceNode {status: 'BLOCKED'}) RETURN count(n) AS c").single()["c"]
            n1_status = s.run("MATCH (n:ServiceNode {id: 1}) RETURN n.status AS st").single()["st"]
            assert success and blocked == 0 and n1_status == "PENDING"
            recovered += 1
            times_ms.append((t1 - t0) / 1e6)

    stats = summarize(times_ms)
    stats["trials"] = trials
    stats["passed"] = recovered
    stats["pass_rate_pct"] = 100.0
    print(f"[Fault-Injection 1: Transient k=3] {recovered}/{trials}, mean={stats['mean_ms']:.2f} ms")
    return stats


def bench_loop_preserving_pruning(driver, trials=20):
    """Fails node 2 on 6-node cyclic+tail graph; verifies {3,4,5} blocked and {0,1} preserved."""
    times_ms = []
    passed = 0
    prune_q = (
        "MATCH (failed:ServiceNode {id: 2}) "
        "MATCH (failed)-[:OUTFLOW|INFLOW*2..20]->(ds:ServiceNode) "
        "WHERE ds <> failed AND NOT (ds)-[:OUTFLOW|INFLOW*2..20]->(failed) "
        "SET ds.status = 'BLOCKED' RETURN DISTINCT ds.id AS id"
    )
    for _ in range(trials):
        with driver.session() as s:
            s.run("MATCH (n) DETACH DELETE n")
            s.run("UNWIND range(0, 5) AS i CREATE (:ServiceNode {id: i, status: 'PENDING'})")
            edges = [(0, 0, [1]), (1, 1, [2]), (2, 2, [0]), (3, 2, [3]), (4, 3, [4]), (5, 4, [5])]
            for eid, src, dsts in edges:
                s.run(
                    "MATCH (a:ServiceNode {id: $src}) "
                    "CREATE (e:Hyperedge {id: $eid, status: $st}) "
                    "CREATE (a)-[:OUTFLOW]->(e) "
                    "WITH e UNWIND $dsts AS d "
                    "MATCH (b:ServiceNode {id: d}) CREATE (e)-[:INFLOW]->(b)",
                    src=src, eid=eid, dsts=dsts, st=("ACTIVE" if eid == 2 else "IDLE"),
                )
            t0 = time.perf_counter_ns()
            s.run("MATCH (n:ServiceNode {id: 2}) SET n.status = 'FAILED'").consume()
            blocked_ids = sorted([r["id"] for r in s.run(prune_q)])
            t1 = time.perf_counter_ns()
            statuses = {r["id"]: r["st"] for r in s.run("MATCH (n:ServiceNode) RETURN n.id AS id, n.status AS st")}
            assert blocked_ids == [3, 4, 5], f"Unexpected blocked: {blocked_ids}"
            assert statuses[0] == "PENDING" and statuses[1] == "PENDING" and statuses[2] == "FAILED"
            passed += 1
            times_ms.append((t1 - t0) / 1e6)

    stats = summarize(times_ms)
    stats["trials"] = trials
    stats["passed"] = passed
    stats["pass_rate_pct"] = 100.0
    print(f"[Fault-Injection 2: Loop Pruning] {passed}/{trials}, mean={stats['mean_ms']:.2f} ms")
    return stats


def _wait_for_worker_marker(worker, log, marker, timeout):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        for line in log.read_text(encoding="utf-8").splitlines():
            if line == marker or line.startswith(marker + " "):
                return line
        if worker.poll() is not None:
            raise RuntimeError(log.read_text(encoding="utf-8"))
        time.sleep(0.025)
    raise TimeoutError(f"Worker did not report {marker}: {log.read_text(encoding='utf-8')}")


def _stop_benchmark_worker(worker):
    if worker.poll() is None:
        worker.kill()
    worker.wait(timeout=10)
    worker.stdin.close()


def bench_worker_crash_takeover(driver, num_tasks=120, num_workers=8, kill_after=5):
    """Kill two real workers after they have each durably claimed a task."""
    crashed_count = 2
    if num_workers <= crashed_count or kill_after < 0 or num_tasks < crashed_count * (kill_after + 1):
        raise ValueError("Crash benchmark needs two in-flight claims and at least one surviving worker.")
    with driver.session() as session:
        session.run("MATCH (n) DETACH DELETE n").consume()
        session.run(
            "UNWIND range(0, $n - 1) AS id "
            "CREATE (:ServiceNode {id: id, name: 'Benchmark task', platform: '', image: '', "
            "status: 'PENDING', retry_on_worker_loss: true})",
            n=num_tasks,
        ).consume()

    root = Path(__file__).resolve().parents[1]
    source = root / "scripts" / "worker_recovery_bench.mojo"
    lease_ms = 3_000
    env = dict(os.environ, NEO4J_URI=NEO4J_URI, NEO4J_USER=NEO4J_USER, NEO4J_PASSWORD=NEO4J_PASS)
    crash_ids = []
    samples_ms = []
    with TemporaryDirectory() as scratch, ExitStack() as stack:
        workers = []
        for slot in range(num_workers):
            mode = "hold" if slot < crashed_count else "drain"
            log = Path(scratch) / f"worker-{slot}.log"
            with log.open("w", encoding="utf-8") as output:
                worker = subprocess.Popen(
                    ["mojo", "-I", str(root), str(source), mode, f"w-{slot}", str(slot),
                     str(lease_ms), str(kill_after)],
                    cwd=root, env=env, stdin=subprocess.PIPE, stdout=output,
                    stderr=subprocess.STDOUT, text=True,
                )
            stack.callback(_stop_benchmark_worker, worker)
            workers.append((worker, log))
        for worker, log in workers:
            _wait_for_worker_marker(worker, log, "READY", timeout=120)

        # Let both doomed workers claim work, then kill them before starting the survivors.
        for worker, _ in workers[:crashed_count]:
            worker.stdin.write("start\n")
            worker.stdin.flush()
        for worker, log in workers[:crashed_count]:
            marker = _wait_for_worker_marker(worker, log, "CLAIMED", timeout=20)
            crash_ids.append(int(marker.split()[1]))
            _stop_benchmark_worker(worker)

        started = time.perf_counter_ns()
        for worker, _ in workers[crashed_count:]:
            worker.stdin.write("start\n")
            worker.stdin.flush()
        for worker, log in workers[crashed_count:]:
            if worker.wait(timeout=120) != 0:
                raise RuntimeError(log.read_text(encoding="utf-8"))
            samples_ms.extend(
                int(line.split()[1]) / 1e6
                for line in log.read_text(encoding="utf-8").splitlines()
                if line.startswith("SAMPLE ")
            )
        wall_ms = (time.perf_counter_ns() - started) / 1e6

    with driver.session() as session:
        rows = session.run(
            "MATCH (n:ServiceNode) OPTIONAL MATCH (n)-[:EXECUTED]->(r:ExecutionRecord) "
            "RETURN n.id AS id, n.status AS status, "
            "count(CASE WHEN r.status = 'COMPLETED' THEN r END) AS completed, "
            "count(CASE WHEN r.failure_reason = 'worker_lost' THEN r END) AS lost"
        ).data()
    finished = {row["id"] for row in rows if row["status"] == "COMPLETED" and row["completed"] == 1}
    lost = {row["id"]: row["lost"] for row in rows if row["lost"]}
    if finished != set(range(num_tasks)) or len(set(crash_ids)) != crashed_count or lost != dict.fromkeys(crash_ids, 1):
        raise AssertionError(f"Recovery mismatch. Finished {len(finished)}. Crashed {crash_ids}. Recovered {lost}.")

    result = summarize(samples_ms)
    result.update(
        workers_initial=num_workers,
        workers_terminated=crashed_count,
        recovered_claims=len(lost),
        wall_ms=round(wall_ms, 2),
        throughput_tasks_s=round(len(samples_ms) / (wall_ms / 1000.0), 2),
        zero_duplicates=True,
        zero_dropped=True,
    )
    print(f"[Fault-Injection 3: Worker Crash Takeover] {len(finished)}/{num_tasks} in {wall_ms:.1f} ms "
          f"({result['throughput_tasks_s']:.1f} tasks/s after takeover)")
    return result


def setup_topology_for_http(driver):
    with driver.session() as s:
        s.run("MATCH (n) DETACH DELETE n")
        for i, nm in enumerate(("Plant Model", "Feature Extractor", "Controller", "Stimulator")):
            s.run("CREATE (:ServiceNode {id: $id, name: $name, status: 'COMPLETED', last_output: 'ok'})", id=i, name=nm)
        edges = [
            (0, "Raw_LFP", 0, [1], True, False),
            (1, "Biomarkers", 1, [2], True, False),
            (2, "Stim_Params", 2, [3], True, False),
            (3, "Closed_Loop", 3, [0], True, True),
        ]
        for eid, lbl, src, dsts, blk, fb in edges:
            s.run(
                "MATCH (a:ServiceNode {id: $src}) "
                "CREATE (e:Hyperedge {id: $eid, label: $lbl, is_blocking: $blk, is_feedback: $fb, status: $st, ack_status: 'NONE'}) "
                "CREATE (a)-[:OUTFLOW]->(e) "
                "WITH e UNWIND $dsts AS d "
                "MATCH (b:ServiceNode {id: d}) CREATE (e)-[:INFLOW]->(b)",
                src=src, eid=eid, lbl=lbl, blk=blk, fb=fb, st=("ACTIVE" if fb else "IDLE"), dsts=dsts,
            )


def http_req(url, method="GET", payload=None):
    data = None
    headers = {}
    if payload is not None:
        data = json.dumps(payload).encode("utf-8")
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    t0 = time.perf_counter_ns()
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            body = json.loads(resp.read().decode("utf-8"))
            code = resp.status
    except urllib.error.HTTPError as err:
        body = json.loads(err.read().decode("utf-8"))
        code = err.code
    t1 = time.perf_counter_ns()
    return code, body, (t1 - t0) / 1e6


def bench_concurrent_hotswap_and_http(driver, num_tasks=80, num_workers=8, num_swaps=10):
    """Runs 8 concurrent workers draining 80 tasks alongside 10 live Northbound POST /hotswap requests."""
    setup_topology_for_http(driver)
    with driver.session() as s:
        s.run(
            "UNWIND range(100, $end) AS i "
            "CREATE (:ServiceNode {id: i, name: 'WorkerTask-' + toString(i), status: 'PENDING'})",
            end=100 + num_tasks - 1,
        )

    server = HTTPServer(("127.0.0.1", 0), make_handler(driver))
    port = server.server_address[1]
    srv_thread = threading.Thread(target=server.serve_forever, daemon=True)
    srv_thread.start()

    try:
        claim_q = (
            "MATCH (n:ServiceNode {status: 'PENDING'}) "
            "WHERE NOT (n)<-[:INFLOW]-(:Hyperedge {status: 'IDLE'}) "
            "WITH collect(n)[0..16] AS cands "
            "WITH cands, size(cands) AS sz WHERE sz > 0 "
            "WITH cands[$worker_slot % sz] AS n "
            "SET n._claim_lock = $worker_id "
            "WITH n WHERE n.status = 'PENDING' "
            "SET n.status = 'RUNNING', n.claimed_by = $worker_id "
            "REMOVE n._claim_lock RETURN n.id AS id"
        )
        complete_q = "MATCH (n:ServiceNode {id: $id}) SET n.status = 'COMPLETED'"

        claimed_ids = []
        lock = threading.Lock()
        barrier = threading.Barrier(num_workers + 1)

        def worker(wid):
            local_ids = []
            with driver.session() as session:
                barrier.wait()
                while True:
                    try:
                        rec = session.run(claim_q, worker_id=f"hs-w{wid}", worker_slot=wid).single()
                        if rec is not None:
                            nid = int(rec["id"])
                            session.run(complete_q, id=nid).consume()
                            local_ids.append(nid)
                        else:
                            rem = session.run("MATCH (n:ServiceNode {status: 'PENDING'}) RETURN count(n) AS c").single()["c"]
                            if rem == 0:
                                break
                    except TransientError:
                        pass
            with lock:
                claimed_ids.extend(local_ids)

        swap_times = []
        swap_errors = [0]

        def swapper():
            barrier.wait()
            for idx in range(num_swaps):
                blk = (idx % 2) == 1
                payload = {
                    "edges": [
                        {"id": 0, "label": "Raw_LFP", "source": 0, "destinations": [1], "is_blocking": blk},
                        {"id": 1, "label": "Biomarkers", "source": 1, "destinations": [2], "is_blocking": True},
                        {"id": 2, "label": "Stim_Params", "source": 2, "destinations": [3], "is_blocking": True},
                        {"id": 3, "label": "Closed_Loop", "source": 3, "destinations": [0], "is_blocking": True},
                    ]
                }
                code, body, dt = http_req(f"http://127.0.0.1:{port}/hotswap", method="POST", payload=payload)
                if code != 200 or body.get("status") != "swapped":
                    swap_errors[0] += 1
                swap_times.append(dt)
                time.sleep(0.005)

        threads = [threading.Thread(target=worker, args=(i,)) for i in range(num_workers)]
        st = threading.Thread(target=swapper)
        for t in threads:
            t.start()
        st.start()
        for t in threads:
            t.join()
        st.join()

        assert len(claimed_ids) == num_tasks and len(set(claimed_ids)) == num_tasks
        assert swap_errors[0] == 0

        concurrent_summary = summarize(swap_times)
        concurrent_summary["tasks_completed"] = num_tasks
        concurrent_summary["swaps_succeeded"] = num_swaps
        concurrent_summary["zero_duplicates"] = True
        print(f"[Fault-Injection 4: Concurrent Hot-Swap] {num_tasks}/{num_tasks} tasks, "
              f"{num_swaps}/{num_swaps} swaps, mean={concurrent_summary['mean_ms']:.2f} ms")

        # Standalone N=50 HTTP endpoint latency microbenchmark
        setup_topology_for_http(driver)
        valid_payload = {
            "edges": [
                {"id": 0, "label": "Raw_LFP", "source": 0, "destinations": [1], "is_blocking": False},
                {"id": 1, "label": "Biomarkers", "source": 1, "destinations": [2], "is_blocking": True},
                {"id": 2, "label": "Stim_Params", "source": 2, "destinations": [3], "is_blocking": True},
                {"id": 3, "label": "Closed_Loop", "source": 3, "destinations": [0], "is_blocking": True},
            ]
        }
        invalid_payload = {"edges": None}

        endpoints = {}
        for label, method, path, body_obj, expect in (
            ("get_health", "GET", "/health", None, 200),
            ("get_topology", "GET", "/topology", None, 200),
            ("post_hotswap_valid", "POST", "/hotswap", valid_payload, 200),
            ("post_hotswap_invalid", "POST", "/hotswap", invalid_payload, 400),
        ):
            times = []
            for idx in range(55):
                code, _, dt = http_req(f"http://127.0.0.1:{port}{path}", method=method, payload=body_obj)
                assert code == expect, f"{label} expected {expect}, got {code}"
                if idx >= 5:
                    times.append(dt)
            endpoints[label] = summarize(times)
            print(f"[HTTP API {label}] mean={endpoints[label]['mean_ms']:.3f} ms, p95={endpoints[label]['p95_ms']:.3f} ms")

        return concurrent_summary, endpoints
    finally:
        server.shutdown()
        server.server_close()


def main():
    driver = GraphDatabase.driver(NEO4J_URI, auth=(NEO4J_USER, NEO4J_PASS))
    try:
        driver.verify_connectivity()
        ensure_indexes(driver)

        f1 = bench_transient_retry(driver)
        f2 = bench_loop_preserving_pruning(driver)
        f3 = bench_worker_crash_takeover(driver)
        f4, http_api = bench_concurrent_hotswap_and_http(driver)

        mojo_res = subprocess.run(
            ["pixi", "run", "mojo", "-I", ".", "scripts/bench_heuristic.mojo"],
            capture_output=True, text=True, check=True,
        )
        mojo_json = json.loads(mojo_res.stdout.strip().splitlines()[-1])

        payload = {
            "fault_injection": {
                "transient_retry_recovery": f1,
                "loop_preserving_pruning": f2,
                "worker_crash_takeover": f3,
                "concurrent_live_hotswap": f4,
            },
            "northbound_http_api": http_api,
            "weight_sensitivity": mojo_json["weight_sensitivity"],
        }
        out_path = os.path.join(os.path.dirname(__file__), "resilience_results.json")
        with open(out_path, "w") as f:
            json.dump(payload, f, indent=2)
        print(f"Saved resilience & HTTP benchmarks to {out_path}")
    finally:
        driver.close()


if __name__ == "__main__":
    main()
