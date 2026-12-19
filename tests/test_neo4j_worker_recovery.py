"""Regression tests for claim expiry, worker replay, and stale results."""

from concurrent.futures import ThreadPoolExecutor
import os
from pathlib import Path
import shutil
import subprocess
from tempfile import TemporaryDirectory
import time
import unittest


ROOT = Path(__file__).resolve().parents[1]
MOJO = shutil.which("mojo")
URI = os.getenv("ARARAT_RECOVERY_TEST_URI")


@unittest.skipUnless(MOJO, "requires Mojo")
class TestReplayConfiguration(unittest.TestCase):
    def test_yaml_replay_requires_a_boolean(self):
        content = (
            "nodes:\n"
            "  - {id: 0, name: Producer, retry_on_worker_loss: 'true'}\n"
            "edges: []\n"
        )
        with TemporaryDirectory() as scratch:
            path = Path(scratch) / "invalid.yaml"
            path.write_text(content, encoding="utf-8")
            process = subprocess.run(
                [MOJO, "main.mojo", str(path)], cwd=ROOT,
                capture_output=True, text=True, timeout=45,
            )
        self.assertNotEqual(process.returncode, 0)
        self.assertIn("field 'retry_on_worker_loss' must be true or false", process.stdout + process.stderr)


@unittest.skipUnless(MOJO and URI, "requires Mojo and an empty, disposable Neo4j")
class TestWorkerRecovery(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from neo4j import GraphDatabase

        cls.probe = ROOT / "tests" / "worker_lease_probe.mojo"
        cls.user = os.getenv("ARARAT_RECOVERY_TEST_USER", "neo4j")
        cls.password = os.environ["ARARAT_RECOVERY_TEST_PASSWORD"]
        cls.driver = GraphDatabase.driver(URI, auth=(cls.user, cls.password), warn_notification_severity=None)
        cls.addClassCleanup(cls.driver.close)
        with cls.driver.session() as session:
            if session.run("MATCH (n) RETURN n LIMIT 1").single() is not None:
                raise RuntimeError("ARARAT_RECOVERY_TEST_URI must point to an empty, disposable database")

    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.scratch = Path(directory.name)
        self.addCleanup(lambda: self.query("MATCH (n) DETACH DELETE n"))

    def query(self, cypher, **parameters):
        with self.driver.session() as session:
            return session.run(cypher, parameters).data()

    def seed(self, *, replay=False, image="", child_status="PENDING"):
        self.query(
            "CREATE (a:ServiceNode {id: 0, name: 'Producer', status: 'PENDING', "
            "platform: $platform, image: $image, retry_on_worker_loss: $replay}) "
            "CREATE (b:ServiceNode {id: 1, name: 'Consumer', status: $child_status, "
            "platform: '', image: ''}) "
            "CREATE (a)-[:OUTFLOW]->(:Hyperedge {id: 7, label: 'DATA', status: 'IDLE', "
            "is_blocking: true, ack_status: 'NONE'})-[:INFLOW]->(b) "
            "CREATE (:ControlPolicy {id: 'active', policy: 'CARBON_AWARE'})",
            replay=replay, image=image, platform="local" if image else "", child_status=child_status,
        )

    def command(self, operation, *arguments, lease_ms=20_000):
        return [MOJO, "-I", str(ROOT), str(self.probe), operation, str(lease_ms), *map(str, arguments)]

    def invoke(self, operation, *arguments, lease_ms=20_000, check=True):
        result = subprocess.run(
            self.command(operation, *arguments, lease_ms=lease_ms), cwd=ROOT,
            capture_output=True, text=True, timeout=45,
        )
        if check:
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        return result

    def launch(self, operation, *arguments, lease_ms):
        log = self.scratch / f"{operation}.log"
        with log.open("w", encoding="utf-8") as output:
            process = subprocess.Popen(
                self.command(operation, *arguments, lease_ms=lease_ms), cwd=ROOT,
                stdout=output, stderr=subprocess.STDOUT, text=True,
            )
        self.addCleanup(self.stop, process)
        return process, log

    @staticmethod
    def stop(process):
        if process.poll() is None:
            process.kill()
        return process.wait(timeout=15)

    def wait_for(self, condition, message, timeout=20):
        until = time.monotonic() + timeout
        while time.monotonic() < until:
            result = condition()
            if result:
                return result
            time.sleep(0.04)
        self.fail(message)

    def node(self, node_id=0):
        return self.query("MATCH (n:ServiceNode {id: $id}) RETURN properties(n) AS n", id=node_id)[0]["n"]

    def claim(self, worker="worker", *, lease_ms=20_000):
        output = self.invoke("claim", worker, lease_ms=lease_ms).stdout
        return next(line.split()[2] for line in output.splitlines() if line.startswith("CLAIM 0 "))

    def expire(self, node_id=0):
        self.query("MATCH (n:ServiceNode {id: $id}) SET n.claim_expires_ms = 0", id=node_id)

    def executions(self, node_id=0):
        return self.query(
            "MATCH (:ServiceNode {id: $id})-[:EXECUTED]->(r) "
            "RETURN r.worker_id AS worker, r.status AS status, coalesce(r.failure_reason, '') AS reason, "
            "r.policy AS policy ORDER BY r.timestamp_utc",
            id=node_id,
        )

    def edge(self):
        return self.query("MATCH (e:Hyperedge {id: 7}) RETURN e.status AS status, e.ack_status AS ack")[0]

    def load(self, *labels):
        """Start loading a chain of nodes joined by hyperedges with these labels."""
        path = self.scratch / "workflow.yaml"
        path.write_text(
            "nodes:\n"
            + "".join(f"  - {{id: {i}, name: N{i}}}\n" for i in range(len(labels) + 1))
            + "edges:\n"
            + "".join(
                f"  - {{id: {i}, label: {label}, source: {i}, destinations: [{i + 1}], is_blocking: 1}}\n"
                for i, label in enumerate(labels)
            ),
            encoding="utf-8",
        )
        process = subprocess.Popen(
            [MOJO, "main.mojo", str(path), "--backend", "neo4j", "--iterations", "0"],
            cwd=ROOT, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
            env=dict(os.environ, NEO4J_URI=URI, NEO4J_USER=self.user, NEO4J_PASSWORD=self.password),
        )
        self.addCleanup(process.stdout.close)
        self.addCleanup(self.stop, process)
        return process

    def require_unique_labels(self):
        self.query("CREATE CONSTRAINT workflow_load_test FOR (e:Hyperedge) REQUIRE e.label IS UNIQUE")
        self.addCleanup(lambda: self.query("DROP CONSTRAINT workflow_load_test IF EXISTS"))

    def test_nodes_stay_hidden_until_the_whole_workflow_is_loaded(self):
        loader = self.load("FIRST")
        self.assertEqual(loader.wait(timeout=45), 0)
        self.query("MATCH (n) DETACH DELETE n")
        self.require_unique_labels()

        # An uncommitted hyperedge with the same label pauses the loader at its second edge.
        with self.driver.session() as session, session.begin_transaction() as blocker:
            blocker.run("CREATE (:Hyperedge {label: 'SECOND'})").consume()
            loader = self.load("FIRST", "SECOND")
            self.wait_for(
                lambda: self.query("SHOW TRANSACTIONS YIELD status WHERE status STARTS WITH 'Blocked' RETURN status"),
                "loader did not reach the second hyperedge",
            )
            visible = self.query("MATCH (n:ServiceNode) RETURN n.id AS id ORDER BY id")
            blocker.rollback()

        self.assertEqual(loader.wait(timeout=45), 0)
        self.assertEqual(visible, [])
        self.assertIn("CLAIM 0 ", self.invoke("claim", "worker").stdout)

    def test_failed_load_keeps_the_saved_workflow(self):
        self.seed()
        self.invoke("run", "worker")
        self.require_unique_labels()
        loader = self.load("SAME", "SAME")
        output, _ = loader.communicate(timeout=45)
        self.assertNotEqual(loader.returncode, 0)
        self.assertIn("ConstraintValidationFailed", output)
        self.assertEqual(
            self.query("MATCH (n:ServiceNode) RETURN n.name AS name, n.status AS status ORDER BY n.id"),
            [{"name": "Producer", "status": "COMPLETED"}, {"name": "Consumer", "status": "PENDING"}],
        )
        self.assertEqual(self.edge(), {"status": "ACTIVE", "ack": "CONFIRMED"})
        self.assertEqual(len(self.executions()), 1)

    def test_killed_worker_blocks_dependents_and_records_failure_without_replay(self):
        self.seed()
        worker, log = self.launch("hold", "crashed", lease_ms=1_500)
        self.wait_for(lambda: "CLAIM 0 " in log.read_text(), "worker did not claim a node")
        self.assertEqual(self.stop(worker), -9)
        self.wait_for(
            lambda: self.query(
                "MATCH (n:ServiceNode {id: 0}) WHERE n.claim_expires_ms <= datetime.realtime().epochMillis RETURN n"
            ),
            "abandoned claim did not expire",
        )
        self.assertIn("RECOVERED 1", self.invoke("recover").stdout)
        self.assertIn("RECOVERED 0", self.invoke("recover").stdout)
        self.assertIn("REPORT False", self.invoke("report").stdout)
        self.assertEqual(self.node()["status"], "FAILED")
        self.assertNotIn("claim_token", self.node())
        self.assertEqual(self.node(1)["status"], "BLOCKED")
        self.assertEqual(self.edge(), {"status": "IDLE", "ack": "NONE"})
        self.assertEqual(self.executions(), [{
            "worker": "crashed", "status": "FAILED", "reason": "worker_lost", "policy": "CARBON_AWARE",
        }])

    def test_two_recovery_workers_only_reschedule_once(self):
        self.seed(replay=True)
        self.claim("crashed")
        self.expire()
        with ThreadPoolExecutor(max_workers=2) as pool:
            recovered = list(pool.map(lambda _: self.invoke("recover").stdout, range(2)))
        self.assertEqual(sum("RECOVERED 1" in output for output in recovered), 1)
        self.assertEqual(self.node()["status"], "PENDING")
        self.assertEqual(self.node()["crash_replays"], 1)
        self.assertEqual(len(self.executions()), 1)
        self.assertIn("RAN True", self.invoke("run", "replacement").stdout)
        self.assertEqual(self.node()["status"], "COMPLETED")
        self.assertEqual(self.node()["crash_replays"], 0)
        self.assertEqual(self.edge(), {"status": "ACTIVE", "ack": "CONFIRMED"})
        self.assertEqual([row["worker"] for row in self.executions()], ["crashed", "replacement"])

    def test_old_token_cannot_renew_complete_or_fail_a_replacement(self):
        self.seed(replay=True)
        old = self.claim("same-worker-name")
        self.expire()
        self.assertIn("RECOVERED 1", self.invoke("recover").stdout)
        current = self.claim("same-worker-name", lease_ms=90_000)
        self.assertNotEqual(old, current)
        self.assertIn("RENEWED False", self.invoke("renew", 0, old).stdout)
        self.assertIn("COMPLETED False", self.invoke("complete", 0, old).stdout)
        self.assertIn("FAILED False", self.invoke("fail", 0, old).stdout)
        self.assertEqual(self.node()["claim_token"], current)
        self.assertEqual(self.edge(), {"status": "IDLE", "ack": "NONE"})
        self.assertEqual(len(self.executions()), 1)
        self.assertIn("COMPLETED True", self.invoke("complete", 0, current).stdout)
        self.assertIn("COMPLETED False", self.invoke("complete", 0, current).stdout)
        self.assertEqual(self.node()["last_output"], "test output")
        self.assertEqual(len(self.executions()), 2)

    def test_expired_token_cannot_be_renewed_before_a_recovery_worker_runs(self):
        self.seed()
        token = self.claim()
        self.expire()
        self.assertIn("RENEWED False", self.invoke("renew", 0, token).stdout)
        self.assertIn("COMPLETED False", self.invoke("complete", 0, token).stdout)
        self.assertIn("FAILED False", self.invoke("fail", 0, token).stdout)
        self.assertEqual(self.node()["claim_expires_ms"], 0)
        self.assertEqual(self.executions(), [])

    def test_opted_in_node_fails_after_a_second_worker_loss(self):
        self.seed(replay=True)
        for worker in ("first", "second"):
            self.claim(worker)
            self.expire()
            self.assertIn("RECOVERED 1", self.invoke("recover").stdout)
        self.assertEqual(self.node()["status"], "FAILED")
        self.assertEqual(self.node(1)["status"], "BLOCKED")
        self.assertEqual([row["reason"] for row in self.executions()], ["worker_lost", "worker_lost"])

    def test_monitor_renews_long_running_service(self):
        script = self.scratch / "service.py"
        release = self.scratch / "release"
        script.write_text(
            "from pathlib import Path\nimport time\n"
            f"release = Path({str(release)!r})\n"
            "deadline = time.monotonic() + 30\n"
            "while not release.exists() and time.monotonic() < deadline:\n"
            "    time.sleep(0.02)\n"
            "if not release.exists():\n"
            "    raise SystemExit('service timed out')\n"
            "print('service output')\n",
            encoding="utf-8",
        )
        self.seed(image=str(script))
        lease_ms = 1_800
        worker, log = self.launch("run", "healthy", lease_ms=lease_ms)

        def deadline():
            return self.node().get("claim_expires_ms")

        initial = self.wait_for(deadline, "worker never claimed the service")
        self.wait_for(
            lambda: (deadline() or 0) > initial + lease_ms,
            "worker did not renew its claim beyond the initial lease",
        )
        self.assertEqual(self.node()["status"], "RUNNING")
        release.touch()
        self.assertEqual(worker.wait(timeout=20), 0, log.read_text())
        self.assertIn("RAN True", log.read_text())
        self.assertEqual(self.node()["last_output"], "service output")
        self.assertEqual(len(self.executions()), 1)

    def test_service_failure_keeps_launcher_retries_separate_from_worker_replay(self):
        script = self.scratch / "failing_service.py"
        attempts = self.scratch / "attempts.txt"
        script.write_text(
            "from pathlib import Path\n"
            f"attempts = Path({str(attempts)!r})\n"
            "with attempts.open('a', encoding='utf-8') as counter:\n"
            "    counter.write('attempt\\n')\n"
            "raise SystemExit(1)\n",
            encoding="utf-8",
        )
        self.seed(replay=True, image=str(script))
        self.assertIn("RAN False", self.invoke("run", "healthy-worker").stdout)
        self.assertEqual(attempts.read_text().splitlines(), ["attempt"] * 3)
        self.assertEqual(self.node()["status"], "FAILED")
        self.assertEqual(self.node(1)["status"], "BLOCKED")
        self.assertEqual(self.executions(), [{
            "worker": "healthy-worker", "status": "FAILED", "reason": "service_failed",
            "policy": "CARBON_AWARE",
        }])
        self.assertIn("RECOVERED 0", self.invoke("recover").stdout)

    def test_legacy_running_node_is_reported_without_automatic_replay(self):
        self.seed(replay=True)
        self.query(
            "MATCH (n:ServiceNode {id: 0}) SET n.status = 'RUNNING', n.claimed_by = 'old-worker'"
        )
        self.assertIn("RECOVERED 0", self.invoke("recover").stdout)
        report = self.invoke("report").stdout
        self.assertIn("REPORT False", report)
        self.assertIn("abandoned or untracked worker claim", report)
        self.assertEqual(self.node()["status"], "RUNNING")
        self.assertEqual(self.node(1)["status"], "PENDING")

    def test_failure_does_not_block_work_that_already_started(self):
        self.seed(child_status="RUNNING")
        self.claim()
        self.expire()
        self.assertIn("RECOVERED 1", self.invoke("recover").stdout)
        self.assertEqual(self.node(1)["status"], "RUNNING")

    def test_failed_provenance_write_rolls_back_completion_and_edge_activation(self):
        self.seed()
        token = self.claim()
        self.query("CREATE (:ExecutionRecord {node_id: 0})")
        self.query("CREATE CONSTRAINT worker_recovery_record_test FOR (r:ExecutionRecord) REQUIRE r.node_id IS UNIQUE")
        self.addCleanup(lambda: self.query("DROP CONSTRAINT worker_recovery_record_test IF EXISTS"))
        result = self.invoke("complete", 0, token, check=False)
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(self.node()["status"], "RUNNING")
        self.assertEqual(self.node()["claim_token"], token)
        self.assertEqual(self.edge(), {"status": "IDLE", "ack": "NONE"})
        self.assertEqual(self.executions(), [])

    def test_resume_waits_for_expiry_and_preserves_saved_graph(self):
        self.seed(replay=True)
        self.claim("old", lease_ms=5_000)
        result = subprocess.run(
            [MOJO, "main.mojo", "--resume", "--iterations", "2", "--lease-ms", "1000"],
            cwd=ROOT, capture_output=True, text=True, timeout=45,
            env=dict(os.environ, NEO4J_URI=URI, NEO4J_USER=self.user, NEO4J_PASSWORD=self.password),
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(self.node()["status"], "COMPLETED")
        self.assertEqual(self.node(1)["status"], "COMPLETED")
        self.assertEqual([row["worker"] for row in self.executions()], ["old", "cli-worker"])
        self.assertEqual(self.executions(1)[0]["policy"], "CARBON_AWARE")


if __name__ == "__main__":
    unittest.main()
