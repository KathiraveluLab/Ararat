"""
Places workflows with main.mojo --place. Needs an empty, disposable Neo4j in
ARARAT_RECOVERY_TEST_URI, like the tests in test_neo4j_worker_recovery.py.
"""

import json
import os
from pathlib import Path
import shutil
import subprocess
from tempfile import TemporaryDirectory
import unittest

ROOT = Path(__file__).resolve().parents[1]
MOJO = shutil.which("mojo")
URI = os.getenv("ARARAT_RECOVERY_TEST_URI")


@unittest.skipUnless(MOJO and URI, "requires Mojo and an empty, disposable Neo4j")
class TestPlacement(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from neo4j import GraphDatabase

        auth = (os.getenv("ARARAT_RECOVERY_TEST_USER", "neo4j"), os.environ["ARARAT_RECOVERY_TEST_PASSWORD"])
        cls.driver = GraphDatabase.driver(URI, auth=auth, warn_notification_severity=None)
        cls.addClassCleanup(cls.driver.close)
        if cls.query("MATCH (n) RETURN n LIMIT 1"):
            raise RuntimeError("ARARAT_RECOVERY_TEST_URI must point to an empty, disposable database")
        cls.env = dict(os.environ, NEO4J_URI=URI, NEO4J_USER=auth[0], NEO4J_PASSWORD=auth[1])

    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / "workflow.yaml"
        self.addCleanup(lambda: self.query("MATCH (n) DETACH DELETE n"))

    @classmethod
    def query(cls, cypher):
        with cls.driver.session() as session:
            return session.run(cypher).data()

    def run_file(self, path, *arguments):
        process = subprocess.run(
            [MOJO, "main.mojo", str(path), "--backend", "neo4j", "--iterations", "1", *arguments],
            cwd=ROOT, env=self.env, capture_output=True, text=True, timeout=90,
        )
        output = process.stdout + process.stderr
        self.assertEqual(process.returncode, 0, output)
        return output

    def run_nodes(self, nodes, *arguments):
        # JSON is YAML as well.
        self.path.write_text(json.dumps({"nodes": nodes, "edges": []}), encoding="utf-8")
        return self.run_file(self.path, *arguments)

    def used(self):
        """What is taken on each host and its links, for the hosts where that is not nothing."""
        rows = self.query(
            "MATCH (h:NetworkNode)-[l:LINK]->() "
            "WITH h, sum(l.bandwidth - l.available_bandwidth) AS bandwidth "
            "RETURN h.name AS name, h.cpu_capacity - h.available_cpu AS cpu, "
            "h.memory_capacity - h.available_memory AS memory, bandwidth"
        )
        used = {row["name"]: (row["cpu"], row["memory"], round(row["bandwidth"], 6)) for row in rows}
        self.assertEqual(len(used), 12)
        return {name: amounts for name, amounts in used.items() if any(amounts)}

    def test_reservations_are_saved_and_released_by_the_next_workflow(self):
        nodes = [
            {"id": 0, "name": "Large", "cpu": 90, "memory": 900, "bandwidth": 200},
            {"id": 1, "name": "Impossible", "cpu": 5000},
            {"id": 2, "name": "Default"},
        ]
        output = self.run_nodes(nodes, "--place")
        self.assertIn("Placed 2 of 3 ServiceNodes", output)
        self.assertEqual(output.count("[Placement Warning]"), 1)
        self.assertIn("Node 1 (Impossible) was not placed: no host has 5000.0 CPU", output)

        bindings = self.query(
            "MATCH (s:ServiceNode)-[m:MAPPED_TO]->(h:NetworkNode) RETURN s.name AS service, h.name AS host, "
            "m.cpu AS cpu, m.memory AS memory, m.bandwidth AS bandwidth ORDER BY s.id"
        )
        self.assertEqual([b["service"] for b in bindings], ["Large", "Default"])
        reserved = {b["host"]: (b["cpu"], b["memory"], round(b["bandwidth"], 6)) for b in bindings}
        self.assertEqual(sorted(reserved.values()), [(15.0, 128.0, 110.0), (90.0, 900.0, 220.0)])
        self.assertEqual(self.used(), reserved)

        # Without --place the hosts stay, but nothing runs on them any more.
        self.run_nodes(nodes[2:])
        self.assertEqual(self.used(), {})

    def test_bundled_workflow_is_placed_like_the_published_benchmark(self):
        results = json.loads((ROOT / "scripts" / "usecase_eo_results.json").read_text(encoding="utf-8"))
        placements = results["mojo_policy_placement"]["CARBON_AWARE"]["placements"]
        self.run_file("workflows/carbon_aware_eo.yaml", "--place")
        rows = self.query(
            "MATCH (s:ServiceNode)-[:MAPPED_TO]->(h:NetworkNode) RETURN s.name AS service, h.name AS host ORDER BY s.id"
        )
        self.assertEqual(
            [(row["service"], row["host"]) for row in rows], [(p["service_name"], p["city"]) for p in placements],
        )


if __name__ == "__main__":
    unittest.main()
