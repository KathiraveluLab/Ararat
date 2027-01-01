"""Live hot-swap tests. Set ARARAT_HOTSWAP_TEST_URI to an empty, disposable Neo4j."""

from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory
import time
import unittest
from unittest.mock import patch

from scripts.northbound_api import apply_hotswap_neo4j


MOJO_TEST_DRIVER = """\
from std import sys
from src.controller.neo4j_orchestrator import Neo4jOrchestrator

def main() raises:
    var args = sys.argv()
    var orchestrator = Neo4jOrchestrator(args[1], "neo4j", "")
    try:
        if args[2] == "claim" or args[2] == "complete":
            var session = orchestrator.driver.session()
            try:
                if args[2] == "complete":
                    if not orchestrator._mark_node_completed(session, 1, "live-test-claim"):
                        raise Error("Expected the seeded claim to complete")
                else:
                    var record = orchestrator.claim_next_ready_node(session, "hotswap-test")
                    if record is None:
                        print("CLAIM none")
                    else:
                        print("CLAIM", String(record["id"]))
            finally:
                session.close()
        else:
            orchestrator.hot_swap_from_yaml(args[2])
    finally:
        orchestrator.close()
"""


@unittest.skipUnless(os.environ.get("ARARAT_HOTSWAP_TEST_URI"), "requires an empty Neo4j instance")
class TestLiveHotSwap(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from neo4j import GraphDatabase

        cls.uri = os.environ["ARARAT_HOTSWAP_TEST_URI"]
        cls.driver = GraphDatabase.driver(cls.uri, warn_notification_severity=None)
        cls.addClassCleanup(cls.driver.close)
        with cls.driver.session() as session:
            if session.run("MATCH (n) RETURN n LIMIT 1").single() is not None:
                raise RuntimeError("ARARAT_HOTSWAP_TEST_URI must point to an empty, disposable database")
        scratch = TemporaryDirectory()
        cls.addClassCleanup(scratch.cleanup)
        cls.scratch = Path(scratch.name)
        source = cls.scratch / "hotswap_test.mojo"
        source.write_text(MOJO_TEST_DRIVER, encoding="utf-8")
        cls.executable = cls.scratch / "hotswap_test"
        subprocess.run(
            ["mojo", "build", "-I", str(Path.cwd()), str(source), "-o", str(cls.executable)],
            check=True, timeout=120,
        )

    def seed(self, statuses, edges=()):
        with self.driver.session() as session:
            session.run("MATCH (n) DETACH DELETE n").consume()
            for node_id, status in enumerate(statuses):
                session.run(
                    "CREATE (:ServiceNode {id: $id, name: toString($id), status: $status, join_mode: 'ALL'})",
                    id=node_id, status=status,
                ).consume()
        if edges:
            apply_hotswap_neo4j(self.driver, edges)

    def tearDown(self):
        with self.driver.session() as session:
            session.run("MATCH (n) DETACH DELETE n").consume()

    @staticmethod
    def edge(edge_id, sources, *destinations, **fields):
        return dict(id=edge_id, label=f"E{edge_id}", sources=sources, destinations=list(destinations), **fields)

    def mojo(self, operation):
        result = subprocess.run(
            [str(self.executable), self.uri, str(operation)],
            check=True, capture_output=True, text=True, timeout=25,
        )
        return result.stdout

    def swap(self, backend, edges):
        if backend == "python":
            apply_hotswap_neo4j(self.driver, edges)
        else:
            # JSON is valid YAML. The Mojo entry point reads only the edges here.
            path = self.scratch / "replacement.yaml"
            path.write_text(json.dumps({"edges": edges}), encoding="utf-8")
            self.mojo(path)

    def edge_states(self):
        with self.driver.session() as session:
            return {
                row["id"]: (row["status"], row["ack"])
                for row in session.run("MATCH (e:Hyperedge) RETURN e.id AS id, e.status AS status, e.ack_status AS ack")
            }

    def wait_for_blocked_query(self, marker, job):
        deadline = time.monotonic() + 12
        with self.driver.session() as session:
            while time.monotonic() < deadline:
                if job.done():
                    job.result()
                    self.fail("Operation completed before waiting for the node lock")
                rows = session.run(
                    "SHOW TRANSACTIONS YIELD currentQuery, status "
                    "WHERE currentQuery CONTAINS $marker AND status STARTS WITH 'Blocked' "
                    "RETURN status",
                    marker=marker,
                ).data()
                if rows:
                    return
                time.sleep(0.05)
        self.fail(f"No transaction waited on {marker}")

    def test_unchanged_and_rerouted_edges_become_claimable(self):
        original = self.edge(10, [0], 1)
        for backend in ("python", "mojo"):
            for destination in (1, 2):
                with self.subTest(backend=backend, destination=destination):
                    # The other node is already complete so the claim can only pick the target.
                    statuses = ["COMPLETED", "COMPLETED", "COMPLETED"]
                    statuses[destination] = "PENDING"
                    self.seed(statuses, [original])
                    self.swap(backend, [self.edge(10, [0], destination)])
                    self.assertEqual(self.edge_states(), {10: ("ACTIVE", "CONFIRMED")})
                    self.assertIn(f"CLAIM {destination}", self.mojo("claim"))

    def test_multiple_sources_acknowledgements_and_feedback(self):
        edges = [
            self.edge(10, [1, 0], 7, 8, is_blocking=0),
            self.edge(11, [0, 2], 7),
            self.edge(12, [0, 3], 7),
            self.edge(13, [0, 4], 7),
            self.edge(14, [0, 5], 7),
            self.edge(15, [0, 6], 7),
            self.edge(16, [7], 8, is_feedback=False),
            self.edge(17, [8], 7, is_feedback=True),
        ]
        for backend in ("python", "mojo"):
            with self.subTest(backend=backend):
                self.seed(["COMPLETED", "COMPLETED", "RUNNING", "PENDING", "FAILED", "BLOCKED", None,
                           "PENDING", "PENDING"])
                self.swap(backend, edges)
                expected = dict.fromkeys(range(11, 17), ("IDLE", "NONE"))
                expected.update({10: ("ACTIVE", "ASYNC_EMITTED"), 17: ("ACTIVE", "NONE")})
                self.assertEqual(self.edge_states(), expected)
                with self.driver.session() as session:
                    overrides = session.run(
                        "MATCH (e:Hyperedge) WHERE e.is_feedback_override IS NOT NULL "
                        "RETURN e.id AS id, e.is_feedback_override AS value ORDER BY id"
                    ).data()
                self.assertEqual(overrides, [{"id": 16, "value": False}, {"id": 17, "value": True}])

    def test_waits_for_source_completion_before_reconciling(self):
        edge = self.edge(10, [1, 0], 2)
        for backend in ("python", "mojo"):
            with self.subTest(backend=backend):
                self.seed(["COMPLETED", "RUNNING", "PENDING"], [edge])
                with ThreadPoolExecutor(max_workers=1) as pool, self.driver.session() as session:
                    with session.begin_transaction() as worker:
                        worker.run("MATCH (n:ServiceNode {id: 1}) SET n.status = 'COMPLETED'").consume()
                        job = pool.submit(self.swap, backend, [edge])
                        self.wait_for_blocked_query("_hotswap_lock", job)
                        worker.commit()
                    job.result(timeout=20)
                self.assertEqual(self.edge_states(), {10: ("ACTIVE", "CONFIRMED")})
                self.assertIn("CLAIM 2", self.mojo("claim"))

    def test_reload_while_swap_waits_preserves_reloaded_edges_with_reused_node_ids(self):
        edge = self.edge(10, [0], 1)
        for backend, error in (("python", ValueError), ("mojo", subprocess.CalledProcessError)):
            with self.subTest(backend=backend):
                self.seed(["PENDING", "PENDING"], [edge])
                with ThreadPoolExecutor(max_workers=1) as pool, self.driver.session() as session:
                    with session.begin_transaction() as reload:
                        reload.run("MATCH (n:ServiceNode) WITH n ORDER BY n.id "
                                   "SET n._load_lock = true REMOVE n._load_lock").consume()
                        reload.run("MATCH (n:ServiceNode) DETACH DELETE n").consume()
                        reload.run("MATCH (e:Hyperedge) DETACH DELETE e").consume()
                        reload.run(
                            "CREATE (a:ServiceNode {id: 0}), (b:ServiceNode {id: 1}), "
                            "(a)-[:OUTFLOW]->(:Hyperedge {id: 20, status: 'IDLE', ack_status: 'NONE'})-[:INFLOW]->(b)"
                        ).consume()
                        job = pool.submit(self.swap, backend, [edge])
                        self.wait_for_blocked_query("_hotswap_lock", job)
                        reload.commit()
                    with self.assertRaises(error) as rejected:
                        job.result(timeout=20)
                    failure = rejected.exception
                    message = failure.stdout + failure.stderr if isinstance(failure, subprocess.CalledProcessError) else str(failure)
                    self.assertIn("The workflow changed during the hot-swap", message)
                self.assertEqual(self.edge_states(), {20: ("IDLE", "NONE")})

    def swap_with_blocked_worker(self, edges, operation, worker_query):
        from neo4j import Transaction

        run = Transaction.run
        with ThreadPoolExecutor(max_workers=1) as pool:
            job = None

            def run_with_worker(tx, query, *args, **kwargs):
                nonlocal job
                if query.startswith("MATCH (e:Hyperedge {status: 'IDLE'})"):
                    job = pool.submit(self.mojo, operation)
                    self.wait_for_blocked_query(worker_query, job)
                return run(tx, query, *args, **kwargs)

            with patch.object(Transaction, "run", run_with_worker):
                self.swap("python", edges)
            self.assertIsNotNone(job, "The readiness query never ran inside the swap")
            return job.result(timeout=20)

    def test_worker_completes_against_the_new_edge_after_swap_commits(self):
        self.seed(["COMPLETED", "RUNNING", "PENDING", None], [self.edge(10, [0], 2)])
        with self.driver.session() as session:
            session.run(
                "MATCH (n:ServiceNode {id: 1}) SET n.claimed_by = 'test-worker', "
                "n.claim_token = 'live-test-claim', n.claim_expires_ms = timestamp() + 60000"
            ).consume()
        edges = [self.edge(11, [1, 0], 2), self.edge(12, [1, 3], 0)]
        self.swap_with_blocked_worker(edges, "complete", "_lease_lock")
        self.assertEqual(self.edge_states(), {11: ("ACTIVE", "CONFIRMED"), 12: ("IDLE", "NONE")})
        self.assertIn("CLAIM 2", self.mojo("claim"))

    def test_worker_can_finish_while_the_last_edge_is_removed(self):
        self.seed(["COMPLETED", "RUNNING", "PENDING"], [self.edge(10, [1], 2)])
        with self.driver.session() as session:
            session.run(
                "MATCH (n:ServiceNode {id: 1}) SET n.claimed_by = 'test-worker', "
                "n.claim_token = 'live-test-claim', n.claim_expires_ms = timestamp() + 60000"
            ).consume()

        self.swap_with_blocked_worker([], "complete", "_lease_lock")

        self.assertEqual(self.edge_states(), {})
        with self.driver.session() as session:
            records = session.run(
                "MATCH (n:ServiceNode {id: 1})-[:EXECUTED]->(r:ExecutionRecord) "
                "RETURN n.status AS node_status, r.status AS record_status"
            ).data()
        self.assertEqual(records, [{"node_status": "COMPLETED", "record_status": "COMPLETED"}])
        self.assertIn("CLAIM 2", self.mojo("claim"))

    def test_removing_last_edge_makes_waiting_node_claimable(self):
        for mode in ("ALL", "ANY"):
            with self.subTest(mode=mode):
                self.seed(["RUNNING", "PENDING"], [self.edge(10, [0], 1)])
                with self.driver.session() as session:
                    session.run("MATCH (n:ServiceNode {id: 1}) SET n.join_mode = $mode", mode=mode).consume()
                self.assertIn("CLAIM none", self.mojo("claim"))

                self.swap("python", [])

                self.assertEqual(self.edge_states(), {})
                self.assertIn("CLAIM 1", self.mojo("claim"))

    def test_claim_rechecks_readiness_after_reroute(self):
        self.seed(["COMPLETED", "RUNNING", "PENDING"], [self.edge(10, [0], 2)])
        output = self.swap_with_blocked_worker([self.edge(11, [1], 2)], "claim", "_claim_lock")
        self.assertIn("CLAIM none", output)
        self.assertEqual(self.edge_states(), {11: ("IDLE", "NONE")})

    def test_swap_keeps_a_loop_reading_only_for_the_same_routing_and_goal(self):
        forward = self.edge(10, [0], 1, 2)
        goal = {"node": 1, "field": "x", "at_least": 0, "settles_within": 1}
        feedback = self.edge(20, [1, 2], 0, is_feedback=True, until=goal, max_rounds=5)
        equivalent = dict(feedback, sources=[2, 1], label="Renamed", max_rounds=7,
                          until={"settles_within": 1.0, "at_least": 0, "field": "x", "node": 1})
        cases = (
            ("reordered endpoints and goal keys", [equivalent, dict(forward, destinations=[2, 1])], "0"),
            ("new producer", [forward, dict(feedback, until=dict(goal, node=2))], ""),
            ("new field", [forward, dict(feedback, until=dict(goal, field="y"))], ""),
            ("new threshold", [forward, dict(feedback, until=dict(goal, settles_within=2))], ""),
            ("removed goal", [forward, {key: value for key, value in feedback.items() if key != "until"}], ""),
            ("rerouted input", [dict(forward, destinations=[1]), feedback], ""),
        )
        for backend in ("python", "mojo"):
            for case, replacement, expected in cases:
                with self.subTest(backend=backend, case=case):
                    self.seed(["PENDING"] * 3)
                    self.driver.execute_query(
                        "MATCH (n:ServiceNode) WHERE n.id IN [1, 2] SET n.json_fields = $fields",
                        fields=json.dumps({"x": "number", "y": "number"}),
                    )
                    self.swap("python", [forward, feedback])
                    self.driver.execute_query(
                        "MATCH (e:Hyperedge {id: 20}) SET e.rounds = 1, e.last_value = '0'",
                    )
                    self.swap(backend, replacement)
                    state = self.driver.execute_query(
                        "MATCH (e:Hyperedge {id: 20}) RETURN e.rounds AS rounds, e.last_value AS value"
                    ).records[0]
                    self.assertEqual(dict(state), {"rounds": 1, "value": expected})

    def test_invalid_replacement_preserves_existing_graph(self):
        for backend, error in (("python", ValueError), ("mojo", subprocess.CalledProcessError)):
            with self.subTest(backend=backend):
                self.seed(["COMPLETED", "PENDING"], [self.edge(10, [0], 1)])
                with self.assertRaises(error):
                    self.swap(backend, [self.edge(11, [0], 999)])
                self.assertEqual(self.edge_states(), {10: ("ACTIVE", "CONFIRMED")})
                self.assertIn("CLAIM 1", self.mojo("claim"))

    def test_reconciled_edges_respect_all_and_any_joins(self):
        edges = [self.edge(10, [0], 2), self.edge(11, [1], 2)]
        for mode, expected in (("ALL", "none"), ("ANY", "2")):
            with self.subTest(mode=mode):
                self.seed(["COMPLETED", "RUNNING", "PENDING"])
                with self.driver.session() as session:
                    session.run("MATCH (n:ServiceNode {id: 2}) SET n.join_mode = $mode", mode=mode).consume()
                self.swap("python", edges)
                self.assertIn(f"CLAIM {expected}", self.mojo("claim"))

    def test_database_error_rolls_back_replacement(self):
        from neo4j.exceptions import ConstraintError

        def drop_constraint():
            with self.driver.session() as session:
                session.run("DROP CONSTRAINT hotswap_test_label IF EXISTS").consume()

        self.addCleanup(drop_constraint)
        with self.driver.session() as session:
            session.run("CREATE CONSTRAINT hotswap_test_label FOR (e:Hyperedge) REQUIRE e.label IS UNIQUE").consume()
        duplicate_labels = [dict(self.edge(edge_id, [0], 1), label="duplicate") for edge_id in (11, 12)]
        for backend, error in (("python", ConstraintError), ("mojo", subprocess.CalledProcessError)):
            with self.subTest(backend=backend):
                self.seed(["COMPLETED", "PENDING"], [self.edge(10, [0], 1)])
                with self.assertRaises(error):
                    self.swap(backend, duplicate_labels)
                self.assertEqual(self.edge_states(), {10: ("ACTIVE", "CONFIRMED")})
                self.assertIn("CLAIM 1", self.mojo("claim"))
