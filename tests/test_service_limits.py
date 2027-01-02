"""
Services with timeout_seconds, max_attempts and retry_delay_seconds. The live tests need an empty,
disposable Neo4j in ARARAT_RECOVERY_TEST_URI, like those in test_neo4j_worker_recovery.py.
"""

import json
import os
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory
import unittest

import test_neo4j_worker_recovery as recovery  # The class itself would be collected as a test here, too.
from test_neo4j_worker_recovery import MOJO, ROOT, URI

HANG = "time.sleep(30)"


class ServiceTest(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.scratch = Path(directory.name)

    def service(self, name, body):
        """A service that notes when each attempt starts. The body may use `attempt`, counted from 1."""
        starts = self.scratch / f"{name}.starts"
        script = self.scratch / f"{name}.py"
        script.write_text(
            "import sys, time\nfrom pathlib import Path\n"
            f"starts = Path({str(starts)!r})\n"
            "with starts.open('a') as file:\n"
            "    file.write(f'{time.monotonic()}\\n')\n"
            "attempt = len(starts.read_text().splitlines())\n"
            f"{body}\nprint('{name} output')\n", encoding="utf-8",
        )
        return str(script)

    def starts(self, name):
        path = self.scratch / f"{name}.starts"
        return [float(line) for line in path.read_text().splitlines()] if path.exists() else []

    def pauses(self, name):
        starts = self.starts(name)
        return [after - before for before, after in zip(starts, starts[1:])]

    def fusion_with_a_sensor_that_hangs(self):
        """The bundled sensor workflow, in which one of the two primary sensors never answers."""
        import yaml

        data = yaml.safe_load((ROOT / "workflows" / "multisource_fusion.yaml").read_text(encoding="utf-8"))
        self.assertLessEqual(data["service_defaults"]["timeout_seconds"], 120, "the bundled sensors have no time limit")
        data["service_defaults"]["timeout_seconds"] = 3  # Enough for the sensors that work.
        data["nodes"][1]["image"] = self.service("radar", HANG)
        path = self.scratch / "fusion.yaml"
        path.write_text(json.dumps(data), encoding="utf-8")
        return path

    def assert_backup_took_over(self, output):
        self.assertIn("Node 1 (Primary Radar Sensor) failed", output)
        self.assertEqual(len(self.starts("radar")), 2)
        alerts = [json.loads(line) for line in output.splitlines() if line.startswith('{"agent": "multisource_fusion_alert"')]
        self.assertEqual(len(alerts), 2, output)  # The fusion engine and the broadcaster.
        for alert in alerts:
            self.assertLessEqual({"thermal", "acoustic"}, set(alert["sensors"]))
            self.assertNotIn("radar", alert["sensors"])

    def workflow(self, nodes, edges=()):
        nodes = [{"id": i, "name": f"N{i}", "platform": "local", **node} for i, node in enumerate(nodes)]
        path = self.scratch / "workflow.yaml"  # JSON is YAML as well.
        path.write_text(json.dumps({"nodes": nodes, "edges": list(edges)}), encoding="utf-8")
        return path

    def run_mojo(self, *arguments, **environment):
        process = subprocess.run(
            [MOJO, "-I", str(ROOT), *map(str, arguments)], cwd=ROOT, env=dict(os.environ, **environment),
            capture_output=True, text=True, timeout=90,
        )
        return process.returncode, process.stdout + process.stderr


@unittest.skipUnless(MOJO, "requires Mojo")
class TestLauncherLimits(ServiceTest):
    def launch(self, backend, script, *, timeout_ms=0, attempts=3, delay_ms=0, lease_ms=900, replies="ok"):
        code, output = self.run_mojo(
            ROOT / "tests" / "launcher_probe.mojo", backend, "local", script, lease_ms, replies,
            timeout_ms, attempts, delay_ms,
        )
        self.assertEqual(code, 0, output)
        return output

    def test_attempt_that_hangs_is_followed_by_the_next(self):
        for backend in ("memory", "neo4j"):
            with self.subTest(backend):
                script = self.service(backend, f"if attempt == 1:\n    {HANG}")
                output = self.launch(backend, script, timeout_ms=1_000)
                self.assertIn("Attempt 1/3 failed: timed out after 1 s\n", output)
                self.assertIn(f"RESULT True {backend} output", output)
                self.assertEqual(len(self.starts(backend)), 2)

    def test_reason_is_that_of_the_last_attempt(self):
        for name, body, reason in (
            ("hangs", f"if attempt == 1:\n    raise SystemExit(4)\n{HANG}", "timed_out"),
            ("fails", f"if attempt == 1:\n    {HANG}\nraise SystemExit(4)", "service_failed"),
        ):
            with self.subTest(name):
                output = self.launch("neo4j", self.service(name, body), timeout_ms=1_000, attempts=2)
                self.assertIn(f"\nREASON {reason}\n", output)
                self.assertIn("Attempt 1/2 failed: ", output)

    def test_max_attempts_replaces_the_usual_three(self):
        for backend in ("memory", "neo4j"):
            for attempts, message in ((1, "The only attempt failed"), (5, "All 5 attempts failed")):
                with self.subTest(backend=backend, attempts=attempts):
                    name = f"{backend}{attempts}"
                    output = self.launch(backend, self.service(name, "raise SystemExit(7)"), attempts=attempts)
                    self.assertEqual(len(self.starts(name)), attempts)
                    self.assertIn("ERROR: " + message, output)

    def test_delay_doubles_between_attempts(self):
        for backend in ("memory", "neo4j"):
            with self.subTest(backend):
                output = self.launch(backend, self.service(backend, "raise SystemExit(7)"), delay_ms=400, attempts=4)
                for pause, expected in zip(self.pauses(backend), (0.4, 0.8, 1.6), strict=True):
                    self.assertGreaterEqual(pause, expected)
                self.assertIn("Waiting 0.4 s before the next attempt", output)
                self.assertIn("Waiting 1.6 s before the next attempt", output)

    def test_claim_is_renewed_during_the_delay(self):
        script = self.service("busy", "if attempt == 1:\n    raise SystemExit(7)")
        output = self.launch("neo4j", script, delay_ms=2_000, lease_ms=600)
        waiting = output.split("Waiting 2 s")[1].split("Retry attempt")[0]
        self.assertGreaterEqual(waiting.count("RENEW ok"), 5, "the lease of 0.6 s would have run out")
        self.assertIn("RESULT True busy output", output)

    def test_claim_lost_during_the_delay_ends_the_attempts(self):
        output = self.launch(
            "neo4j", self.service("lost", "raise SystemExit(7)"), delay_ms=20_000, replies="ok,ok,lost",
        )
        self.assertIn("RAISED Worker claim expired", output)
        self.assertEqual(len(self.starts("lost")), 1)


@unittest.skipUnless(MOJO, "requires Mojo")
class TestMemoryWorkflow(ServiceTest):
    def test_settings_apply_to_their_own_node(self):
        workflow = self.workflow(
            [
                {"image": self.service("hangs", HANG), "timeout_seconds": 1.5, "max_attempts": 2},
                {"image": self.service("after", "")},
                {"image": self.service("slow", "time.sleep(2)")},
                {"image": self.service("fails", "raise SystemExit(7)")},
            ],
            [{"id": 1, "label": "NEXT", "source": 0, "destinations": [1]}],
        )
        code, output = self.run_mojo("main.mojo", workflow, "--iterations", 1)
        self.assertNotEqual(code, 0)
        self.assertIn("-> Node 0 (N0) failed in iteration 1: timed out after 1.5 s", output)
        counts = {name: len(self.starts(name)) for name in ("hangs", "after", "slow", "fails")}
        self.assertEqual(counts, {"hangs": 2, "after": 0, "slow": 1, "fails": 3})

    def test_backup_cohort_takes_over_from_a_sensor_that_hangs(self):
        _, output = self.run_mojo("main.mojo", self.fusion_with_a_sensor_that_hangs(), "--iterations", 1)
        self.assert_backup_took_over(output)

    def test_timeout_covers_a_service_that_exchanges_json(self):
        body = f"if attempt == 1:\n    {HANG}\nopen(sys.argv[sys.argv.index('--json-out') + 1], 'w').write('1')"
        workflow = self.workflow([{"image": self.service("json", body), "json_io": True, "timeout_seconds": 1}])
        code, output = self.run_mojo("main.mojo", workflow, "--iterations", 1)
        self.assertEqual(code, 0, output)
        self.assertEqual(len(self.starts("json")), 2)


@unittest.skipUnless(MOJO and URI, "requires Mojo and an empty, disposable Neo4j")
class TestNeo4jWorkflow(ServiceTest):
    setUpClass = classmethod(recovery.TestWorkerRecovery.setUpClass.__func__)
    query = recovery.TestWorkerRecovery.query

    def setUp(self):
        super().setUp()
        self.addCleanup(lambda: self.query("MATCH (n) DETACH DELETE n"))

    def run_main(self, *arguments):
        return self.run_mojo(
            "main.mojo", *arguments, NEO4J_URI=URI, NEO4J_USER=self.user, NEO4J_PASSWORD=self.password,
        )

    def records(self, node_id):
        return self.query(
            "MATCH (:ServiceNode {id: $id})-[:EXECUTED]->(r) "
            "RETURN r.status AS status, r.failure_reason AS reason, r.failure_detail AS detail", id=node_id,
        )

    def test_timed_out_service_is_recorded_and_the_rest_runs(self):
        workflow = self.workflow(
            [
                {"image": self.service("hangs", HANG), "timeout_seconds": 1.5, "max_attempts": 2},
                {"image": self.service("after", "")},
                {"image": self.service("other", "")},
            ],
            [{"id": 1, "label": "NEXT", "source": 0, "destinations": [1]}],
        )
        code, output = self.run_main(workflow, "--backend", "neo4j")
        self.assertNotEqual(code, 0)
        self.assertIn("-> Node 0 (N0) failed: timed out after 1.5 s", output)
        self.assertEqual(
            self.records(0), [{"status": "FAILED", "reason": "timed_out", "detail": "timed out after 1.5 s"}],
        )
        self.assertEqual([len(self.starts(name)) for name in ("hangs", "after", "other")], [2, 0, 1])
        self.check_crate()

    def check_crate(self):
        from scripts.northbound_api import FAILURE_REASONS, get_provenance_neo4j

        crate = get_provenance_neo4j(self.driver)
        failed = [item for item in crate["@graph"] if item.get("ararat:failureReason")]
        self.assertEqual([item["ararat:failureReason"] for item in failed], ["timed_out"])
        self.assertIn(FAILURE_REASONS["timed_out"], json.dumps(failed))

    def test_backup_cohort_takes_over_from_a_sensor_that_hangs(self):
        # Ready nodes start in any order, so leave enough iterations for all six.
        _, output = self.run_main(self.fusion_with_a_sensor_that_hangs(), "--backend", "neo4j", "--iterations", 6)
        self.assert_backup_took_over(output)
        self.assertEqual([record["reason"] for record in self.records(1)], ["timed_out"])

    def test_settings_are_kept_for_a_resumed_run(self):
        workflow = self.workflow([
            {"image": self.service("first", "")},
            {"image": self.service("hangs", HANG), "timeout_seconds": 1, "max_attempts": 2, "retry_delay_seconds": 0.5},
        ], [{"id": 1, "label": "NEXT", "source": 0, "destinations": [1]}])  # Ready nodes start in any order.
        self.assertEqual(self.run_main(workflow, "--backend", "neo4j", "--iterations", 1)[0], 0)
        self.assertEqual(self.starts("hangs"), [])
        code, output = self.run_main("--resume")
        self.assertNotEqual(code, 0)
        self.assertIn("Attempt 2/2 failed: timed out after 1 s", output)
        self.assertGreaterEqual(self.pauses("hangs")[0], 1.5)

    def test_claim_outlives_a_delay_longer_than_the_lease(self):
        workflow = self.workflow([{
            "image": self.service("busy", "if attempt == 1:\n    raise SystemExit(7)"), "retry_delay_seconds": 4,
        }])
        self.assertEqual(self.run_main(workflow, "--backend", "neo4j", "--lease-ms", 1500)[0], 0)
        self.assertEqual([record["status"] for record in self.records(0)], ["COMPLETED"])
        self.assertEqual(len(self.starts("busy")), 2)

    def test_graph_stored_by_an_earlier_version_keeps_the_usual_limits(self):
        self.query(
            "CREATE (:ServiceNode {id: 0, name: 'Old', status: 'PENDING', platform: 'local', image: $image})",
            image=self.service("old", "raise SystemExit(7)"),
        )
        self.run_main("--resume")
        self.assertEqual(len(self.starts("old")), 3)


if __name__ == "__main__":
    unittest.main()
