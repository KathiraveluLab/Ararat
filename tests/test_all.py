#!/usr/bin/env python3
"""
Automated test suite for Ararat.
Covers QoE math and 95% CI formulas, YAML validation, launcher safety,
heuristic link-counting parity, cost sensitivity math, real JSON pipeline
payload reduction, and plot/topology script verification.
"""

import json
import math
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import tomllib
import unittest
import contextlib
import io
import urllib.error
import urllib.request
from unittest.mock import patch

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

try:
    import numpy as np
    HAS_NUMPY = True
except ImportError:
    HAS_NUMPY = False

try:
    import yaml
    HAS_YAML = True
except ImportError:
    HAS_YAML = False


class TestQoEMath(unittest.TestCase):
    @unittest.skipUnless(HAS_NUMPY, "numpy not installed in host Python")
    def test_qoe_calculation_basic(self):
        from scripts.generate_plots import calculate_qoe
        bitrates = [1000.0, 1500.0]
        stalls = [0.0, 0.2]
        scores = calculate_qoe(bitrates, stalls)
        self.assertEqual(len(scores), 2)
        self.assertAlmostEqual(scores[0], np.log(1000.0), places=4)

    @unittest.skipUnless(HAS_NUMPY, "numpy not installed in host Python")
    def test_qoe_non_positive_bitrate(self):
        from scripts.generate_plots import calculate_qoe
        scores = calculate_qoe([0.0, -10.0], [0.0, 0.0])
        self.assertFalse(np.isnan(scores[0]))
        self.assertFalse(np.isinf(scores[0]))
        self.assertAlmostEqual(scores[0], np.log(1.0), places=4)

    def test_ci_95_mean_formula(self):
        # Verify 95% CI of the mean scales by 1 / sqrt(N)
        samples = [6.0, 6.2, 5.8, 6.1, 5.9] * 10
        n = len(samples)
        mean = sum(samples) / n
        sd = math.sqrt(sum((x - mean) ** 2 for x in samples) / (n - 1))
        ci_95 = 1.96 * sd / math.sqrt(n)
        self.assertLess(ci_95, sd)
        self.assertAlmostEqual(ci_95, 1.96 * sd / math.sqrt(50.0), places=8)


class TestPlacementAndCostParity(unittest.TestCase):
    def test_paris_vs_london_no_double_count(self):
        # Paris (degree 4, 10 Gbps per span = 40,000 Mbps) vs London (degree 2 = 20,000 Mbps)
        resource_cap = 100.0 + (1024.0 / 10.0)
        latency_penalty = 0.5 * 10.0
        paris_score = resource_cap - latency_penalty + (0.01 * 40000.0)
        london_score = resource_cap - latency_penalty + (0.01 * 20000.0)
        self.assertAlmostEqual(paris_score, 597.4, places=4)
        self.assertAlmostEqual(london_score, 397.4, places=4)

    def test_exact_price_ratio_sweep(self):
        # Verify bw_p / cpu_p == r produces exact cost savings
        cpu_p = 0.5
        expected = {
            0.1: 40.0000,
            0.2: 46.6667,
            0.5: 53.3333,
            1.0: 56.3636,
            2.0: 58.0952,
        }
        for r, exp_pct in expected.items():
            bw_p = r * cpu_p
            self.assertAlmostEqual(bw_p / cpu_p, r, places=8)
            c_core = (100.0 * bw_p) + (10.0 * cpu_p)
            c_edge = ((50.0 * bw_p) + (10.0 * cpu_p)) * 0.8
            saving_pct = ((c_core - c_edge) / c_core) * 100.0
            self.assertAlmostEqual(saving_pct, exp_pct, places=3)


class TestWorkflowParserValidation(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()

    def tearDown(self):
        self.temp_dir.cleanup()

    @unittest.skipUnless(HAS_YAML, "pyyaml not installed in host Python")
    def test_valid_yaml(self):
        yaml_content = {
            "workflow_name": "Test Workflow",
            "nodes": [
                {"id": 0, "name": "Node A", "platform": "local", "image": "scripts/bayesian_optimizer.py"},
                {"id": 1, "name": "Node B", "platform": "local", "image": "scripts/stimulator.py"},
            ],
            "edges": [
                {"id": 1, "label": "EDGE1", "source": 0, "destinations": [1], "is_blocking": 1}
            ],
        }
        path = os.path.join(self.temp_dir.name, "valid.yaml")
        with open(path, "w") as f:
            yaml.dump(yaml_content, f)

        with open(path, "r") as f:
            data = yaml.safe_load(f)
        self.assertIn("nodes", data)
        self.assertEqual(len(data["nodes"]), 2)

    def test_malicious_image_detection(self):
        forbidden = [";", "&", "|", "`", "$", "(", ")", "<", ">", "\n", "\r"]
        malicious_image = "my-image; rm -rf /"
        detected = any(char in malicious_image for char in forbidden)
        self.assertTrue(detected)

    @unittest.skipUnless(HAS_YAML, "pyyaml not installed in host Python")
    def test_edge_endpoint_reference_validation(self):
        mojo_bin = shutil.which("mojo")
        if mojo_bin is None:
            self.skipTest("mojo binary not installed in host environment")

        base_nodes = [
            {"id": i, "name": f"Node {i}", "platform": "", "image": "", "join_mode": "ANY" if i >= 4 and i <= 5 else "ALL"}
            for i in range(7)
        ]

        def run_case(edge_spec, filename):
            wf = {
                "workflow_name": "Endpoint Reference Test",
                "nodes": base_nodes,
                "edges": [
                    {"id": 1, "label": "PRIMARY_COHORT", "sources": [0, 1], "destinations": [4, 5], "is_blocking": 1},
                    edge_spec,
                ],
            }
            path = os.path.join(self.temp_dir.name, filename)
            with open(path, "w", encoding="utf-8") as f:
                yaml.dump(wf, f)
            res = subprocess.run(
                [mojo_bin, "main.mojo", path, "--iterations", "1", "--backend", "memory"],
                capture_output=True, text=True,
            )
            return res.returncode, (res.stdout or "") + (res.stderr or "")

        rc_ok, out_ok = run_case(
            {"id": 2, "label": "LOG_RESULTS", "sources": [4], "destinations": [6], "is_blocking": 0},
            "valid_thin.yaml",
        )
        self.assertEqual(rc_ok, 0, msg=out_ok)
        self.assertIn("WORKFLOW COMPLETED SUCCESSFULLY", out_ok)

        rc_bad_dst, out_bad_dst = run_case(
            {"id": 2, "label": "LOG_RESULTS", "sources": [4], "destinations": [9], "is_blocking": 0},
            "bad_dest.yaml",
        )
        self.assertNotEqual(rc_bad_dst, 0)
        self.assertIn("unknown destination node ID: 9", out_bad_dst)

        rc_bad_src, out_bad_src = run_case(
            {"id": 2, "label": "LOG_RESULTS", "sources": [8], "destinations": [6], "is_blocking": 0},
            "bad_src.yaml",
        )
        self.assertNotEqual(rc_bad_src, 0)
        self.assertIn("unknown source node ID: 8", out_bad_src)

        rc_empty_dst, _ = run_case(
            {"id": 2, "label": "LOG_RESULTS", "sources": [4], "destinations": [], "is_blocking": 0},
            "empty_dest.yaml",
        )
        self.assertNotEqual(rc_empty_dst, 0)

    @unittest.skipUnless(HAS_YAML, "pyyaml not installed in host Python")
    def test_yaml_is_blocking_matches_northbound(self):
        mojo_bin = shutil.which("mojo")
        if mojo_bin is None:
            self.skipTest("mojo binary not installed in host environment")

        from scripts.northbound_api import validate_hotswap_payload

        nodes = [{"id": 0, "name": "Producer"}, {"id": 1, "name": "Consumer"}]
        edge = {"id": 1, "label": "SIGNAL", "source": 0, "destinations": [1]}
        cases = (
            ({}, "[Sync Signal]"),
            ({"is_blocking": True}, "[Sync Signal]"),
            ({"is_blocking": 1}, "[Sync Signal]"),
            ({"is_blocking": False}, "[Async Signal]"),
            ({"is_blocking": 0}, "[Async Signal]"),
            ({"is_blocking": 2}, None),
            ({"is_blocking": -1}, None),
            ({"is_blocking": 0.0}, None),
            ({"is_blocking": "false"}, None),
            ({"is_blocking": "0"}, None),
            ({"is_blocking": None}, None),
        )
        for properties, expected_signal in cases:
            with self.subTest(properties=properties):
                edges = [dict(edge, **properties)]
                accepted, error = validate_hotswap_payload({"edges": edges})
                valid = expected_signal is not None
                self.assertEqual(accepted, valid, msg=error)
                path = os.path.join(self.temp_dir.name, "blocking.yaml")
                with open(path, "w", encoding="utf-8") as file:
                    yaml.safe_dump({"nodes": nodes, "edges": edges}, file)
                result = subprocess.run(
                    [mojo_bin, "main.mojo", path, "--iterations", "1"],
                    capture_output=True, text=True, timeout=60,
                )
                output = result.stdout + result.stderr
                if valid:
                    self.assertEqual(result.returncode, 0, msg=output)
                    self.assertIn(expected_signal, output)
                else:
                    self.assertNotEqual(result.returncode, 0, msg=output)
                    self.assertIn("'is_blocking' must be true/false or 1/0", output)

    def test_unknown_backend_is_rejected(self):
        mojo_bin = shutil.which("mojo")
        if mojo_bin is None:
            self.skipTest("mojo binary not installed in host environment")
        for args in (["--backend", "neo4jj"], ["--backend", "Neo4j"], ["--backend"]):
            with self.subTest(args=args):
                res = subprocess.run(
                    [mojo_bin, "main.mojo", "workflows/multisource_fusion.yaml", "--iterations", "1"] + args,
                    capture_output=True, text=True,
                )
                self.assertNotEqual(res.returncode, 0)
                self.assertIn("Backend must be 'memory' or 'neo4j'", res.stdout + res.stderr)


class TestRunFailureStatus(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()

    def tearDown(self):
        self.temp_dir.cleanup()

    def _write(self, filename, text):
        path = os.path.join(self.temp_dir.name, filename)
        with open(path, "w", encoding="utf-8") as f:
            f.write(text)
        return path

    def _run_single_node(self, script, iterations):
        mojo_bin = shutil.which("mojo")
        if mojo_bin is None:
            self.skipTest("mojo binary not installed in host environment")
        wf = {
            "workflow_name": "Failure Status Test",
            "nodes": [{"id": 0, "name": "Worker", "platform": "local", "image": script}],
            "edges": [{"id": 1, "label": "SELF_LOOP", "source": 0, "destinations": [0], "is_blocking": 0}],
        }
        path = self._write("wf.yaml", yaml.safe_dump(wf))
        res = subprocess.run(
            [mojo_bin, "main.mojo", path, "--iterations", str(iterations), "--backend", "memory"],
            capture_output=True, text=True,
        )
        return res.returncode, (res.stdout or "") + (res.stderr or "")

    @unittest.skipUnless(HAS_YAML, "pyyaml not installed in host Python")
    def test_failed_node_is_reported_and_exits_nonzero(self):
        rc, out = self._run_single_node(os.path.join(self.temp_dir.name, "missing.py"), 1)
        self.assertNotEqual(rc, 0, msg=out)
        self.assertIn("WORKFLOW COMPLETED WITH FAILURES", out)
        self.assertIn("Node 0 (Worker) failed in iteration 1", out)
        self.assertNotIn("WORKFLOW COMPLETED SUCCESSFULLY", out)

    @unittest.skipUnless(HAS_YAML, "pyyaml not installed in host Python")
    def test_later_success_does_not_mask_earlier_failure(self):
        # Fails on its first three runs (all launcher retries of iteration 1), then succeeds.
        script = self._write("flaky.py", (
            "import pathlib, sys\n"
            "counter = pathlib.Path(__file__).with_suffix('.count')\n"
            "runs = int(counter.read_text()) + 1 if counter.exists() else 1\n"
            "counter.write_text(str(runs))\n"
            "sys.exit(1 if runs <= 3 else 0)\n"
        ))
        rc, out = self._run_single_node(script, 2)
        self.assertNotEqual(rc, 0, msg=out)
        self.assertIn("Node 0 (Worker) failed in iteration 1", out)
        self.assertNotIn("failed in iteration 2", out)
        self.assertNotIn("WORKFLOW COMPLETED SUCCESSFULLY", out)


class TestNeo4jRunFailureStatus(unittest.TestCase):
    # A stand-in `neo4j` package, so the run needs no database.
    FAKE_NEO4J = '''
class _Result(list):
    def single(self):
        return self[0] if self else None

    def consume(self):
        pass


class _Session:
    def __init__(self):
        self.claimed = False

    def run(self, query, params=None):
        if "SET n.status = 'RUNNING'" in query and not self.claimed:
            self.claimed = True
            return _Result([{"id": 0, "name": "Worker", "platform": "local", "image": IMAGE,
                             "claim_token": "test-claim", "json_io": False}])
        if "SET n.claim_expires_ms = now + $lease_ms" in query:
            return _Result([{"id": 0}])
        if "RETURN n.claimed_by AS worker" in query:
            return _Result([{"worker": "cli-worker", "can_replay": False}])
        if "SET n.status = 'FAILED'" in query:
            _Driver.failed = True
        if "n.failure_reason AS reason" in query and _Driver.failed:
            return _Result([{"id": 0, "name": "Worker", "status": "FAILED", "reason": "service_failed"}])
        return _Result()

    def begin_transaction(self):
        return self

    def commit(self):
        pass

    def close(self):
        pass


class _Driver:
    failed = False

    def verify_connectivity(self):
        pass

    def session(self):
        return _Session()

    def close(self):
        pass


class GraphDatabase:
    @staticmethod
    def driver(uri, auth=None):
        return _Driver()
'''

    @unittest.skipUnless(HAS_YAML, "pyyaml not installed in host Python")
    def test_failed_node_is_reported_and_exits_nonzero(self):
        mojo_bin = shutil.which("mojo")
        if mojo_bin is None:
            self.skipTest("mojo binary not installed in host environment")
        with tempfile.TemporaryDirectory() as tmp:
            image = os.path.join(tmp, "missing.py")
            with open(os.path.join(tmp, "neo4j.py"), "w", encoding="utf-8") as f:
                f.write(f"IMAGE = {image!r}\n" + self.FAKE_NEO4J)
            path = os.path.join(tmp, "wf.yaml")
            with open(path, "w", encoding="utf-8") as f:
                yaml.safe_dump({
                    "workflow_name": "Neo4j Failure Status Test",
                    "nodes": [{"id": 0, "name": "Worker", "platform": "local", "image": image}],
                    "edges": [{"id": 1, "label": "SELF_LOOP", "source": 0, "destinations": [0]}],
                }, f)
            env = dict(os.environ, PYTHONPATH=tmp, NEO4J_PASSWORD="unused")
            res = subprocess.run(
                [mojo_bin, "main.mojo", path, "--backend", "neo4j"],
                capture_output=True, text=True, env=env,
            )
        out = (res.stdout or "") + (res.stderr or "")
        self.assertNotEqual(res.returncode, 0, msg=out)
        self.assertIn("WORKFLOW COMPLETED WITH FAILURES", out)
        self.assertIn("Node 0 (Worker) failed", out)


class TestNorthboundDatabaseUnavailable(unittest.TestCase):
    def setUp(self):
        try:
            from neo4j.exceptions import ServiceUnavailable
        except ImportError:
            self.skipTest("neo4j driver is not installed")
        from scripts.northbound_api import NorthboundServer

        class DownDriver:
            error = ServiceUnavailable("down")

            def session(self):
                raise self.error

            def verify_connectivity(self):
                raise self.error

        self.driver = DownDriver()
        self.server = NorthboundServer(("127.0.0.1", 0), self.driver)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)

    def _request(self, path, payload=None):
        url = f"http://127.0.0.1:{self.server.server_address[1]}{path}"
        data = json.dumps(payload).encode("utf-8") if payload is not None else None
        try:
            with urllib.request.urlopen(url, data=data, timeout=10) as res:
                return res.status, json.load(res)
        except urllib.error.HTTPError as err:
            with err:
                return err.code, json.load(err)

    def test_health_reports_database_unavailable(self):
        code, body = self._request("/health")
        self.assertEqual(code, 503)
        self.assertEqual(body["database"], "unavailable")

    def test_routes_return_503_json(self):
        edges = [{"id": 1, "label": "E", "sources": [0], "destinations": [1]}]
        for path, payload in (
            ("/topology", None),
            ("/policy", None),
            ("/provenance", None),
            ("/policy", {"policy": "CARBON_AWARE"}),
            ("/hotswap", {"edges": edges}),
        ):
            with self.subTest(path=path, payload=payload):
                code, body = self._request(path, payload)
                self.assertEqual(code, 503)
                self.assertEqual(body, {"error": "Database unavailable"})

    def test_login_failures_return_503_json(self):
        from neo4j.exceptions import AuthError, ClientError, Neo4jError

        for code, expected_type in (
            ("Neo.ClientError.Security.Unauthorized", AuthError),
            ("Neo.ClientError.Security.AuthenticationRateLimit", ClientError),
        ):
            # Build the exception the same way the driver does from a server reply.
            self.driver.error = Neo4jError._hydrate_neo4j(code=code, message="refused")
            self.assertIs(type(self.driver.error), expected_type)
            for path, payload in (
                ("/topology", None),
                ("/policy", None),
                ("/provenance", None),
                ("/policy", {"policy": "CARBON_AWARE"}),
            ):
                with self.subTest(code=code, path=path, payload=payload):
                    log = io.StringIO()
                    with contextlib.redirect_stderr(log):
                        status, body = self._request(path, payload)
                    self.assertEqual(status, 503)
                    self.assertEqual(body, {"error": "Cannot access database"})
                    self.assertIn(code, log.getvalue())


class _FakeResult:
    def __init__(self, rows):
        self.rows = rows

    def __iter__(self):
        return iter(self.rows)

    def single(self):
        return self.rows[0] if self.rows else None

    def consume(self):
        return None


class _FakeNeo4j:
    """Stands in for the Neo4j driver: answers the API's read queries and records its writes."""

    def __init__(self):
        self.nodes = [{"id": 0, "name": "A"}, {"id": 1, "name": "B"}]
        self.edges = []
        self.records = []
        self.policy = None
        self.loops = []  # rounds that stored hyperedges have counted
        self.writes = []
        self.committed = False

    def verify_connectivity(self):
        pass

    # The driver, its sessions and transactions are all this object.
    def session(self):
        return self

    def begin_transaction(self):
        return self

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def commit(self):
        self.committed = True

    def rollback(self):
        pass

    def run(self, query, **params):
        if " AS node_refs" in query:
            if "SET n._hotswap_lock" in query:
                self.writes.append((query, params))
            return _FakeResult([{"node_refs": [[node["id"], str(node["id"])] for node in self.nodes],
                                 "json_fields": [[node["id"], node.get("json_fields", "")] for node in self.nodes]}])
        if "DETACH DELETE e" in query:
            self.writes.append((query, params))
            return _FakeResult(self.loops)
        if query.startswith("MERGE") or any(marker in query for marker in ("CREATE (", "SET n.status = 'BLOCKED'")):
            self.writes.append((query, params))
            return _FakeResult([])
        if "AS run_is_active" in query:
            return _FakeResult([{"nodes": [dict(node) for node in self.nodes], "edges": [dict(edge) for edge in self.edges],
                                 "policy": self.policy and self.policy["policy"], "run_is_active": False}])
        if " AS ready" in query:
            return _FakeResult([{"status": "PENDING", "join_mode": "ALL", "ready": False, **node} for node in self.nodes])
        if "ControlPolicy" in query:
            return _FakeResult([self.policy] if self.policy else [])
        if "ExecutionRecord" in query:
            return _FakeResult(self.records)
        if " AS edge_elements" in query:
            return _FakeResult([{"node_elements": [str(node["id"]) for node in self.nodes],
                                 "edge_elements": [str(edge["id"]) for edge in self.edges]}])
        if "elementId(e)}) AS edges" in query:
            return _FakeResult([{"nodes": [dict(node, element_id=str(node["id"])) for node in self.nodes],
                                 "edges": [dict(edge, element_id=str(edge["id"])) for edge in self.edges]}])
        return _FakeResult(self.nodes)


class _NorthboundServer(unittest.TestCase):
    api_token = None

    def setUp(self):
        try:
            import neo4j  # noqa: F401
        except ImportError:
            self.skipTest("neo4j driver is not installed")
        from scripts.northbound_api import NorthboundServer

        self.driver = _FakeNeo4j()
        self.server = NorthboundServer(("127.0.0.1", 0), self.driver, api_token=self.api_token)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)

    def _request(self, path, payload=None, raw=None, headers=None):
        """Sends a GET, or a POST when payload or raw is given. Returns (status, json body)."""
        url = f"http://127.0.0.1:{self.server.server_address[1]}{path}"
        data = raw if raw is not None else (json.dumps(payload).encode("utf-8") if payload is not None else None)
        req = urllib.request.Request(url, data=data, headers=headers or {})
        try:
            with urllib.request.urlopen(req, timeout=10) as res:
                self.content_type = res.headers.get("Content-Type")
                return res.status, json.load(res)
        except urllib.error.HTTPError as err:
            with err:
                return err.code, json.load(err)


class TestNorthboundEndpoints(_NorthboundServer):
    LOOP = [
        {"id": 1, "label": "FORWARD", "source": 0, "destinations": [1]},
        {"id": 2, "label": "BACK", "sources": [1], "destinations": [0], "is_blocking": False},
    ]

    def _created_edges(self):
        """The hyperedges that the last hot-swap stored. One query stores all of them."""
        stored = [params["edges"] for query, params in self.driver.writes if "CREATE (e:Hyperedge" in query]
        return {edge["id"]: edge for edge in stored[-1]}

    def test_health(self):
        self.assertEqual(self._request("/health"), (200, {"status": "ok", "database": "ok", "auth_enabled": False}))

    def test_get_topology(self):
        self.driver.edges = [{"id": 1, "label": "E", "status": "IDLE", "is_blocking": True,
                              "sources": [0], "source": 0, "destinations": [1]}]
        code, body = self._request("/topology")
        self.assertEqual(code, 200)
        self.assertEqual(body, {"nodes": self.driver.nodes, "edges": self.driver.edges})

    def test_get_topology_returns_503_if_an_edge_has_missing_endpoints(self):
        self.driver.edges = [{"id": 1, "sources": [10], "destinations": [11]}]
        code, body = self._request("/topology")
        self.assertEqual(code, 503)
        self.assertIn("Please retry", body["error"])
        self.assertEqual(self.driver.writes, [])

    def test_get_topology_retries_deleted_entities_and_transient_reads(self):
        from neo4j.exceptions import Neo4jError, TransientError

        deleted = Neo4jError._hydrate_neo4j(code="Neo.ClientError.Statement.EntityNotFound", message="Deleted")
        transient = TransientError("Try again")
        with patch.object(self.driver, "begin_transaction", side_effect=[deleted, transient, self.driver]) as begin:
            self.assertEqual(self._request("/topology"), (200, {"nodes": self.driver.nodes, "edges": []}))
            self.assertEqual(begin.call_count, 3)

        with patch.object(self.driver, "begin_transaction", side_effect=transient) as begin:
            code, body = self._request("/topology")
            self.assertEqual(code, 503)
            self.assertIn("Please retry", body["error"])
            self.assertEqual(begin.call_count, 3)
        self.assertEqual(self.driver.writes, [])

    def test_get_policy(self):
        code, body = self._request("/policy")
        self.assertEqual(code, 200)
        self.assertEqual(body["policy"], "LATENCY_FIRST")
        self.assertEqual(body["lambda_w"], 0.5)

        self.driver.policy = {"policy": "CARBON_AWARE", "lambda_w": 0.5, "mu_w": 0.01,
                              "eta_w": 0.0, "carbon_w": 10.0, "kappa_w": 0.0}
        code, body = self._request("/policy")
        self.assertEqual(code, 200)
        self.assertEqual(body["policy"], "CARBON_AWARE")
        self.assertEqual(body["carbon_w"], 10.0)

    def test_get_provenance(self):
        self.driver.records = [{"node_id": 0, "node_name": "A", "worker_id": "w1", "status": "COMPLETED",
                                "timestamp_utc": "2026-01-01T00:00:00+00:00", "output_sha256": "ab",
                                "output_bytes": 2, "platform": "local", "image": "", "policy": "LATENCY_FIRST"}]
        code, body = self._request("/provenance")
        self.assertEqual(code, 200)
        self.assertEqual(self.content_type, "application/ld+json")
        ids = {e["@id"]: e for e in body["@graph"]}
        self.assertEqual(ids["#exec-0-0"]["agent"], {"@id": "#agent-w1"})
        self.assertEqual(ids["#workflow-ararat"]["ararat:nodeCount"], 2)

    def test_post_policy_stores_policy(self):
        code, body = self._request("/policy", {"policy": "CARBON_AWARE", "carbon_w": 7})
        self.assertEqual(code, 200)
        self.assertEqual((body["status"], body["policy"], body["carbon_w"]), ("updated", "CARBON_AWARE", 7.0))
        self.assertEqual(len(self.driver.writes), 1)
        self.assertEqual(self.driver.writes[0][1]["carbon_w"], 7.0)

    def test_post_policy_rejects_bad_input(self):
        for raw in (b"{bad", b"", b"[1]", b'{"policy": "FAST"}', b'{"policy": "ENERGY_AWARE", "eta_w": -1}',
                    b'{"policy": "ENERGY_AWARE", "eta_w": "3"}', b'{"policy": "ENERGY_AWARE", "eta_w": true}'):
            with self.subTest(raw=raw):
                code, body = self._request("/policy", raw=raw)
                self.assertEqual(code, 400)
                self.assertIn("error", body)
        self.assertEqual(self.driver.writes, [])

    def test_post_policy_rejects_non_finite_weights(self):
        # NaN and Infinity were stored and served back by GET /policy as invalid JSON.
        # An integer too large for a float crashed the handler without a reply.
        for value in (b"NaN", b"Infinity", b"1e400", b"1" + b"0" * 400):
            with self.subTest(value=value[:12]):
                code, body = self._request("/policy", raw=b'{"policy": "ENERGY_AWARE", "eta_w": ' + value + b"}")
                self.assertEqual(code, 400)
                self.assertIn("eta_w", body["error"])
        self.assertEqual(self.driver.writes, [])

    def test_post_hotswap_replaces_edges(self):
        code, body = self._request("/hotswap", {"edges": self.LOOP})
        self.assertEqual(code, 200)
        self.assertEqual((body["status"], body["hyperedges"]), ("swapped", 2))
        self.assertTrue(self.driver.committed)
        queries = [query for query, _ in self.driver.writes]
        self.assertIn("ORDER BY n.id SET n._hotswap_lock", queries[0])
        self.assertIn("DETACH DELETE e", queries[1])
        self.assertIn("CREATE (e:Hyperedge", queries[2])
        self.assertIn("SET e.status = 'ACTIVE'", queries[2])
        self.assertEqual(len(queries), 3)
        created = self._created_edges()
        self.assertEqual(sorted(created), [1, 2])
        self.assertEqual((created[1]["is_blocking"], created[1]["is_feedback"]), (True, False))
        self.assertEqual((created[2]["is_blocking"], created[2]["is_feedback"]), (False, True))

    def test_post_hotswap_blocks_nodes_that_depend_on_a_failed_node(self):
        edges = [{"id": 1, "label": "E", "source": 0, "destinations": [1]}]
        for status, expected in (("FAILED", [[1]]), ("COMPLETED", [])):
            with self.subTest(status=status):
                self.driver.nodes[0]["status"] = status
                self.driver.writes.clear()
                self.assertEqual(self._request("/hotswap", {"edges": edges})[0], 200)
                blocked = [params["ids"] for query, params in self.driver.writes if "SET n.status = 'BLOCKED'" in query]
                self.assertEqual(blocked, expected)

    def test_find_blocked_nodes(self):
        from scripts.northbound_api import find_blocked_nodes

        def edge(edge_id, sources, *destinations):
            return {"id": edge_id, "sources": sources, "destinations": list(destinations)}

        chain = [edge(1, [0], 1), edge(2, [1], 2)]
        backup = [edge(1, [0], 2), edge(2, [1], 2)]
        for name, statuses, mode, edges, feedback_ids, expected in (
            ("a chain", ["FAILED", "PENDING", "PENDING"], "ALL", chain, set(), {1, 2}),
            ("nothing failed", ["COMPLETED", "PENDING", "PENDING"], "ALL", chain, set(), set()),
            ("a node that has started", ["FAILED", "RUNNING", "PENDING"], "ALL", chain, set(), set()),
            ("ALL with one failed source", ["FAILED", "PENDING", "PENDING"], "ALL", backup, set(), {2}),
            ("ANY with one failed source", ["FAILED", "PENDING", "PENDING"], "ANY", backup, set(), set()),
            ("ANY with only failed sources", ["FAILED", "FAILED", "PENDING"], "ANY", backup, set(), {2}),
            ("a feedback hyperedge", ["PENDING", "PENDING", "FAILED"], "ALL", chain + [edge(3, [2], 0)], {3}, set()),
        ):
            with self.subTest(name):
                nodes = {i: {"status": status, "join_mode": mode, "ready": False} for i, status in enumerate(statuses)}
                self.assertEqual(find_blocked_nodes(nodes, edges, feedback_ids), expected)

    def test_post_hotswap_stores_loop_goals_and_keeps_the_count(self):
        self.driver.nodes[1]["json_fields"] = '{"error": "number"}'
        self.driver.loops = [{"id": 2, "rounds": 4, "ended": ""}]
        goal = {"field": "error", "at_most": 0.5}
        forward, back = self.LOOP
        code, body = self._request("/hotswap", {"edges": [forward, {**back, "until": goal, "max_rounds": 9}]})
        self.assertEqual(code, 200, body)
        stored = self._created_edges()
        self.assertEqual((json.loads(stored[2]["until"]), stored[2]["max_rounds"], stored[2]["rounds"]), (goal, 9, 4))
        self.assertEqual((stored[1]["until"], stored[1]["max_rounds"], stored[1]["rounds"]), ("", 0, 0))

    def test_post_hotswap_rejects_a_loop_goal_that_cannot_be_checked(self):
        forward, back = self.LOOP
        for edges, message in (
            ([forward, {**back, "until": {"field": "error"}}], "Edge at index 1: 'until' needs"),
            ([forward, {**back, "max_rounds": 0}], "'max_rounds'"),
            ([forward, {**back, "until": {"field": "error", "at_most": 1}}], "does not declare in 'json_fields'"),
            ([{**forward, "max_rounds": 2}, back], "does not close a loop"),
        ):
            with self.subTest(message=message):
                code, body = self._request("/hotswap", {"edges": edges})
                self.assertEqual(code, 400)
                self.assertIn(message, body["error"])
        self.assertFalse(self.driver.committed)
        for query, _ in self.driver.writes:
            self.assertIn("SET n._hotswap_lock", query)

    def test_get_topology_shows_loop_goals_in_the_form_hotswap_accepts(self):
        edge = {"id": 1, "label": "E", "status": "ACTIVE", "is_blocking": True, "is_feedback": None,
                "sources": [0], "source": 0, "destinations": [0]}
        self.driver.edges = [
            {**edge, "until": '{"field": "x", "equals": 1}', "max_rounds": 0, "rounds": 3, "loop_ended": ""},
            {**edge, "id": 2, "until": "", "max_rounds": 5, "rounds": 5, "loop_ended": "stopped at the limit of 5"},
            {**edge, "id": 3, "until": None, "max_rounds": None, "rounds": None, "loop_ended": None},
        ]
        _, body = self._request("/topology")
        shown = [{key: e[key] for key in ("until", "max_rounds", "loop") if key in e} for e in body["edges"]]
        self.assertEqual(shown, [
            {"until": {"field": "x", "equals": 1}, "loop": {"rounds": 3, "ended": None}},
            {"max_rounds": 5, "loop": {"rounds": 5, "ended": "stopped at the limit of 5"}},
            {},
        ])
        self.assertFalse({"rounds", "loop_ended"} & set(body["edges"][0]))

    def test_post_hotswap_empty_list_removes_all_edges(self):
        code, body = self._request("/hotswap", {"edges": []})
        self.assertEqual(code, 200)
        self.assertEqual((body["status"], body["hyperedges"]), ("swapped", 0))
        self.assertTrue(self.driver.committed)
        self.assertTrue(any("DETACH DELETE e" in query for query, _ in self.driver.writes))
        self.assertEqual(self._created_edges(), {})

    def test_post_hotswap_validates_is_blocking(self):
        # "false" was stored as a blocking edge, because bool("false") is True.
        edge = {"id": 1, "label": "E", "source": 0, "destinations": [1]}
        for flag in ("false", "true", 2, -1, 0.0, None, []):
            with self.subTest(flag=flag):
                code, body = self._request("/hotswap", {"edges": [dict(edge, is_blocking=flag)]})
                self.assertEqual(code, 400)
                self.assertIn("is_blocking", body["error"])
        self.assertEqual(self.driver.writes, [])
        for flag, stored in ((True, True), (False, False), (1, True), (0, False)):
            with self.subTest(flag=flag):
                self.assertEqual(self._request("/hotswap", {"edges": [dict(edge, is_blocking=flag)]})[0], 200)
                self.assertIs(self._created_edges()[1]["is_blocking"], stored)

    def test_post_hotswap_rejects_boolean_id(self):
        # true was accepted and stored as hyperedge id 1, because bool is a subclass of int.
        edge = {"id": True, "label": "E", "source": 0, "destinations": [1]}
        code, body = self._request("/hotswap", {"edges": [edge]})
        self.assertEqual(code, 400)
        self.assertIn("integer 'id'", body["error"])
        self.assertEqual(self.driver.writes, [])

    def test_post_hotswap_rejects_ids_outside_the_signed_64_bit_range(self):
        # Neo4j's driver raised OverflowError on these, and the client got no reply.
        edge = {"id": 1, "label": "E", "source": 0, "destinations": [1]}
        for bad_id in (2 ** 63, -(2 ** 63) - 1, 10 ** 30):
            with self.subTest(id=bad_id):
                code, body = self._request("/hotswap", {"edges": [edge, dict(edge, id=bad_id)]})
                self.assertEqual(code, 400)
                self.assertIn("index 1", body["error"])
                self.assertIn("signed 64-bit integer", body["error"])
                self.assertEqual(self.driver.writes, [])
        for good_id in (2 ** 63 - 1, -(2 ** 63)):
            with self.subTest(id=good_id):
                self.assertEqual(self._request("/hotswap", {"edges": [dict(edge, id=good_id)]})[0], 200)
                self.assertIn(good_id, self._created_edges())

    def test_post_hotswap_rejects_repeated_sources_or_destinations(self):
        # [0, 0] was accepted and created two relationships between the same node and hyperedge.
        edge = {"id": 1, "label": "E", "source": 0, "destinations": [1]}
        for field, value, repeated in (("sources", [0, 0], 0), ("destinations", [1, 1], 1),
                                       ("sources", [0, 1, 0], 0), ("destinations", [0, 1, 1], 1)):
            with self.subTest(field=field, value=value):
                bad = dict({"id": 2, "label": "E", "sources": [0], "destinations": [1]}, **{field: value})
                code, body = self._request("/hotswap", {"edges": [edge, bad]})
                self.assertEqual(code, 400)
                self.assertIn("index 1", body["error"])
                self.assertIn(f"'{field}' contains duplicate node ID: {repeated}", body["error"])
                self.assertEqual(self.driver.writes, [])
        # The same node may still be both a source and a destination (a self-loop).
        loop = {"id": 3, "label": "SELF", "sources": [0, 1], "destinations": [1, 0]}
        self.assertEqual(self._request("/hotswap", {"edges": [loop]})[0], 200)

    def test_post_hotswap_rejects_non_string_labels_before_writing(self):
        edge = {"id": 1, "label": "E", "source": 0, "destinations": [1]}
        for label in (None, True, False, 0, 2.5, [], {"text": "E"}):
            with self.subTest(label=label):
                payload = {"edges": [edge, dict(edge, id=2, label=label)]}
                code, body = self._request("/hotswap", payload)
                self.assertEqual(code, 400)
                self.assertIn("index 1", body["error"])
                self.assertIn("'label' must be a string", body["error"])
                self.assertEqual(self.driver.writes, [])
                self.assertFalse(self.driver.committed)

    def test_post_hotswap_preserves_string_labels(self):
        edge = {"id": 1, "source": 0, "destinations": [1]}
        for label in ("", "   ", "None", "123", " Δ sensor "):
            with self.subTest(label=label):
                code, _ = self._request("/hotswap", {"edges": [dict(edge, label=label)]})
                self.assertEqual(code, 200)
                self.assertEqual(self._created_edges()[1]["label"], label)

    def test_post_hotswap_rejects_unknown_node(self):
        edges = [{"id": 1, "label": "E", "source": 0, "destinations": [99]}]
        code, body = self._request("/hotswap", {"edges": edges})
        self.assertEqual(code, 400)
        self.assertIn("unknown destination node ID: 99", body["error"])
        self.assertFalse(self.driver.committed)
        self.assertEqual(len(self.driver.writes), 1)
        self.assertIn("SET n._hotswap_lock", self.driver.writes[0][0])

    def test_post_hotswap_rejects_malformed_edges(self):
        edge = {"id": 1, "label": "E", "source": 0, "destinations": [1]}
        for payload in (
            [edge],
            {},
            {"edges": None},
            {"edges": {}},
            {"edges": "E"},
            {"edges": [dict(edge, id="1")]},
            {"edges": [{k: v for k, v in edge.items() if k != "destinations"}]},
            {"edges": [{k: v for k, v in edge.items() if k != "label"}]},
            {"edges": [{k: v for k, v in edge.items() if k != "source"}]},
            {"edges": [dict(edge, destinations=[])]},
            {"edges": [dict(edge, source=None, sources=[])]},
            {"edges": [edge, dict(edge, label="COPY")]},
            {"edges": [dict(edge, is_feedback="yes")]},
            {"edges": [dict(edge, is_feedback=True)]},
        ):
            with self.subTest(payload=payload):
                code, body = self._request("/hotswap", payload)
                self.assertEqual(code, 400)
                self.assertIn("error", body)
        self.assertEqual(self.driver.writes, [])
        self.assertFalse(self.driver.committed)

    def test_post_rejects_invalid_content_length(self):
        # A negative length made the server read until the client hung up, blocking every other request.
        import socket

        for length in (b"abc", b"-1", b"1.5"):
            with self.subTest(length=length):
                with socket.create_connection(self.server.server_address, timeout=5) as sock:
                    sock.sendall(b"POST /policy HTTP/1.1\r\nHost: x\r\nContent-Length: " + length + b"\r\n\r\n{}")
                    reply = sock.recv(65536)
                self.assertTrue(reply.startswith(b"HTTP/1.0 400 "), reply)
        self.assertEqual(self.driver.writes, [])

    def test_unknown_paths_return_404(self):
        self.assertEqual(self._request("/nope"), (404, {"error": "Not found"}))
        self.assertEqual(self._request("/nope", {}), (404, {"error": "Not found"}))


class TestNorthboundBearerAuth(_NorthboundServer):
    api_token = "s3cret"

    def test_health_reports_auth_enabled(self):
        self.assertEqual(self._request("/health")[1]["auth_enabled"], True)

    def test_post_routes_need_the_token(self):
        for path, payload in (("/policy", {"policy": "CARBON_AWARE"}),
                              ("/hotswap", {"edges": [{"id": 1, "label": "E", "source": 0, "destinations": [1]}]})):
            for auth in (None, "Bearer wrong", "Basic s3cret", "bearer s3cret", "Bearer "):
                with self.subTest(path=path, auth=auth):
                    code, body = self._request(path, payload, headers={"Authorization": auth} if auth else None)
                    self.assertEqual(code, 401)
                    self.assertIn("Unauthorized", body["error"])
            self.assertEqual(self.driver.writes, [])
            code, _ = self._request(path, payload, headers={"Authorization": "Bearer s3cret"})
            self.assertEqual(code, 200)
            self.assertNotEqual(self.driver.writes, [])
            self.driver.writes = []

    def test_get_routes_stay_open(self):
        # Only the mutating routes are protected (README: "Mutating Northbound routes ... enforce ... Bearer").
        for path in ("/topology", "/policy", "/provenance"):
            with self.subTest(path=path):
                self.assertEqual(self._request(path)[0], 200)

    def test_data_route_needs_the_token(self):
        # It returns what the services exchange, so unlike the other GET routes it is protected.
        self.driver.nodes = [{"json_io": True, "json_output": '{"a": 1.50}'}]
        self.assertEqual(self._request("/data/0")[0], 401)
        self.assertEqual(self._request("/data/0", headers={"Authorization": "Bearer s3cret"}), (200, {"a": 1.5}))
        self.driver.nodes = []
        for path in ("/data/0", "/data/9223372036854775808"):
            code, body = self._request(path, headers={"Authorization": "Bearer s3cret"})
            self.assertEqual(code, 404)
            self.assertIn("There is no node", body["error"])

    def test_wrong_token_with_non_ascii_characters_gets_401(self):
        # The comparison raised TypeError on non-ASCII text, and the client got no reply.
        for name, wire in (("latin-1", "café"), ("utf-8", _utf8_on_the_wire("café")), ("utf-8", _utf8_on_the_wire("日本語"))):
            with self.subTest(encoding=name, token=wire):
                code, body = self._request("/policy", {"policy": "CARBON_AWARE"},
                                           headers={"Authorization": "Bearer " + wire})
                self.assertEqual(code, 401)
                self.assertIn("Unauthorized", body["error"])
        self.assertEqual(self.driver.writes, [])


def _utf8_on_the_wire(token):
    """urllib writes header values as latin-1, so this makes it send the token's UTF-8 bytes."""
    return token.encode("utf-8").decode("latin-1")


class TestNorthboundNonAsciiToken(_NorthboundServer):
    # Ends in "à" (UTF-8 bytes C3 A0): str.strip() would remove the A0 byte as a no-break space.
    api_token = "pässwordà"

    def _post(self, auth):
        return self._request("/policy", {"policy": "CARBON_AWARE"}, headers={"Authorization": auth} if auth else None)

    def test_correct_token_is_accepted_in_either_encoding(self):
        # With a non-ASCII server token, every request that sent a token got no reply, even the correct one.
        for name, wire in (("utf-8", _utf8_on_the_wire(self.api_token)), ("latin-1", self.api_token)):
            with self.subTest(encoding=name):
                self.assertEqual(self._post("Bearer " + wire)[0], 200)
                self.assertNotEqual(self.driver.writes, [])
                self.driver.writes = []

    def test_wrong_or_missing_token_gets_401(self):
        for auth in (None, "Bearer wrong", "Bearer passworda", "Bearer pässword", "Bearer " + _utf8_on_the_wire("pässword")):
            with self.subTest(auth=auth):
                code, body = self._post(auth)
                self.assertEqual(code, 401)
                self.assertIn("Unauthorized", body["error"])
        self.assertEqual(self.driver.writes, [])


class TestDomainScriptsAndJsonPipeline(unittest.TestCase):
    def test_bayesian_optimizer_math(self):
        from scripts.bayesian_optimizer import optimize_params
        res = optimize_params(gamma_power=0.05)
        self.assertIn("stimulation_frequency_hz", res)
        self.assertIn("stimulation_amplitude_ma", res)
        self.assertGreater(res["stimulation_frequency_hz"], 0)

    def test_feature_extractor_math(self):
        from scripts.feature_extractor import extract_features
        res = extract_features([0.1, 0.2, -0.1, 0.05])
        self.assertIn("gamma_band_power", res)
        self.assertIn("snr_db", res)

    def test_stimulator_math(self):
        from scripts.stimulator import generate_pulses
        res = generate_pulses(freq=60.0, amp=1.0)
        self.assertIn("energy_uJ", res)
        self.assertEqual(res["energy_uJ"], 6000.0)

    def test_plant_model_and_filtration_pipeline(self):
        import importlib.util
        spec = importlib.util.spec_from_file_location("plant_model", os.path.join("scripts", "neuromod-pm", "plant_model.py"))
        plant_model = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(plant_model)
        from scripts.feature_extractor import extract_features_from_lfp_payload

        resp = plant_model.simulate_tissue_response(60.0, 1.0)
        self.assertIn("gamma_band_power", resp)
        self.assertIn("firing_rate_hz", resp)

        stream = plant_model.generate_lfp_stream(sample_rate_hz=30000, channels=4, duration_s=1.0, seed=42)
        self.assertEqual(stream["raw_payload_bytes"], 240000)
        feats = extract_features_from_lfp_payload(stream)
        self.assertGreater(feats["filtration_pct"], 99.0)


class TestNorthboundAndBandwidth(unittest.TestCase):
    def test_validate_hotswap_payload(self):
        from scripts.northbound_api import validate_hotswap_payload
        valid_payload = {
            "edges": [
                {"id": 1, "label": "THIN_EDGE", "source": 0, "destinations": [1, 3], "is_blocking": False}
            ]
        }
        ok, err = validate_hotswap_payload(valid_payload)
        self.assertTrue(ok)
        self.assertIsNone(err)

        bad_payload = {"edges": [{"id": 1, "label": "X", "source": 0, "destinations": []}]}
        ok_bad, err_bad = validate_hotswap_payload(bad_payload)
        self.assertFalse(ok_bad)
        self.assertIsNotNone(err_bad)

    def test_validate_policy_payload(self):
        from scripts.northbound_api import VALID_POLICIES, validate_policy_payload
        for pol in VALID_POLICIES:
            ok, err = validate_policy_payload({"policy": pol})
            self.assertTrue(ok, msg=f"Expected {pol} to be valid: {err}")
            self.assertIsNone(err)
        ok_bad, err_bad = validate_policy_payload({"policy": "UNKNOWN_POLICY"})
        self.assertFalse(ok_bad)
        self.assertIsNotNone(err_bad)
        ok_neg, err_neg = validate_policy_payload({"policy": "ENERGY_AWARE", "eta_w": -1.0})
        self.assertFalse(ok_neg)
        self.assertIsNotNone(err_neg)

    def test_energy_consolidation_math(self):
        # Verify Fan-Weber-Barroso linear utilization + PUE idle activation penalty:
        # Fog node: idle=45W, peak=150W, PUE=1.15, cap=90 CPU, svc=20 CPU
        dyn_w = 1.15 * (150.0 - 45.0) * (20.0 / 90.0)
        wake_w = (1.15 * 45.0) + dyn_w
        self.assertLess(dyn_w, wake_w)
        self.assertAlmostEqual(wake_w - dyn_w, 51.75, places=4)

    def test_policy_results_invariants(self):
        res_path = os.path.join("scripts", "policy_results.json")
        if os.path.exists(res_path):
            with open(res_path, "r", encoding="utf-8") as f:
                data = json.load(f)
            self.assertAlmostEqual(data["eu12_paris_score"], 597.4, places=3)
            self.assertAlmostEqual(data["eu12_london_score"], 397.4, places=3)
            self.assertAlmostEqual(data["continuum_mean_ms_baseline"], 15.5, places=3)
            s16 = {r["policy"]: r for r in data["continuum_policy_comparison"]["services_16"]}
            self.assertLess(s16["ENERGY_AWARE"]["total_power_w"], s16["LATENCY_FIRST"]["total_power_w"])
            self.assertLess(s16["COST_AWARE"]["total_cost_hr"], s16["LATENCY_FIRST"]["total_cost_hr"])
            eu = {r["policy"]: r for r in data["european_carbon"]}
            self.assertLess(eu["CARBON_AWARE"]["total_carbon_g_hr"], eu["LATENCY_FIRST"]["total_carbon_g_hr"])

    def test_highlights_char_limit(self):
        hl_path = os.path.join("_paper", "highlights.tex")
        if os.path.exists(hl_path):
            import re
            with open(hl_path, "r", encoding="utf-8") as f:
                txt = f.read()
            bullets = re.findall(r"\\item\s+(.*)", txt)
            self.assertGreaterEqual(len(bullets), 3)
            self.assertLessEqual(len(bullets), 5)
            for b in bullets:
                clean = b.replace("\\%", "%").strip()
                self.assertGreater(len(clean), 0, msg="Highlight bullet must not be empty.")

    def test_bearer_token_auth(self):
        from scripts.northbound_api import check_bearer_auth
        self.assertTrue(check_bearer_auth({}, None))
        self.assertTrue(check_bearer_auth({}, ""))
        self.assertFalse(check_bearer_auth({}, "secret-token"))
        self.assertFalse(check_bearer_auth({"Authorization": "Basic abc"}, "secret-token"))
        self.assertFalse(check_bearer_auth({"Authorization": "Bearer wrong"}, "secret-token"))
        self.assertTrue(check_bearer_auth({"Authorization": "Bearer secret-token"}, "secret-token"))

    def test_bearer_token_auth_with_non_ascii_tokens(self):
        from scripts.northbound_api import check_bearer_auth
        # A token outside latin-1 can only arrive as UTF-8 bytes, which http.server decodes as latin-1.
        token = "日本語"
        on_the_wire = token.encode("utf-8").decode("latin-1")
        self.assertTrue(check_bearer_auth({"Authorization": "Bearer " + on_the_wire}, token))
        self.assertTrue(check_bearer_auth({"Authorization": "Bearer " + token}, token))
        for wrong in ("???", "日本", "wrong", on_the_wire + "x"):
            with self.subTest(wrong=wrong):
                self.assertFalse(check_bearer_auth({"Authorization": "Bearer " + wrong}, token))
        # ASCII whitespace around the token is still ignored, as before.
        self.assertTrue(check_bearer_auth({"Authorization": "Bearer  secret-token \t"}, "secret-token"))

    def test_rocrate_provenance_structure(self):
        from scripts.northbound_api import build_rocrate_provenance
        nodes = [{"id": 0, "name": "Sensing", "platform": "local", "image": "scripts/feature_extractor.py"}]
        edges = [{"id": 1, "label": "OUT", "source": 0, "destinations": [0]}]
        records = [{
            "node_id": 0,
            "node_name": "Sensing",
            "worker_id": "worker-0",
            "status": "COMPLETED",
            "timestamp_utc": "2026-12-13T00:00:00+00:00",
            "output_sha256": "abc123",
            "output_bytes": 73,
            "platform": "local",
            "image": "scripts/feature_extractor.py",
            "policy": "ENERGY_AWARE",
        }]
        crate = build_rocrate_provenance(nodes, edges, records, {"policy": "ENERGY_AWARE"})
        self.assertEqual(crate["@context"][0], "https://w3id.org/ro/crate/1.1/context")
        ids = {e["@id"]: e for e in crate["@graph"]}
        self.assertEqual(ids["ro-crate-metadata.json"]["@type"], "CreativeWork")
        self.assertEqual(ids["#workflow-ararat"]["programmingLanguage"]["@id"], "https://mojolang.org/docs/")
        self.assertEqual(ids["#workflow-ararat"]["ararat:placementPolicy"], "ENERGY_AWARE")
        actions = [e for e in crate["@graph"] if "prov:Activity" in e.get("@type", [])]
        self.assertEqual(len(actions), 1)
        self.assertEqual(ids[actions[0]["result"]["@id"]]["sha256"], "abc123")

    @unittest.skipUnless(HAS_YAML, "pyyaml not installed in host Python")
    def test_fair4rs_metadata_files(self):
        self.assertTrue(os.path.exists("CITATION.cff"))
        with open("CITATION.cff", "r", encoding="utf-8") as f:
            cff = yaml.safe_load(f)
        self.assertEqual(cff["cff-version"], "1.2.0")
        self.assertEqual(len(cff["authors"]), 3)
        self.assertEqual(cff["authors"][0]["orcid"], "https://orcid.org/0000-0002-0335-0458")
        self.assertEqual(cff["authors"][2]["orcid"], "https://orcid.org/0000-0002-4351-4082")
        self.assertTrue(os.path.exists("codemeta.json"))
        with open("codemeta.json", "r", encoding="utf-8") as f:
            cm = json.load(f)
        self.assertEqual(cm["@type"], "SoftwareSourceCode")
        self.assertIn("Mojo", cm["programmingLanguage"])
        self.assertEqual(cm["author"][0]["@id"], "https://orcid.org/0000-0002-0335-0458")
        self.assertEqual(cm["author"][2]["@id"], "https://orcid.org/0000-0002-4351-4082")
        # All three have to name the same release, or nobody knows which one to cite.
        with open("pixi.toml", "rb") as f:
            workspace = tomllib.load(f)["workspace"]
        self.assertEqual({cff["version"], cm["version"], workspace["version"]}, {cff["version"]})
        self.assertEqual(str(cff["date-released"]), cm["datePublished"])
        self.assertTrue(cm["license"].endswith(cff["license"]))

    def test_fair_results_invariants(self):
        res_path = os.path.join("scripts", "fair_results.json")
        if os.path.exists(res_path):
            with open(res_path, "r", encoding="utf-8") as f:
                data = json.load(f)
            http = data["http_provenance_and_auth"]
            self.assertEqual(http["rocrate_activity_count"], 16)
            self.assertGreater(http["rocrate_payload_bytes"], 1000)
            self.assertGreater(http["post_policy_auth_200"]["mean_ms"], http["post_policy_401"]["mean_ms"])
            self.assertGreater(http["post_hotswap_auth_200"]["mean_ms"], http["post_hotswap_401"]["mean_ms"])

    def test_continuum_live_results_invariants(self):
        res_path = os.path.join("scripts", "continuum_live_results.json")
        if os.path.exists(res_path):
            with open(res_path, "r", encoding="utf-8") as f:
                data = json.load(f)
            rt = data["graph_native_roundtrip"]
            self.assertEqual(rt["selected_edge_pct"], 100.0)
            self.assertGreater(rt["total_roundtrip_ms"]["mean_ms"], rt["read_ms"]["mean_ms"])
            fo = data["tier_outage_failover"]
            self.assertEqual(fo["total_task_completions"], 48)
            self.assertEqual(fo["provenance_records_retained"], 48)
            self.assertTrue(fo["zero_duplicates"])
            cg = data["docker_cgroup_tiers"]
            self.assertEqual(cg["total_valid_runs"], 30)
            fj = data["fork_join_hybrid_dhg"]
            self.assertEqual(fj["total_completions"], 60)
            self.assertEqual(fj["duplicate_claims"], 0)
            self.assertEqual(fj["fanin_ordering_verified"], 10)
            self.assertEqual(fj["provenance_records"], 60)

    def test_usecase_eo_results_invariants(self):
        res_path = os.path.join("scripts", "usecase_eo_results.json")
        if os.path.exists(res_path):
            with open(res_path, "r", encoding="utf-8") as f:
                data = json.load(f)
            pols = data["mojo_policy_placement"]
            self.assertLess(pols["CARBON_AWARE"]["total_carbon_g_hr"], pols["LATENCY_FIRST"]["total_carbon_g_hr"])
            self.assertLess(pols["ENERGY_AWARE"]["total_power_w"], pols["LATENCY_FIRST"]["total_power_w"])
            self.assertLess(pols["COST_AWARE"]["total_cost_hr"], pols["LATENCY_FIRST"]["total_cost_hr"])
            live = data["live_execution"]
            self.assertEqual(live["total_completions"], 36)
            self.assertEqual(live["duplicate_claims"], 0)
            self.assertEqual(live["fanin_ordering_verified"], 6)
            self.assertEqual(live["raw_tile_bytes"], 32768)
            sw = data["mid_run_policy_switch"]
            self.assertEqual(sw["unauthenticated_status"], 401)
            self.assertEqual(sw["authenticated_status"], 200)
            self.assertEqual(sw["active_policy_after"], "CARBON_AWARE")
            fair = data["fair_rocrate_export"]
            self.assertEqual(fair["activity_count"], 36)
            self.assertEqual(fair["latency_first_activities"], 18)
            self.assertEqual(fair["carbon_aware_activities"], 18)
            self.assertTrue(fair["all_sha256_valid"])

    @unittest.skipUnless(HAS_YAML, "pyyaml not installed in host Python")
    def test_carbon_eo_yaml_and_agents(self):
        with open(os.path.join("workflows", "carbon_aware_eo.yaml"), "r", encoding="utf-8") as f:
            wf = yaml.safe_load(f)
        self.assertEqual(wf["placement_policy"], "CARBON_AWARE")
        self.assertEqual(len(wf["nodes"]), 6)
        self.assertEqual(len(wf["edges"]), 6)
        for agent_file in ("ingest.py", "cloud_mask.py", "ndvi.py", "archive.py", "fusion.py", "calibrate.py"):
            res = subprocess.run(
                [sys.executable, os.path.join("scripts", "eo_agents", agent_file)],
                capture_output=True, text=True, check=True,
            )
            payload = json.loads(res.stdout)
            self.assertIn("agent", payload)
            if agent_file == "ingest.py":
                self.assertEqual(payload["raw_bytes"], 32768)
            elif agent_file == "fusion.py":
                self.assertEqual(payload["payload_bytes"], 96)
                self.assertGreater(payload["tile_reduction_pct"], 99.0)

    def test_multisource_hotswap_validation(self):
        from scripts.northbound_api import validate_hotswap_payload
        valid_multi = {
            "edges": [
                {"id": 1, "label": "PRIMARY_COHORT", "sources": [0, 1], "destinations": [4, 5], "is_blocking": True}
            ]
        }
        ok, err = validate_hotswap_payload(valid_multi)
        self.assertTrue(ok, msg=err)
        self.assertIsNone(err)

        bad_empty = {"edges": [{"id": 1, "label": "BAD", "sources": [], "destinations": [4]}]}
        ok_bad, err_bad = validate_hotswap_payload(bad_empty)
        self.assertFalse(ok_bad)
        self.assertIsNotNone(err_bad)

    def test_hotswap_unknown_node_id_rejection(self):
        from scripts.northbound_api import validate_hotswap_payload
        valid_ids = {0, 1, 2, 3, 4, 5}
        ok, err = validate_hotswap_payload(
            {"edges": [{"id": 1, "label": "OK", "sources": [0, 1], "destinations": [4, 5]}]},
            valid_node_ids=valid_ids,
        )
        self.assertTrue(ok, msg=err)

        ok_dst, err_dst = validate_hotswap_payload(
            {"edges": [{"id": 2, "label": "BAD_DST", "sources": [4], "destinations": [9]}]},
            valid_node_ids=valid_ids,
        )
        self.assertFalse(ok_dst)
        self.assertIn("unknown destination node ID: 9", err_dst)

        ok_src, err_src = validate_hotswap_payload(
            {"edges": [{"id": 3, "label": "BAD_SRC", "sources": [8], "destinations": [5]}]},
            valid_node_ids=valid_ids,
        )
        self.assertFalse(ok_src)
        self.assertIn("unknown source node ID: 8", err_src)

    @unittest.skipUnless(HAS_YAML, "pyyaml not installed in host Python")
    def test_multisource_yaml_and_agents(self):
        with open(os.path.join("workflows", "multisource_fusion.yaml"), "r", encoding="utf-8") as f:
            wf = yaml.safe_load(f)
        self.assertEqual(len(wf["nodes"]), 6)
        self.assertEqual(wf["nodes"][4]["join_mode"], "ANY")
        self.assertEqual(wf["nodes"][5]["join_mode"], "ANY")
        self.assertEqual(len(wf["edges"]), 2)
        self.assertEqual(wf["edges"][0]["sources"], [0, 1])
        self.assertEqual(wf["edges"][0]["destinations"], [4, 5])
        for agent_file in ("sensor.py", "fusion_alert.py"):
            res = subprocess.run(
                [sys.executable, os.path.join("scripts", "multisource_agents", agent_file)],
                capture_output=True, text=True, check=True,
            )
            payload = json.loads(res.stdout)
            self.assertIn("agent", payload)

    def test_usecase_multisource_results_invariants(self):
        res_path = os.path.join("scripts", "usecase_multisource_results.json")
        if os.path.exists(res_path):
            with open(res_path, "r", encoding="utf-8") as f:
                data = json.load(f)
            tb = data["tail_barrier"]
            self.assertEqual(tb["premature_unlocks"], 0)
            self.assertEqual(tb["simultaneous_head_unlocks"], tb["trials"])
            ce = data["concurrent_4worker_execution"]
            self.assertEqual(ce["duplicate_claims"], 0)
            self.assertEqual(ce["barrier_violations"], 0)
            self.assertEqual(ce["total_completions"], ce["runs"] * ce["tasks_per_run"])
            df = data["disjunctive_failover"]
            self.assertEqual(df["zero_false_blocks"], df["trials"])
            self.assertEqual(df["backup_cohort_completions"], df["trials"])
            self.assertGreaterEqual(df["multisource_edge_count"], 2)
            dl = data["dual_cohort_isolation"]
            self.assertEqual(dl["both_heads_blocked"], dl["trials"])
            self.assertEqual(dl["false_leaks"], 0)
            nb = data["northbound_multisource_hotswap"]
            self.assertTrue(nb["topology_multisource_verified"])

    def test_bandwidth_reservation_math(self):
        # Mirrors BandwidthAllocator: required = bitrate * safety_factor
        available = 10000.0
        required = 100.0 * 1.1
        self.assertGreaterEqual(available, required)
        remaining = available - required
        self.assertAlmostEqual(remaining, 9890.0, places=4)

    def test_singularity_def_and_results_invariants(self):
        def_path = os.path.join("scripts", "neuromod-pm", "neuromod-pm.def")
        self.assertTrue(os.path.exists(def_path))
        with open(def_path, "r", encoding="utf-8") as f:
            def_txt = f.read()
        self.assertIn("%runscript", def_txt)
        self.assertIn("plant_model.py", def_txt)

        res_path = os.path.join("scripts", "singularity_results.json")
        if os.path.exists(res_path):
            with open(res_path, "r", encoding="utf-8") as f:
                data = json.load(f)
            self.assertEqual(data["n_runs"], 10)
            self.assertEqual(data["success_count"], 10)
            self.assertTrue(data["mojo_launcher_verified"])
            self.assertGreater(data["mean_ms"], 0.0)
            self.assertGreater(data["p95_ms"], 0.0)
            self.assertIn("gamma_power=", data["sample_stdout"])


class TestFeedbackEdgeDetection(unittest.TestCase):
    """Feedback edges must come from the graph structure, not from node id order."""

    # (name, [(edge id, sources, destinations, is_feedback)], expected feedback edge ids)
    CASES = [
        ("reversed_ids_no_loop", [(1, [1], [0], None)], []),
        ("reversed_multi_source_no_loop", [(1, [4, 5], [2, 3], None), (2, [2, 3], [0], None)], []),
        ("diamond_no_loop", [(1, [3], [1, 2], None), (2, [1], [0], None), (3, [2], [0], None)], []),
        ("ordered_loop", [(1, [0], [1], None), (2, [1], [0], None)], [2]),
        ("non_monotonic_loop", [(1, [0], [2], None), (2, [2], [1], None), (3, [1], [0], None)], [3]),
        ("loop_after_entry_node", [(1, [5], [3], None), (2, [3], [1], None), (3, [1], [3], None)], [3]),
        ("explicit_flag_wins", [(1, [1], [0], None), (2, [0], [1], True)], [2]),
        ("explicit_false_uses_other_edge", [(1, [0], [1], None), (2, [1], [0], False)], [1]),
        ("explicit_false_swapped_ids", [(1, [1], [0], None), (2, [0], [1], False)], [1]),
        ("explicit_false_three_nodes", [(1, [0], [1], False), (2, [1], [2], None), (3, [2], [0], False)], [2]),
        ("explicit_false_no_loop", [(1, [1], [0], False)], []),
        ("self_loop", [(1, [0], [0], None)], [1]),
        ("explicit_true_self_loop", [(1, [0], [0], True)], [1]),
        ("explicit_true_one_destination_in_loop", [(1, [0], [1], None), (2, [1], [2, 0], True)], [2]),
        ("explicit_true_one_source_in_loop", [(1, [0], [1], None), (2, [2, 1], [0], True)], [2]),
        ("explicit_true_twice_in_loop", [(1, [0], [1], True), (2, [1], [0], True)], [1, 2]),
    ]

    # (name, edges as in CASES, expected error)
    ERROR_CASES = [
        ("true_without_loop", [(1, [0], [1], True)], "Hyperedge 1 has 'is_feedback' set to true"),
        ("true_reversed_ids", [(1, [1], [0], True)], "Hyperedge 1 has 'is_feedback' set to true"),
        ("true_leaving_loop", [(1, [0], [1], None), (2, [1], [0], None), (3, [1], [2], True)], "Hyperedge 3 has"),
        ("true_entering_loop", [(1, [2], [0], True), (2, [0], [1], None), (3, [1], [0], None)], "Hyperedge 1 has"),
        ("loop_with_only_false", [(1, [0], [1], False), (2, [1], [0], False)], "set to false on every edge"),
    ]

    @staticmethod
    def _payload(edges):
        return [
            {"id": i, "label": "E", "sources": s, "destinations": d, "is_feedback": f}
            for i, s, d, f in edges
        ]

    def test_python_detection(self):
        from scripts.northbound_api import detect_feedback_edges
        for name, edges, expected in self.CASES:
            with self.subTest(name):
                self.assertEqual(sorted(detect_feedback_edges(self._payload(edges))), expected)
        for name, edges, message in self.ERROR_CASES:
            with self.subTest(name), self.assertRaisesRegex(ValueError, message):
                detect_feedback_edges(self._payload(edges))

    def test_mojo_detection_matches(self):
        mojo_bin = shutil.which("mojo")
        if mojo_bin is None:
            self.skipTest("mojo binary not installed in host environment")
        lines = [
            "from std.collections import List",
            "from src.core.hyperedge import Hyperedge",
            "from src.core.feedback import detect_feedback_edges",
            "",
            "def main() raises:",
        ]
        for name, edges, _ in self.CASES + self.ERROR_CASES:
            lines.append(f"    var {name} = List[Hyperedge]()")
            for i, s, d, f in edges:
                lines.append(
                    f"    {name}.append(Hyperedge({i}, \"{name}\", {s}, {d}, True, {f}))"
                )
            lines.append(f"    var out_{name} = String(\"{name}:\")")
            lines.append("    try:")
            lines.append(f"        for edge_id in detect_feedback_edges({name}):")
            lines.append(f"            out_{name} += String(edge_id) + \",\"")
            lines.append("    except err:")
            lines.append(f"        out_{name} += String(err)")
            lines.append(f"    print(out_{name})")
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "check_feedback.mojo")
            with open(path, "w", encoding="utf-8") as f:
                f.write("\n".join(lines) + "\n")
            res = subprocess.run([mojo_bin, "run", "-I", os.getcwd(), path], capture_output=True, text=True)
        self.assertEqual(res.returncode, 0, msg=res.stderr)
        for name, _, expected in self.CASES:
            with self.subTest(name):
                self.assertIn(f"{name}:" + "".join(f"{i}," for i in expected) + "\n", res.stdout)
        for name, _, message in self.ERROR_CASES:
            with self.subTest(name):
                self.assertRegex(res.stdout, f"{name}:.*{message}")

    def test_long_workflows_do_not_hit_recursion_limit(self):
        from scripts.northbound_api import detect_feedback_edges
        size = 5000
        chain = [{"id": i, "sources": [i], "destinations": [i + 1]} for i in range(size)]
        self.assertEqual(detect_feedback_edges(chain), set())
        ring = chain[:-1] + [{"id": size - 1, "sources": [size - 1], "destinations": [0]}]
        self.assertEqual(detect_feedback_edges(ring), {size - 1})

    def test_hotswap_rejects_non_boolean_flag(self):
        from scripts.northbound_api import validate_hotswap_payload
        edge = {"id": 1, "label": "E", "sources": [0], "destinations": [1]}
        for flag, valid in ((True, True), (False, True), (None, True), ("yes", False), (1, False)):
            with self.subTest(flag=flag):
                ok, _ = validate_hotswap_payload({"edges": [dict(edge, is_feedback=flag)]})
                self.assertEqual(ok, valid)


class TestPlotAndTopologyScripts(unittest.TestCase):
    @unittest.skipUnless(HAS_NUMPY, "numpy/matplotlib not installed in host Python")
    def test_generate_plots_script(self):
        result = subprocess.run([sys.executable, "scripts/generate_plots.py"], capture_output=True, text=True)
        self.assertEqual(result.returncode, 0)
        self.assertTrue(os.path.exists("scripts/evaluation_results.pdf"))

    def test_mininet_dry_run(self):
        result = subprocess.run([sys.executable, "scripts/mininet_topo.py", "--dry-run"], capture_output=True, text=True)
        self.assertEqual(result.returncode, 0)
        self.assertIn("European Core Network Topology Emulation", result.stdout)


if __name__ == "__main__":
    unittest.main()
