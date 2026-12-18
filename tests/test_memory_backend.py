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

try:
    import yaml
    HAS_YAML = True
except ImportError:
    HAS_YAML = False

REPO = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))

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

    def run_workflow(self, nodes, edges, iterations=1):
        """Runs the workflow on the memory backend. Returns (exit code, output, agents in run order)."""
        path = os.path.join(self.tmp.name, "wf.yaml")
        with open(path, "w", encoding="utf-8") as f:
            yaml.safe_dump({"workflow_name": "Memory Backend Order", "nodes": nodes, "edges": edges}, f)
        if os.path.exists(self.runlog):
            os.remove(self.runlog)
        res = subprocess.run(
            [self.mojo, "main.mojo", path, "--iterations", str(iterations), "--backend", "memory"],
            capture_output=True, text=True, cwd=REPO, env=dict(os.environ, RUNLOG=self.runlog),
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

    def test_nodes_without_edges_still_run_in_listed_order(self):
        nodes = [self.node(1, "second"), self.node(0, "first")]
        rc, out, ran = self.run_workflow(nodes, [])
        self.assertEqual(rc, 0, msg=out)
        self.assertEqual(ran, ["second", "first"])


if __name__ == "__main__":
    unittest.main()
