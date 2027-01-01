"""
A feedback hyperedge can end its loop with `until` and `max_rounds`. The live tests need an empty,
disposable Neo4j in ARARAT_RECOVERY_TEST_URI, like those in test_neo4j_worker_recovery.py.
"""

import copy
import json
import os
import subprocess
import unittest

from test_json_data import COUNTER, MOJO, ROOT, URI, JsonDataTest
from scripts.northbound_api import (
    apply_hotswap_neo4j, check_loop_goals, detect_feedback_edges, get_provenance_neo4j, get_topology_neo4j,
    validate_hotswap_payload,
)

COUNT = {"count": "number"}


def edge(edge_id, label, sources, destinations, **fields):
    return {"id": edge_id, "label": label, "sources": sources, "destinations": destinations, **fields}


class LoopGoalTest(JsonDataTest):
    def counter(self, node_id, name, **fields):
        """A service that adds 1 to the count it reads."""
        return self.agent(node_id, name, COUNTER, json_fields=COUNT, **fields)

    def step(self, node_id, name):
        """A service that only leaves its name in the log."""
        return self.agent(node_id, name, "", json_io=False)

    def order(self):
        return "".join(name for name, _ in self.received())


class TestGoalRules(LoopGoalTest):
    """The Mojo backends and POST /hotswap have to accept and reject the same goals."""

    NODES = [
        {"id": 0, "name": "A", "platform": "local", "image": "a.py"},
        {"id": 1, "name": "B", "platform": "local", "image": "b.py", "json_io": True,
         "json_fields": {"error": "number", "state": "string", "done": "boolean", "list": "array"}},
        {"id": 2, "name": "C", "platform": "local", "image": "c.py", "json_io": True},
    ]

    def probe(self, *arguments):
        code, output = self.run_mojo("-I", ROOT, ROOT / "tests" / "loop_goal_probe.mojo", *arguments)
        self.assertEqual(code, 0, output)
        return [line.removeprefix("RESULT ") for line in output.splitlines() if line.startswith("RESULT ")]

    def python_verdict(self, edges):
        ok, message = validate_hotswap_payload({"edges": edges})
        if not ok:
            return message
        try:
            fields = {node["id"]: node.get("json_fields", {}) for node in self.NODES}
            check_loop_goals(edges, detect_feedback_edges(edges), fields)
        except ValueError as error:
            return str(error)
        return "accepted"

    def test_both_implementations_give_the_same_verdict(self):
        accepted = (
            {"until": {"field": "error", "at_most": 0.01}},
            {"until": {"field": "error", "at_least": -1, "at_most": 1}, "max_rounds": 3},
            {"until": {"field": "error", "at_least": 0, "at_most": 0.5}},
            {"until": {"field": "error", "equals": 0}},
            {"until": {"field": "state", "equals": "DONE"}},
            {"until": {"field": "done", "equals": True}},
            {"until": {"node": 1, "field": "error", "at_most": 1}},
            {"max_rounds": 1},
            {"until": None, "max_rounds": None},
            {"until": {"field": "error", "settles_within": 0}},
            {"until": {"field": "error", "at_most": 1, "settles_within": 0.1}},
        )
        rejected = (
            ({"until": "error < 1"}, "'until' must be a mapping"),
            ({"until": {"field": "error", "below": 1}}, "unknown key 'below'"),
            ({"until": {"at_most": 1}}, "must name the output field"),
            ({"until": {"field": "error"}}, "needs either 'equals' or at least one of"),
            ({"until": {"field": "error", "equals": 1, "at_most": 1}}, "needs either 'equals' or at least one of"),
            ({"until": {"field": "error", "at_most": "1"}}, "must give 'at_most' as a number"),
            ({"until": {"field": "error", "at_least": True}}, "must give 'at_least' as a number"),
            ({"until": {"field": "error", "at_least": 2, "at_most": 1}}, "can never be met"),
            ({"until": {"field": "list", "equals": [1]}}, "must give 'equals' as a number, string or boolean"),
            ({"until": {"field": "done", "equals": 1}}, "compares 'done' with a number, but its type is boolean"),
            ({"until": {"field": "state", "at_most": 1}}, "compares 'state' with a number, but its type is string"),
            ({"until": {"field": "eror", "at_most": 1}}, "node 1 does not declare in 'json_fields'"),
            ({"until": {"node": 0, "field": "error", "at_most": 1}}, "checks node 0, which is not a source"),
            ({"until": {"field": "error", "settles_within": -0.1}}, "'settles_within' is below 0"),
            ({"until": {"field": "error", "settles_within": "0.1"}}, "must give 'settles_within' as a number"),
            ({"until": {"field": "error", "equals": 1, "settles_within": 1}}, "needs either 'equals' or at least one of"),
            ({"until": {"field": "state", "settles_within": 1}}, "compares 'state' with a number, but its type is string"),
            ({"max_rounds": 0}, "'max_rounds'"),
            ({"max_rounds": True}, "'max_rounds'"),
            ({"max_rounds": 2.0}, "'max_rounds'"),
        )
        forward, back = edge(1, "AB", [0], [1]), edge(2, "BA", [1], [0])
        several = edge(2, "BACK", [1, 2], [0], until={"field": "error", "at_most": 1})
        graphs = [([forward, {**back, **fields}], None) for fields in accepted]
        graphs += [([forward, {**back, **fields}], message) for fields, message in rejected]
        graphs += [
            ([{**forward, "max_rounds": 3}, back], "does not close a loop"),
            ([edge(1, "OUT", [0], [1, 2]), several], "must say which one to check in 'node'"),
            ([edge(1, "OUT", [0], [1, 2]), {**several, "until": {**several["until"], "node": 1}}], None),
        ]
        paths = []
        for i, (edges, _) in enumerate(graphs):
            paths.append(self.scratch / f"{i}.yaml")
            paths[i].write_text(json.dumps({"nodes": self.NODES, "edges": edges}), encoding="utf-8")
        verdicts = self.probe("load", *paths)
        self.assertEqual(len(verdicts), len(graphs))
        for (edges, message), verdict in zip(graphs, verdicts):
            with self.subTest(edges=edges):
                self.assertIn(message or "accepted", verdict)
                self.assertIn(message or "accepted", self.python_verdict(edges))

    def test_a_number_that_is_not_finite_is_no_limit(self):
        for value in (float("nan"), float("inf"), 10 ** 400):
            with self.subTest(value=value):
                edges = [edge(1, "SELF", [1], [1], until={"field": "error", "at_most": value})]
                self.assertIn("must give 'at_most' as a number", self.python_verdict(edges))
        path = self.scratch / "nan.yaml"
        path.write_text(
            "nodes: [{id: 1, name: B, platform: local, image: b.py, json_io: true, json_fields: {error: number}}]\n"
            "edges: [{id: 1, label: SELF, source: 1, destinations: [1], until: {field: error, at_most: .nan}}]\n",
            encoding="utf-8",
        )
        self.assertIn("must give 'at_most' as a number", self.probe("load", path)[0])

    def test_a_loop_ends_at_its_goal_or_its_limit(self):
        between = json.dumps({"field": "x", "at_least": 1, "at_most": 2})
        self.assertEqual(self.probe("rounds", between, 3, '{"x": 0.5}', '{"x": 2.5}', '{"x": 1}'), [
            "Loop L: 1 round(s), not done yet",
            "Loop L: 2 round(s), not done yet",
            "Loop L: 3 round(s), reached its goal with x = 1",
        ])
        for goal in ({"at_least": 0.5, "at_most": 1}, {"at_least": 1, "at_most": 1.5}, {"equals": 1.0}):
            with self.subTest(goal=goal):  # A service may write a whole number for a decimal limit.
                until = json.dumps({"field": "x", **goal})
                self.assertEqual(self.probe("rounds", until, 9, '{"x": 2}', '{"x": 1}'), [
                    "Loop L: 1 round(s), not done yet",
                    "Loop L: 2 round(s), reached its goal with x = 1",
                ])
        settled = json.dumps({"field": "x", "at_most": 9, "settles_within": 0.5})
        self.assertEqual(self.probe("rounds", settled, 9, '{"x": 10}', '{"x": 10.25}', '{"x": 8}', '{"x": 8.5}'), [
            "Loop L: 1 round(s), not done yet",  # There is nothing to compare the first round with.
            "Loop L: 2 round(s), not done yet",  # Settled, but above the limit.
            "Loop L: 3 round(s), not done yet",
            "Loop L: 4 round(s), reached its goal with x = 8.5, which changed by 0.5",
        ])
        infinite = json.dumps({"field": "x", "settles_within": 1})
        self.assertIn("without reaching its goal", self.probe(
            "rounds", infinite, 2, '{"x": Infinity}', '{"x": Infinity}')[1])
        flag = json.dumps({"field": "x", "equals": True})
        self.assertEqual(self.probe("rounds", flag, 2, '{"x": false}', '{"x": false}'), [
            "Loop L: 1 round(s), not done yet",
            "Loop L: 2 round(s), stopped at the limit of 2 without reaching its goal (x = false)",
        ])


@unittest.skipUnless(MOJO, "requires Mojo")
class TestMemoryBackendGoals(LoopGoalTest):
    def test_the_run_ends_with_the_loop(self):
        nodes = [self.counter(0, "a"), self.counter(1, "b"), self.step(2, "c")]
        edges = [edge(1, "AB", [0], [1]), edge(2, "BA", [1], [0], until={"field": "count", "at_least": 6}),
                 edge(3, "BC", [1], [2])]
        code, output = self.run_workflow(nodes, edges, "--iterations", 50)
        self.assertEqual(code, 0, output)
        self.assertEqual(self.order(), "abcabcabc")
        self.assertIn("WORKFLOW COMPLETED SUCCESSFULLY", output)
        self.assertIn("-> Loop BA: 3 round(s), reached its goal with count = 6", output)

    def test_the_run_goes_on_until_every_loop_has_ended(self):
        nodes = [self.counter(0, "a"), self.counter(1, "b")]
        short = edge(1, "AA", [0], [0], max_rounds=1)
        long = edge(2, "BB", [1], [1], until={"field": "count", "at_least": 3})
        code, output = self.run_workflow(nodes, [short, long], "--iterations", 50)
        self.assertEqual(code, 0, output)
        self.assertEqual(self.order(), "ababab")

        # A loop without a goal has no end, so --iterations decides.
        self.log.unlink()
        code, output = self.run_workflow(nodes, [short, edge(2, "BB", [1], [1])], "--iterations", 4)
        self.assertEqual(self.order(), "abababab")
        self.assertIn("-> Loop AA: 4 round(s), stopped at the limit of 1", output)

    def test_a_loop_that_is_cut_short_is_not_reported_as_finished(self):
        nodes = [self.counter(0, "a")]
        edges = [edge(1, "AA", [0], [0], until={"field": "count", "at_least": 9})]
        code, output = self.run_workflow(nodes, edges, "--iterations", 2)
        self.assertEqual(code, 0, output)
        self.assertIn("WORKFLOW NOT FINISHED", output)
        self.assertIn("-> Loop AA: 2 round(s), not done yet", output)

    def test_a_loop_ends_once_its_value_settles(self):
        halve = "json.dump({'x': (data or {'x': 16})['x'] / 2}, open(out, 'w'))"
        nodes = [self.agent(0, "a", halve, json_fields={"x": "number"})]
        edges = [edge(1, "AA", [0], [0], until={"field": "x", "settles_within": 1})]
        code, output = self.run_workflow(nodes, edges, "--iterations", 50)
        self.assertEqual(code, 0, output)
        self.assertIn("-> Loop AA: 4 round(s), reached its goal with x = 1.0, which changed by 1", output)

    def test_a_failed_round_does_not_count(self):
        nodes = [self.agent(0, "a", "sys.exit(1)"), self.counter(1, "b")]
        edges = [edge(1, "AB", [0], [1]), edge(2, "BA", [1], [0], max_rounds=1)]
        code, output = self.run_workflow(nodes, edges, "--iterations", 2)
        self.assertNotEqual(code, 0)
        self.assertIn("-> Loop BA: 0 round(s), not done yet", output)

    def test_the_bundled_calibration_loop_ends_when_it_has_settled(self):
        code, output = self.run_mojo("main.mojo", "workflows/carbon_aware_eo.yaml", "--iterations", 50)
        self.assertEqual(code, 0, output)
        self.assertIn('Loop CALIBRATION_FEEDBACK: 2 round(s), reached its goal with feedback_status = "CALIBRATED"',
                      output)


@unittest.skipUnless(URI, "requires an empty, disposable Neo4j")
class TestNeo4jBackendGoals(LoopGoalTest):
    @classmethod
    def setUpClass(cls):
        from neo4j import GraphDatabase

        cls.auth = (os.getenv("ARARAT_RECOVERY_TEST_USER", "neo4j"), os.environ["ARARAT_RECOVERY_TEST_PASSWORD"])
        cls.driver = GraphDatabase.driver(URI, auth=cls.auth, warn_notification_severity=None)
        cls.addClassCleanup(cls.driver.close)
        if cls.query("MATCH (n) RETURN n LIMIT 1"):
            raise RuntimeError("ARARAT_RECOVERY_TEST_URI must point to an empty, disposable database")

    def setUp(self):
        super().setUp()
        self.addCleanup(lambda: self.query("MATCH (n) DETACH DELETE n"))
        self.env.update(NEO4J_URI=URI, NEO4J_USER=self.auth[0], NEO4J_PASSWORD=self.auth[1])

    @classmethod
    def query(cls, cypher, **parameters):
        with cls.driver.session() as session:
            return session.run(cypher, parameters).data()

    def run_neo4j(self, nodes, edges, iterations=100):
        code, output = self.run_workflow(nodes, edges, "--backend", "neo4j", "--iterations", iterations)
        self.assertEqual(code, 0, output)
        return output

    def loops(self):
        return {e["label"]: e["loop"] for e in get_topology_neo4j(self.driver)["edges"] if "loop" in e}

    def test_what_follows_a_loop_runs_once_when_it_has_ended(self):
        nodes = [self.counter(0, "a"), self.counter(1, "b"), self.counter(2, "c")]
        edges = [edge(1, "AB", [0], [1]), edge(2, "BA", [1], [0], until={"field": "count", "at_least": 6}, max_rounds=9),
                 edge(3, "BC", [1], [2])]
        output = self.run_neo4j(nodes, edges)
        self.assertEqual(self.order(), "abababc")
        self.assertEqual(self.received("c"), ['{"count": 6}'])
        self.assertIn("WORKFLOW COMPLETED SUCCESSFULLY", output)
        self.assertIn("-> Loop BA: 3 round(s), reached its goal with count = 6", output)
        self.assertEqual({row["s"] for row in self.query("MATCH (n:ServiceNode) RETURN n.status AS s")}, {"COMPLETED"})
        run = next(e for e in get_provenance_neo4j(self.driver)["@graph"] if e["@id"] == "#run")
        self.assertEqual(run["actionStatus"], "http://schema.org/CompletedActionStatus")

    def test_the_last_value_survives_a_resume_and_a_new_round_of_the_outer_loop(self):
        halve = "json.dump({'x': (data or {'x': 16})['x'] / 2}, open(out, 'w'))"
        nodes = [self.step(0, "a"), self.agent(1, "b", halve, json_fields={"x": "number"}), self.step(2, "c")]
        edges = [edge(1, "AB", [0], [1]), edge(2, "BC", [1], [2]),
                 edge(3, "INNER", [1], [1], until={"field": "x", "settles_within": 1}),
                 edge(4, "OUTER", [2], [0], max_rounds=2)]
        self.run_neo4j(nodes, edges, iterations=3)
        self.assertEqual(self.order(), "abb")
        self.assertEqual(self.loops()["INNER"], {"rounds": 2, "ended": None})
        code, output = self.run_mojo("main.mojo", "--resume", "--iterations", 100)
        self.assertEqual(code, 0, output)
        # The second outer round needs two inner ones, because the first of them has no value to compare with.
        self.assertEqual(self.order(), "abbbbcabbc")
        self.assertIn("Loop INNER: 2 round(s), reached its goal with x = 0.25, which changed by 0.25", output)

    def test_a_loop_inside_a_loop_starts_counting_again(self):
        nodes = [self.step(i, name) for i, name in enumerate("abcde")]
        edges = [edge(1, "AB", [0], [1]), edge(2, "BC", [1], [2]), edge(3, "INNER", [2], [1], max_rounds=2),
                 edge(4, "CD", [2], [3]), edge(5, "OUTER", [3], [0], max_rounds=3), edge(6, "DE", [3], [4])]
        self.run_neo4j(nodes, edges)
        self.assertEqual(self.order(), "abcbcd" * 3 + "e")
        self.assertEqual({label: loop["rounds"] for label, loop in self.loops().items()}, {"INNER": 2, "OUTER": 3})

    def test_resume_and_hot_swap_keep_the_count(self):
        nodes = [self.counter(0, "a"), self.counter(1, "b")]
        edges = [edge(1, "AB", [0], [1]),
                 edge(2, "BA", [1], [0], until={"field": "count", "at_least": 99}, max_rounds=3)]
        output = self.run_neo4j(nodes, edges, iterations=4)
        self.assertIn("WORKFLOW NOT FINISHED", output)
        self.assertEqual(self.loops(), {"BA": {"rounds": 2, "ended": None}})

        # An editor that sends back what it read keeps the goal, the limit and the count.
        topology = get_topology_neo4j(self.driver)["edges"]
        self.assertEqual([e.get("until") for e in topology], [None, edges[1]["until"]])
        apply_hotswap_neo4j(self.driver, copy.deepcopy(topology))
        self.assertEqual(get_topology_neo4j(self.driver)["edges"], topology)

        code, output = self.run_mojo("main.mojo", "--resume", "--iterations", 100)
        self.assertEqual(code, 0, output)
        self.assertEqual(self.order(), "ababab")
        self.assertIn("Loop BA: 3 round(s), stopped at the limit of 3 without reaching its goal (count = 6)", output)
        self.assertEqual(self.loops()["BA"]["rounds"], 3)

        with self.assertRaisesRegex(ValueError, "does not declare in 'json_fields'"):
            apply_hotswap_neo4j(self.driver, [edges[0], {**edges[1], "until": {"field": "x", "at_most": 1}}])
        self.assertEqual(self.loops()["BA"]["rounds"], 3, "a rejected hot-swap changed the graph")

    def test_unchanged_hot_swap_keeps_the_reading_used_to_end_a_loop(self):
        sensor = "json.dump({'x': 5, 'round': (data or {'round': 0})['round'] + 1}, open(out, 'w'))"
        fields = {"x": "number", "round": "number"}
        nodes = [self.agent(0, "sensor", sensor, json_fields=fields),
                 self.agent(1, "report", "json.dump(data, open(out, 'w'))", json_fields=fields)]
        edges = [
            edge(1, "SETTLE", [0], [0], is_feedback=True, until={"field": "x", "settles_within": 0}, max_rounds=2),
            edge(2, "REPORT", [0], [1]),
        ]
        self.run_neo4j(nodes, edges, iterations=1)
        self.assertEqual(self.loops()["SETTLE"], {"rounds": 1, "ended": None})

        topology = get_topology_neo4j(self.driver)
        apply_hotswap_neo4j(self.driver, topology["edges"])

        code, output = self.run_mojo("main.mojo", "--resume", "--iterations", 10)
        self.assertEqual(code, 0, output)
        self.assertEqual(self.loops()["SETTLE"], {
            "rounds": 2, "ended": "reached its goal with x = 5, which changed by 0",
        })
        self.assertEqual([json.loads(value) for value in self.received("report")], [{"x": 5, "round": 2}])

    def test_loading_reports_each_loop_once_whatever_its_length(self):
        def warnings(size, edges):
            nodes = [{"id": i, "name": f"S{i}"} for i in range(size)]
            output = self.run_neo4j(nodes, edges, iterations=0)
            return [line.split("] ")[1] for line in output.splitlines() if "[Cycle Warning]" in line]

        def ring(first, size):
            return [edge(first + i, f"E{first + i}", [first + i], [first + (i + 1) % size]) for i in range(size)]

        self.assertEqual(warnings(15, ring(0, 15)[:-1]), [])
        names = ", ".join(f"S{i} (ID: {i})" for i in range(11))
        self.assertEqual(warnings(11, ring(0, 11)), [f"Loop of 11 nodes: {names}. Closed by E10"])
        inner = edge(50, "INNER", [2], [1])
        alone = edge(51, "ALONE", [18], [18])
        self.assertEqual(warnings(19, ring(0, 15) + [inner] + ring(15, 2) + [edge(52, "OUT", [16], [17]), alone]), [
            f"Loop of 15 nodes: {names}, S11 (ID: 11) and 3 more. Closed by E14, INNER",
            "Loop of 2 nodes: S15 (ID: 15), S16 (ID: 16). Closed by E16",
            "Loop of 1 node: S18 (ID: 18). Closed by ALONE",
        ])

    def test_two_workers_count_each_round_once(self):
        # Both sources of the feedback hyperedge can finish at the same time on different workers.
        nodes = [self.step(0, "a"), self.counter(1, "b"), self.agent(2, "c", "json.dump({}, open(out, 'w'))")]
        edges = [edge(1, "OUT", [0], [1, 2]), edge(2, "BACK", [1, 2], [0], max_rounds=6,
                                                   until={"node": 1, "field": "count", "equals": -1})]
        self.run_neo4j(nodes, edges, iterations=1)
        workers = [subprocess.Popen([MOJO, "main.mojo", "--resume", "--iterations", "100"], cwd=ROOT, env=self.env,
                                    stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True) for _ in range(2)]
        for worker in workers:
            output = worker.communicate(timeout=90)[0]
            self.assertEqual(worker.returncode, 0, output)
        self.assertEqual({name: len(self.received(name)) for name in "abc"}, {"a": 6, "b": 6, "c": 6})
        loop = self.loops()["BACK"]
        self.assertEqual(loop["rounds"], 6)
        self.assertIn("without reaching its goal", loop["ended"])


if __name__ == "__main__":
    unittest.main()
