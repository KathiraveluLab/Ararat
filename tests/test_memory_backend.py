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

    def run_workflow(self, nodes, edges, iterations=1, backend="memory", env=None, options=()):
        """Runs the workflow on a backend. Returns (exit code, output, agents in run order)."""
        path = os.path.join(self.tmp.name, "wf.yaml")
        with open(path, "w", encoding="utf-8") as f:
            yaml.safe_dump({"workflow_name": "Memory Backend Order", "nodes": nodes, "edges": edges}, f)
        if os.path.exists(self.runlog):
            os.remove(self.runlog)
        res = subprocess.run(
            [self.mojo, "main.mojo", path, "--iterations", str(iterations), "--backend", backend, *options],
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

    @staticmethod
    def blocked_nodes(output):
        """The nodes that the summary calls blocked, each with the failures it names."""
        found = {}
        for line in output.splitlines():
            if line.startswith("   -> ") and ": blocked by failed " in line:
                node, causes = line[6:].split(": blocked by failed ")
                found[node.split(" did not run")[0]] = causes
        return found

    @staticmethod
    def pruned_nodes(output):
        """The nodes that were marked BLOCKED when a node failed."""
        mark = "Blocked downstream Node "
        return {line.split(mark)[1] for line in output.splitlines() if mark in line}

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

    def test_block_reaches_the_end_of_a_long_chain(self):
        nodes = [self.node(0, "bad_source")] + [self.node(i, f"step{i}") for i in range(1, 15)]
        edges = [{"id": i, "label": "NEXT", "source": i, "destinations": [i + 1]} for i in range(14)]
        rc, out, ran = self.run_workflow(nodes, edges)
        self.assertNotEqual(rc, 0, msg=out)
        self.assertEqual(ran, ["bad_source"])
        self.assertEqual(self.pruned_nodes(out), {f"step{i} (ID: {i})" for i in range(1, 15)})

    def test_block_covers_a_wide_graph(self):
        # Nine layers of five nodes, each fed by the whole layer before: 5 ** 8 paths to a last node.
        layers = [[0]] + [list(range(first, first + 5)) for first in range(1, 46, 5)]
        nodes = [self.node(0, "bad_source")] + [self.node(i, f"n{i}") for i in range(1, 46)]
        edges = [
            {"id": source, "label": "NEXT", "source": source, "destinations": after}
            for before, after in zip(layers, layers[1:]) for source in before
        ]
        rc, out, ran = self.run_workflow(nodes, edges)
        self.assertNotEqual(rc, 0, msg=out)
        self.assertEqual(ran, ["bad_source"])
        self.assertEqual(len(self.pruned_nodes(out)), 45)

    def test_failure_in_a_loop_blocks_the_rest_of_the_loop(self):
        nodes = [self.node(0, "plant"), self.node(1, "bad_controller"), self.node(2, "stimulator")]
        edges = [
            {"id": 1, "label": "RECORDING", "source": 0, "destinations": [1]},
            {"id": 2, "label": "COMMAND", "source": 1, "destinations": [2]},
            {"id": 3, "label": "FEEDBACK", "source": 2, "destinations": [0]},
        ]
        rc, out, ran = self.run_workflow(nodes, edges)
        self.assertNotEqual(rc, 0, msg=out)
        self.assertEqual(ran, ["plant", "bad_controller"])
        self.assertEqual(self.pruned_nodes(out), {"stimulator (ID: 2)"})

    def test_summary_names_every_failure_behind_a_blocked_node(self):
        nodes = [
            self.node(0, "bad_left"), self.node(1, "bad_right"), self.node(2, "joiner"),
            self.node(3, "sink"), self.node(4, "other"),
        ]
        edges = [
            {"id": 1, "label": "L", "source": 0, "destinations": [2]},
            {"id": 2, "label": "R", "source": 1, "destinations": [2]},
            {"id": 3, "label": "OUT", "source": 2, "destinations": [3]},
        ]
        rc, out, ran = self.run_workflow(nodes, edges)
        self.assertNotEqual(rc, 0, msg=out)
        self.assertEqual(ran, ["bad_left", "bad_right", "other"])
        causes = "Node 0 (bad_left), Node 1 (bad_right)"
        self.assertEqual(self.blocked_nodes(out), {"Node 2 (joiner)": causes, "Node 3 (sink)": causes})
        self.assertIn("1 of 5 nodes completed at least once", out)

    def test_stop_on_failure_leaves_the_other_nodes_alone(self):
        nodes = [self.node(0, "source"), self.node(1, "bad_step"), self.node(2, "after"), self.node(3, "later")]
        edges = [
            {"id": 1, "label": "A", "source": 0, "destinations": [1]},
            {"id": 2, "label": "B", "source": 1, "destinations": [2, 3]},
        ]
        rc, out, ran = self.run_workflow(nodes, edges, 3, options=["--stop-on-failure"])
        self.assertNotEqual(rc, 0, msg=out)
        self.assertEqual(ran, ["source", "bad_step"])
        self.assertNotIn("[Global Iteration 2]", out)

    def test_stop_on_failure_says_which_nodes_it_skipped(self):
        nodes = [self.node(0, "bad_first"), self.node(1, "skipped")]
        rc, out, ran = TestMemoryBackendFollowsTheGraph.run_workflow(
            self, nodes, [{"id": 1, "label": "SELF", "source": 1, "destinations": [1]}], options=["--stop-on-failure"])
        self.assertNotEqual(rc, 0, msg=out)
        self.assertEqual(ran, ["bad_first"])
        self.assertIn("Node 1 (skipped) did not run: stopped at the first failure (--stop-on-failure)", out)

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
        driver = cls.driver = GraphDatabase.driver(NEO4J_URI, auth=(user, password))
        cls.addClassCleanup(driver.close)
        with driver.session() as session:
            if session.run("MATCH (n) RETURN count(n) AS count").single()["count"] != 0:
                raise RuntimeError("the backend parity tests require an empty, disposable database")
        cls.addClassCleanup(lambda: driver.session().run("MATCH (n) DETACH DELETE n").consume())

    def run_workflow(self, nodes, edges, iterations=1, options=()):
        memory = super().run_workflow(nodes, edges, iterations, options=options)
        # --iterations counts passes on the memory backend and claimed nodes on neo4j.
        neo4j = super().run_workflow(nodes, edges, iterations * len(nodes), backend="neo4j",
                                     env=self.neo4j_env, options=options)
        self.assertEqual(memory[0] == 0, neo4j[0] == 0, msg=neo4j[1])
        # Neo4j claims ready nodes in no set order, so compare which agents ran, not when.
        self.assertEqual(sorted(memory[2]), sorted(neo4j[2]), msg=neo4j[1])
        self.assertEqual(self.blocked_nodes(memory[1]), self.blocked_nodes(neo4j[1]), msg=neo4j[1])
        self.assertEqual(self.pruned_nodes(memory[1]), self.pruned_nodes(neo4j[1]), msg=neo4j[1])
        return memory

    def test_a_loop_beside_a_failure_keeps_running(self):
        # The loop needs a second round here, so the failure must not end the run early.
        nodes = [self.node(0, "bad_sensor"), self.node(1, "loop_a"), self.node(2, "loop_b")]
        edges = [
            {"id": 1, "label": "FORWARD", "source": 1, "destinations": [2]},
            {"id": 2, "label": "BACK", "source": 2, "destinations": [1]},
        ]
        # On neo4j --iterations counts completed nodes, so four of them are two rounds.
        rc, out, ran = TestMemoryBackendFollowsTheGraph.run_workflow(
            self, nodes, edges, 4, backend="neo4j", env=self.neo4j_env)
        self.assertNotEqual(rc, 0, msg=out)
        self.assertEqual([ran.count(name) for name in ("bad_sensor", "loop_a", "loop_b")], [1, 2, 2], msg=out)

    def test_active_feedback_lets_an_any_node_run_after_a_failure(self):
        # Feedback hyperedges start ACTIVE on neo4j, and one of those is enough for an ANY node.
        nodes = [self.node(0, "source"), self.node(1, "looper", "ANY"), self.node(2, "sink")]
        edges = [
            {"id": 1, "label": "IN", "source": 0, "destinations": [1]},
            {"id": 2, "label": "SELF", "source": 1, "destinations": [1], "is_feedback": True},
            {"id": 3, "label": "OUT", "source": 1, "destinations": [2]},
        ]
        TestMemoryBackendFollowsTheGraph.run_workflow(self, nodes, edges, 0, backend="neo4j", env=self.neo4j_env)
        # An expired claim fails the source before the next worker picks up any node.
        with self.driver.session() as session:
            session.run("MATCH (n:ServiceNode {id: 0}) SET n.status = 'RUNNING', n.claimed_by = 'lost', "
                        "n.claim_token = 'lost', n.claim_expires_ms = 0").consume()
        res = subprocess.run(
            [self.mojo, "main.mojo", "--resume", "--iterations", "2"],
            capture_output=True, text=True, cwd=REPO, env=dict(os.environ, RUNLOG=self.runlog, **self.neo4j_env))
        self.assertIn("Node 0 (source) failed after losing its worker", res.stdout, msg=res.stderr)
        self.assertEqual(self.pruned_nodes(res.stdout), set(), msg=res.stdout)
        self.assertIn("Claimed Node 1 :: looper", res.stdout)

    def test_resume_runs_the_nodes_that_stop_on_failure_skipped(self):
        nodes = [
            self.node(0, "source"), self.node(1, "bad_step"), self.node(2, "after"),
            self.node(3, "step"), self.node(4, "sink"),
        ]
        edges = [
            {"id": 1, "label": "A", "source": 0, "destinations": [1]},
            {"id": 2, "label": "B", "source": 1, "destinations": [2]},
            {"id": 3, "label": "C", "source": 0, "destinations": [3]},
            {"id": 4, "label": "D", "source": 3, "destinations": [4]},
        ]
        rc, out, ran = TestMemoryBackendFollowsTheGraph.run_workflow(
            self, nodes, edges, 5, backend="neo4j", env=self.neo4j_env, options=["--stop-on-failure"])
        self.assertNotEqual(rc, 0, msg=out)
        self.assertNotIn("sink", ran)
        # The failure is an old one now, so the same option does not stop the resumed run.
        res = subprocess.run(
            [self.mojo, "main.mojo", "--resume", "--iterations", "5", "--stop-on-failure"],
            capture_output=True, text=True, cwd=REPO, env=dict(os.environ, RUNLOG=self.runlog, **self.neo4j_env))
        self.assertNotEqual(res.returncode, 0, msg=res.stdout)
        with open(self.runlog, encoding="utf-8") as f:
            ran = f.read().split()
        self.assertEqual({name: ran.count(name) for name in set(ran)},
                         {"source": 1, "bad_step": 3, "step": 1, "sink": 1}, msg=res.stdout)
        self.assertEqual(self.blocked_nodes(res.stdout), {"Node 2 (after)": "Node 1 (bad_step)"})

    def test_iteration_limit_names_the_nodes_that_had_no_turn(self):
        nodes = [self.node(0, "first"), self.node(1, "second")]
        edges = [{"id": 1, "label": "DATA", "source": 0, "destinations": [1]}]
        rc, out, ran = TestMemoryBackendFollowsTheGraph.run_workflow(
            self, nodes, edges, 1, backend="neo4j", env=self.neo4j_env)
        self.assertEqual(rc, 0, msg=out)
        self.assertEqual(ran, ["first"])
        self.assertIn("WORKFLOW NOT FINISHED", out)
        self.assertIn("Node 1 (second) did not run: --iterations 1 was reached", out)
        self.assertIn("1 of 2 nodes completed at least once", out)


if __name__ == "__main__":
    unittest.main()
