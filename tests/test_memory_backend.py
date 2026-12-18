#!/usr/bin/env python3
"""
The in-memory backend (main.mojo --backend memory) must run a workflow in the order its
hyperedges define, as the Neo4j backend does: a hyperedge activates once all its sources
have completed, an ALL node waits for every incoming hyperedge and an ANY node for one, and
nodes downstream of a failure do not run.
"""

import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from urllib.parse import urlparse

try:
    import yaml
    HAS_YAML = True
except ImportError:
    HAS_YAML = False

REPO = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
NEO4J_URI = os.getenv("ARARAT_ORCHESTRATOR_TEST_URI")

# Appends its own name to $RUNLOG, so the test sees which agents ran and in what order.
# An agent whose name starts with "bad" exits with an error.
AGENT = """\
import os, sys
name = os.path.splitext(os.path.basename(__file__))[0]
with open(os.environ["RUNLOG"], "a") as f:
    f.write(name + "\\n")
sys.exit(1 if name.startswith("bad") else 0)
"""


@unittest.skipUnless(HAS_YAML, "pyyaml not installed in host Python")
class TestMemoryBackendFollowsTheGraph(unittest.TestCase):
    def setUp(self):
        self.mojo = shutil.which("mojo")
        if self.mojo is None:
            self.skipTest("mojo binary not installed in host environment")
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.runlog = os.path.join(self.tmp.name, "runlog")

    def node(self, node_id, agent, join_mode="ALL"):
        path = os.path.join(self.tmp.name, agent + ".py")
        with open(path, "w", encoding="utf-8") as f:
            f.write(AGENT)
        return {"id": node_id, "name": agent, "platform": "local", "image": path, "join_mode": join_mode}

    def run_workflow(self, nodes, edges, iterations=1, backend="memory", env=None):
        """Runs the workflow on a backend. Returns (exit code, output, agents in run order)."""
        path = os.path.join(self.tmp.name, "wf.yaml")
        with open(path, "w", encoding="utf-8") as f:
            yaml.safe_dump({"workflow_name": "Memory Backend Order", "nodes": nodes, "edges": edges}, f)
        if os.path.exists(self.runlog):
            os.remove(self.runlog)
        res = subprocess.run(
            [self.mojo, "main.mojo", path, "--iterations", str(iterations), "--backend", backend],
            capture_output=True, text=True, cwd=REPO, env=dict(os.environ, RUNLOG=self.runlog, **(env or {})),
        )
        ran = []
        if os.path.exists(self.runlog):
            with open(self.runlog, encoding="utf-8") as f:
                # The launcher retries a failing agent three times; one entry per execution is enough here.
                for name in f.read().split():
                    if not ran or ran[-1] != name or not name.startswith("bad"):
                        ran.append(name)
        return res.returncode, (res.stdout or "") + (res.stderr or ""), ran

    def test_producer_runs_before_a_consumer_listed_first(self):
        nodes = [self.node(1, "consumer"), self.node(0, "producer")]
        edges = [{"id": 1, "label": "DATA", "source": 0, "destinations": [1]}]
        rc, out, ran = self.run_workflow(nodes, edges)
        self.assertEqual(rc, 0, msg=out)
        self.assertEqual(ran, ["producer", "consumer"])

    def test_thin_edge_still_orders_its_endpoints(self):
        # A non-blocking edge changes how the destination is signalled, not when it may run.
        nodes = [self.node(1, "logger"), self.node(0, "sensor")]
        edges = [{"id": 1, "label": "TELEMETRY", "source": 0, "destinations": [1], "is_blocking": 0}]
        rc, out, ran = self.run_workflow(nodes, edges)
        self.assertEqual(rc, 0, msg=out)
        self.assertEqual(ran, ["sensor", "logger"])

    def test_failed_producer_blocks_its_consumer(self):
        nodes = [self.node(0, "bad_producer"), self.node(1, "consumer")]
        edges = [{"id": 1, "label": "DATA", "source": 0, "destinations": [1]}]
        rc, out, ran = self.run_workflow(nodes, edges)
        self.assertNotEqual(rc, 0, msg=out)
        self.assertEqual(ran, ["bad_producer"])
        self.assertIn("Blocked downstream Node consumer (ID: 1)", out)
        self.assertIn("Node 0 (bad_producer) failed in iteration 1", out)

    def test_block_reaches_every_node_downstream(self):
        nodes = [self.node(0, "bad_source"), self.node(1, "middle"), self.node(2, "sink"), self.node(3, "other")]
        edges = [
            {"id": 1, "label": "A", "source": 0, "destinations": [1]},
            {"id": 2, "label": "B", "source": 1, "destinations": [2]},
        ]
        rc, out, ran = self.run_workflow(nodes, edges)
        self.assertNotEqual(rc, 0, msg=out)
        self.assertEqual(ran, ["bad_source", "other"])
        self.assertIn("Blocked downstream Node middle (ID: 1)", out)
        self.assertIn("Blocked downstream Node sink (ID: 2)", out)

    def test_multi_source_edge_waits_for_all_its_sources(self):
        nodes = [self.node(2, "joiner"), self.node(0, "source_a"), self.node(1, "source_b")]
        edges = [{"id": 1, "label": "FUSE", "sources": [0, 1], "destinations": [2]}]
        rc, out, ran = self.run_workflow(nodes, edges)
        self.assertEqual(rc, 0, msg=out)
        self.assertEqual(ran, ["source_a", "source_b", "joiner"])

    def test_all_join_does_not_run_when_a_source_fails(self):
        nodes = [self.node(0, "source_a"), self.node(1, "bad_source_b"), self.node(2, "joiner")]
        edges = [{"id": 1, "label": "FUSE", "sources": [0, 1], "destinations": [2]}]
        rc, out, ran = self.run_workflow(nodes, edges)
        self.assertNotEqual(rc, 0, msg=out)
        self.assertEqual(ran, ["source_a", "bad_source_b"])
        self.assertIn("Blocked downstream Node joiner (ID: 2)", out)

    def test_all_join_waits_for_every_incoming_edge(self):
        nodes = [self.node(2, "joiner"), self.node(0, "left"), self.node(1, "right")]
        edges = [
            {"id": 1, "label": "L", "source": 0, "destinations": [2]},
            {"id": 2, "label": "R", "source": 1, "destinations": [2]},
        ]
        rc, out, ran = self.run_workflow(nodes, edges)
        self.assertEqual(rc, 0, msg=out)
        self.assertEqual(ran, ["left", "right", "joiner"])

    def test_any_join_fails_over_to_the_backup_cohort(self):
        # The cohort failover of workflows/multisource_fusion.yaml: one primary sensor fails,
        # the backup cohort completes, and the ANY node runs once on it.
        nodes = [
            self.node(4, "fusion", join_mode="ANY"),
            self.node(0, "primary_a"), self.node(1, "bad_primary_b"),
            self.node(2, "backup_a"), self.node(3, "backup_b"),
        ]
        edges = [
            {"id": 1, "label": "PRIMARY", "sources": [0, 1], "destinations": [4]},
            {"id": 2, "label": "BACKUP", "sources": [2, 3], "destinations": [4]},
        ]
        rc, out, ran = self.run_workflow(nodes, edges)
        self.assertNotEqual(rc, 0, msg=out)  # the failed primary sensor is still reported
        self.assertEqual(ran, ["primary_a", "bad_primary_b", "backup_a", "backup_b", "fusion"])

    def test_any_join_does_not_run_when_every_cohort_fails(self):
        nodes = [self.node(0, "bad_primary"), self.node(1, "bad_backup"), self.node(2, "fusion", join_mode="ANY")]
        edges = [
            {"id": 1, "label": "PRIMARY", "source": 0, "destinations": [2]},
            {"id": 2, "label": "BACKUP", "source": 1, "destinations": [2]},
        ]
        rc, out, ran = self.run_workflow(nodes, edges)
        self.assertNotEqual(rc, 0, msg=out)
        self.assertNotIn("fusion", ran)
        self.assertIn("Blocked downstream Node fusion (ID: 2)", out)

    def test_loop_runs_in_order_once_per_pass(self):
        # 0 -> 1 -> 2 -> 0: the edge back to node 0 closes the loop and carries each pass into the next.
        nodes = [self.node(2, "stimulator"), self.node(1, "controller"), self.node(0, "plant")]
        edges = [
            {"id": 1, "label": "RECORDING", "source": 0, "destinations": [1]},
            {"id": 2, "label": "COMMAND", "source": 1, "destinations": [2]},
            {"id": 3, "label": "FEEDBACK", "source": 2, "destinations": [0]},
        ]
        rc, out, ran = self.run_workflow(nodes, edges, iterations=2)
        self.assertEqual(rc, 0, msg=out)
        self.assertEqual(ran, ["plant", "controller", "stimulator"] * 2)

    def test_nodes_ready_together_run_in_listed_order(self):
        # Both branches become ready when the source completes; the one listed first runs first.
        nodes = [
            self.node(3, "sink"), self.node(2, "branch_b"), self.node(1, "branch_a"), self.node(0, "source"),
        ]
        edges = [
            {"id": 1, "label": "SPLIT", "source": 0, "destinations": [1, 2]},
            {"id": 2, "label": "A", "source": 1, "destinations": [3]},
            {"id": 3, "label": "B", "source": 2, "destinations": [3]},
        ]
        rc, out, ran = self.run_workflow(nodes, edges)
        self.assertEqual(rc, 0, msg=out)
        self.assertEqual(ran, ["source", "branch_b", "branch_a", "sink"])

    def test_nodes_without_edges_still_run_in_listed_order(self):
        nodes = [self.node(1, "second"), self.node(0, "first")]
        rc, out, ran = self.run_workflow(nodes, [])
        self.assertEqual(rc, 0, msg=out)
        self.assertEqual(ran, ["second", "first"])


@unittest.skipUnless(HAS_YAML and NEO4J_URI, "no disposable Neo4j configured for orchestration tests")
class TestNeo4jBackendAgrees(TestMemoryBackendFollowsTheGraph):
    """
    Runs every workflow above on both backends. Set ARARAT_ORCHESTRATOR_TEST_URI and
    ARARAT_ORCHESTRATOR_TEST_PASSWORD (and optionally ARARAT_ORCHESTRATOR_TEST_USER) for an
    empty, disposable loopback Neo4j instance: the neo4j backend replaces the graph it holds.
    """

    @classmethod
    def setUpClass(cls):
        from neo4j import GraphDatabase

        endpoint = urlparse(NEO4J_URI)
        if endpoint.scheme != "bolt" or endpoint.hostname not in ("127.0.0.1", "::1", "localhost"):
            raise ValueError("the backend parity tests require a disposable loopback Bolt endpoint")
        user = os.getenv("ARARAT_ORCHESTRATOR_TEST_USER", "neo4j")
        password = os.environ["ARARAT_ORCHESTRATOR_TEST_PASSWORD"]
        cls.neo4j_env = {"NEO4J_URI": NEO4J_URI, "NEO4J_USER": user, "NEO4J_PASSWORD": password}
        driver = GraphDatabase.driver(NEO4J_URI, auth=(user, password))
        cls.addClassCleanup(driver.close)
        with driver.session() as session:
            if session.run("MATCH (n) RETURN count(n) AS count").single()["count"] != 0:
                raise RuntimeError("the backend parity tests require an empty, disposable database")
        cls.addClassCleanup(lambda: driver.session().run("MATCH (n) DETACH DELETE n").consume())

    def run_workflow(self, nodes, edges, iterations=1):
        memory = super().run_workflow(nodes, edges, iterations)
        # --iterations counts passes on the memory backend and claimed nodes on neo4j.
        neo4j = super().run_workflow(nodes, edges, iterations * len(nodes), backend="neo4j", env=self.neo4j_env)
        self.assertEqual(memory[0] == 0, neo4j[0] == 0, msg=neo4j[1])
        # Neo4j claims ready nodes in no set order, so compare which agents ran, not when.
        self.assertEqual(sorted(memory[2]), sorted(neo4j[2]), msg=neo4j[1])
        return memory

    # main.mojo stops claiming on the neo4j backend once a node fails, because
    # run_orchestration_loop returns False both for a failed node and for nothing left
    # to claim. Whether a node that does not depend on the failed one runs there depends
    # on which ready node Neo4j claims first, so these workflows cannot be compared yet.
    STOPS_AT_FAILURE = "the neo4j CLI stops claiming after the first failed node"

    @unittest.skip(STOPS_AT_FAILURE)
    def test_block_reaches_every_node_downstream(self):
        pass

    @unittest.skip(STOPS_AT_FAILURE)
    def test_all_join_does_not_run_when_a_source_fails(self):
        pass

    @unittest.skip(STOPS_AT_FAILURE)
    def test_any_join_fails_over_to_the_backup_cohort(self):
        pass

    @unittest.skip(STOPS_AT_FAILURE)
    def test_any_join_does_not_run_when_every_cohort_fails(self):
        pass

if __name__ == "__main__":
    unittest.main()
