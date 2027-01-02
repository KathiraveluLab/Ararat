"""Run with ARARAT_ORCHESTRATOR_TEST_URI and ARARAT_ORCHESTRATOR_TEST_PASSWORD
set for an empty, disposable loopback Neo4j instance. The optional user defaults
to neo4j. Run with `pixi run python -m unittest discover -s tests`.
"""

import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest
from urllib.parse import urlparse

import yaml


ROOT = Path(__file__).resolve().parents[1]
URI = os.getenv("ARARAT_ORCHESTRATOR_TEST_URI")
ACTIVE = ("ACTIVE", "CONFIRMED")
ASYNC = ("ACTIVE", "ASYNC_EMITTED")
IDLE = ("IDLE", "NONE")


def edge(edge_id, sources, destinations, *, feedback=False, blocking=True, state=None):
    status, ack = state or (("ACTIVE", "NONE") if feedback else IDLE)
    return {"id": edge_id, "sources": sources, "destinations": destinations,
            "is_feedback": feedback, "is_blocking": blocking, "status": status, "ack": ack}


@unittest.skipUnless(URI, "no disposable Neo4j configured for orchestration tests")
class TestNeo4jFeedbackReset(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from neo4j import GraphDatabase

        endpoint = urlparse(URI)
        if endpoint.scheme != "bolt" or endpoint.hostname not in ("127.0.0.1", "::1", "localhost"):
            raise ValueError("the feedback reset tests require a disposable loopback Bolt endpoint")
        cls.driver = GraphDatabase.driver(URI, auth=(
            os.getenv("ARARAT_ORCHESTRATOR_TEST_USER", "neo4j"),
            os.environ["ARARAT_ORCHESTRATOR_TEST_PASSWORD"],
        ))
        cls.addClassCleanup(cls.driver.close)
        cls.temp = tempfile.TemporaryDirectory()
        cls.addClassCleanup(cls.temp.cleanup)
        cls.probe = Path(cls.temp.name) / "feedback_reset_probe"
        mojo = shutil.which("mojo")
        if mojo is None:
            raise RuntimeError("run the feedback reset tests with Pixi to load Mojo")
        subprocess.run([mojo, "build", "-I", ".", "tests/feedback_reset_probe.mojo", "-o", str(cls.probe)],
                       cwd=ROOT, check=True, timeout=90)

    @classmethod
    def query(cls, statement, **parameters):
        with cls.driver.session() as session:
            return session.run(statement, parameters).data()

    def setUp(self):
        self.assertEqual(self.query("MATCH (n) RETURN count(n) AS count"), [{"count": 0}],
                         "feedback reset tests require an empty, disposable database")
        self.addCleanup(self.query, "MATCH (n) DETACH DELETE n")

    def seed(self, statuses, edges, joins=None):
        self.query(
            "UNWIND $nodes AS node CREATE (:ServiceNode {id: node.id, name: toString(node.id), "
            "platform: '', image: '', status: node.status, join_mode: node.join})",
            nodes=[{"id": i, "status": status, "join": (joins or {}).get(i, "ALL")}
                   for i, status in statuses.items()],
        )
        self.query(
            "UNWIND $edges AS spec CREATE (e:Hyperedge {id: spec.id, label: toString(spec.id), "
            "is_feedback: spec.is_feedback, is_blocking: spec.is_blocking, status: spec.status, ack_status: spec.ack}) "
            "WITH spec, e UNWIND spec.sources AS source MATCH (s:ServiceNode {id: source}) CREATE (s)-[:OUTFLOW]->(e)",
            edges=edges,
        )
        self.query(
            "UNWIND $edges AS spec MATCH (e:Hyperedge {id: spec.id}) UNWIND spec.destinations AS destination "
            "MATCH (d:ServiceNode {id: destination}) CREATE (e)-[:INFLOW]->(d)",
            edges=edges,
        )

    def drive(self, *commands):
        args = [str(value) for command in commands for value in command]
        result = subprocess.run([self.probe, *args], cwd=ROOT, capture_output=True, text=True, timeout=35)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        return [int(line.removeprefix("CLAIMED=")) for line in result.stdout.splitlines()
                if line.startswith("CLAIMED=")]

    def states(self):
        return {row["id"]: row["status"] for row in self.query("MATCH (n:ServiceNode) RETURN n.id AS id, n.status AS status")}

    def edges(self):
        return {row["id"]: (row["status"], row["ack"]) for row in self.query(
            "MATCH (e:Hyperedge) RETURN e.id AS id, e.status AS status, e.ack_status AS ack")}

    def execution_counts(self):
        return {row["id"]: row["runs"] for row in self.query(
            "MATCH (:ServiceNode)-[:EXECUTED]->(r:ExecutionRecord {status: 'COMPLETED'}) "
            "RETURN r.node_id AS id, count(*) AS runs")}

    def test_upstream_setup_runs_once_over_three_iterations(self):
        self.seed(dict.fromkeys(range(3), "PENDING"), [
            edge(10, [0], [1]), edge(11, [1], [2]), edge(12, [2], [1], feedback=True),
        ])
        self.drive(("step", 7))
        self.assertEqual(self.execution_counts(), {0: 1, 1: 3, 2: 3})
        self.assertEqual(self.states(), {0: "COMPLETED", 1: "PENDING", 2: "PENDING"})
        self.assertEqual(self.edges(), {10: ACTIVE, 11: IDLE, 12: ACTIVE})

    def test_multi_source_forward_waits_for_loop_start_again(self):
        self.seed(dict.fromkeys(range(3), "PENDING"), [
            edge(10, [0], [1]), edge(11, [0, 1], [2]), edge(12, [2], [1], feedback=True),
        ])
        self.drive(("step", 3))
        self.assertEqual((self.states()[0], self.edges()), ("COMPLETED", {10: ACTIVE, 11: IDLE, 12: ACTIVE}))
        self.assertEqual(self.drive(("claim", 0)), [1])
        self.drive(("finish", 1))
        self.assertEqual(self.edges()[11], ACTIVE)
        self.assertEqual(self.drive(("claim", 0)), [2])
        self.drive(("finish", 2))
        self.assertEqual(self.execution_counts(), {0: 1, 1: 2, 2: 2})

    def test_completed_downstream_sink_is_reset_and_runs_each_iteration(self):
        self.seed(dict.fromkeys(range(4), "PENDING"), [
            edge(10, [0], [1]), edge(11, [1], [2, 3], blocking=False), edge(12, [2], [1], feedback=True),
        ])
        self.drive(("step", 2))
        for iteration in (1, 2):
            self.assertEqual(self.edges()[11], ASYNC)
            self.assertCountEqual(self.drive(("claim", 0), ("claim", 0)), [2, 3])
            self.drive(("finish", 3))
            self.assertEqual(self.states()[3], "COMPLETED")
            self.drive(("finish", 2))
            self.assertEqual(self.states()[3], "PENDING")
            self.assertEqual(self.execution_counts(), {0: 1, 1: iteration, 2: iteration, 3: iteration})
            self.assertEqual(self.edges(), {10: ACTIVE, 11: IDLE, 12: ACTIVE})
            if iteration == 1:
                self.drive(("step", 1))

    def test_multiple_feedback_edges_and_heads_reset_union_of_overlapping_cycles(self):
        self.seed({0: "COMPLETED", 1: "COMPLETED", 2: "RUNNING", 3: "COMPLETED", 4: "COMPLETED",
                   5: "PENDING", 6: "RUNNING", 7: "FAILED", 8: "COMPLETED", 9: "COMPLETED",
                   10: "BLOCKED", 11: "COMPLETED", 12: "COMPLETED"}, [
            edge(10, [0], [1], state=ACTIVE),
            edge(11, [1], [2, 4, 5, 7, 10], state=ACTIVE),
            edge(12, [2], [1, 3], feedback=True),
            edge(13, [3], [2, 4, 6], blocking=False, state=ASYNC),
            edge(14, [5], [8], state=ACTIVE),
            edge(15, [2], [12], feedback=True, blocking=False),
            edge(16, [12], [2], state=ACTIVE),
            edge(17, [9], [11], state=ACTIVE),
        ])
        self.drive(("finish", 2))
        self.assertEqual(self.states(), {
            0: "COMPLETED", 1: "PENDING", 2: "PENDING", 3: "PENDING", 4: "PENDING", 5: "PENDING",
            6: "RUNNING", 7: "FAILED", 8: "PENDING", 9: "COMPLETED", 10: "BLOCKED", 11: "COMPLETED", 12: "PENDING",
        })
        self.assertEqual(self.edges(), {
            10: ACTIVE, 11: IDLE, 12: ACTIVE, 13: IDLE, 14: ACTIVE, 15: ASYNC, 16: IDLE, 17: ACTIVE,
        })

    def test_inner_loop_does_not_restart_the_loop_around_it(self):
        self.seed({0: "COMPLETED", 1: "COMPLETED", 2: "RUNNING", 3: "COMPLETED", 4: "COMPLETED"}, [
            edge(10, [0], [1], state=ACTIVE), edge(11, [1], [2], state=ACTIVE), edge(12, [2], [1], feedback=True),
            edge(13, [2], [3], state=ACTIVE), edge(14, [3], [0], feedback=True), edge(15, [3], [4], state=ACTIVE),
        ])
        self.drive(("finish", 2))
        self.assertEqual(self.states(), {0: "COMPLETED", **dict.fromkeys(range(1, 5), "PENDING")})
        self.assertEqual((self.edges()[10], self.edges()[11]), (ACTIVE, IDLE))

    def test_simultaneous_feedback_resets_both_disjoint_regions(self):
        self.seed({0: "RUNNING", **dict.fromkeys(range(1, 5), "COMPLETED")}, [
            edge(10, [0, 1], [1, 2], feedback=True),
            edge(11, [0, 3], [3, 4], feedback=True, blocking=False),
        ])
        # Node 0 completes both edges but has no incoming edges. Neither feedback region
        # can reach the other through it.
        self.drive(("finish", 0))
        self.assertEqual(self.edges(), {10: ACTIVE, 11: ASYNC})
        self.assertEqual(self.states(), {0: "COMPLETED", 1: "PENDING", 2: "PENDING", 3: "PENDING", 4: "PENDING"})

    def test_all_cannot_be_claimed_until_both_cohorts_complete(self):
        self.seed({0: "COMPLETED", 1: "RUNNING", 2: "PENDING", 3: "RUNNING"}, [
            edge(12, [0, 1], [2]),
            edge(13, [3], [2]),
        ], joins={2: "ALL"})
        self.drive(("finish", 1))
        self.assertEqual(self.edges(), {12: ACTIVE, 13: IDLE})
        self.drive(("expect-unready", 0))
        self.assertEqual(self.states()[2], "PENDING")

        self.drive(("finish", 3))
        self.assertEqual(self.edges(), {12: ACTIVE, 13: ACTIVE})
        self.assertEqual(self.drive(("claim", 0)), [2])
        self.assertEqual(self.states()[2], "RUNNING")

    def test_self_loop_reuses_feedback_activation_and_preserves_join_modes(self):
        # Both destinations have an idle edge. Only ANY can use the completed cohort by itself.
        self.seed({0: "COMPLETED", 1: "PENDING", 2: "COMPLETED", 3: "COMPLETED", 4: "FAILED"}, [
            edge(10, [0], [1], state=ACTIVE), edge(11, [1], [1], feedback=True),
            edge(12, [0, 1], [2, 3]), edge(13, [4], [2, 3]),
        ], joins={2: "ANY", 3: "ALL"})
        self.drive(("step", 1))
        self.assertEqual(self.states(), {0: "COMPLETED", 1: "PENDING", 2: "PENDING", 3: "PENDING", 4: "FAILED"})
        self.assertEqual(self.edges(), {10: ACTIVE, 11: ACTIVE, 12: IDLE, 13: IDLE})

        # A one-off hot swap removes the self-loop so completion can expose the join result.
        destination = Path(self.temp.name) / "joins.yaml"
        destination.write_text(yaml.safe_dump({"edges": [
            {"id": 10, "label": "SETUP", "source": 0, "destinations": [1]},
            {"id": 12, "label": "COHORT", "sources": [0, 1], "destinations": [2, 3]},
            {"id": 13, "label": "OTHER", "source": 4, "destinations": [2, 3]},
        ]}), encoding="utf-8")
        self.drive(("swap", destination), ("finish", 1))
        self.assertEqual(self.drive(("claim", 0)), [2])
        # Node 4 failed, so the swap blocks the ALL node that depends on it.
        self.assertEqual(self.states()[3], "BLOCKED")

    def test_hot_swap_uses_current_destinations_with_same_orchestrator(self):
        self.seed({0: "COMPLETED", 1: "COMPLETED", 2: "RUNNING", 3: "COMPLETED", 4: "COMPLETED"}, [
            edge(10, [0], [1], state=ACTIVE), edge(11, [1], [2, 3], state=ACTIVE), edge(12, [2], [1], feedback=True),
        ])
        destination = Path(self.temp.name) / "new-topology.yaml"
        destination.write_text(yaml.safe_dump({"edges": [
            {"id": 10, "label": "SETUP", "source": 0, "destinations": [1]},
            {"id": 11, "label": "FORWARD", "source": 1, "destinations": [2, 4]},
            {"id": 12, "label": "FEEDBACK", "source": 2, "destinations": [1], "is_feedback": True},
        ]}), encoding="utf-8")
        self.drive(("finish", 2), ("finish", 3), ("swap", destination), ("finish", 1), ("finish", 2))
        self.assertEqual(self.states(), {0: "COMPLETED", 1: "PENDING", 2: "PENDING", 3: "COMPLETED", 4: "PENDING"})

    def test_long_reconverging_workflow_reaches_last_layer(self):
        layers = 80
        links = [edge(0, [0], [0], feedback=True)]
        for layer in range(layers):
            sources = [0] if layer == 0 else [2 * layer - 1, 2 * layer]
            links.append(edge(layer + 1, sources, [2 * layer + 1, 2 * layer + 2], state=ACTIVE))
        disconnected = 2 * layers + 1
        self.seed(dict.fromkeys(range(disconnected + 1), "COMPLETED"), links)
        self.drive(("finish", 0))
        self.assertEqual(self.states(), {**dict.fromkeys(range(disconnected), "PENDING"), disconnected: "COMPLETED"})
        self.assertEqual(self.edges(), {0: ACTIVE, **dict.fromkeys(range(1, layers + 1), IDLE)})
