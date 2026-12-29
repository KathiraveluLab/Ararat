"""A worker that loses a claim or its database connection gives up as little as possible and carries on."""

import os
import subprocess
import time
import unittest

import test_neo4j_worker_recovery as recovery  # The class itself would be collected as a test here, too.
from database_proxy import DatabaseProxy
from test_neo4j_worker_recovery import MOJO, ROOT, URI

COMMIT = b"\x00\x02\xb0\x12\x00\x00"  # The COMMIT message of the Bolt protocol, with its chunk framing.
CLAIM = b"n.claim_token = $claim_token, "


@unittest.skipUnless(MOJO and URI, "requires Mojo and an empty, disposable Neo4j")
class TestWorkerInterruptions(unittest.TestCase):
    setUpClass = classmethod(recovery.TestWorkerRecovery.setUpClass.__func__)
    setUp = recovery.TestWorkerRecovery.setUp
    query = recovery.TestWorkerRecovery.query
    node = recovery.TestWorkerRecovery.node
    expire = recovery.TestWorkerRecovery.expire
    executions = recovery.TestWorkerRecovery.executions
    wait_for = recovery.TestWorkerRecovery.wait_for
    stop = staticmethod(recovery.TestWorkerRecovery.stop)

    def service(self, name, body="", waits=False):
        """A service that notes each start in <name>.starts and, if it waits, runs until <name>.release exists."""
        script = self.scratch / f"{name}.py"
        wait = (
            f"release = Path({str(self.scratch / (name + '.release'))!r})\n"
            "until = time.monotonic() + 40\n"
            "while not release.exists() and time.monotonic() < until:\n"
            "    time.sleep(0.02)\n"
        )
        script.write_text(
            "from pathlib import Path\nimport time\n"
            f"with open({str(self.scratch / (name + '.starts'))!r}, 'a') as starts:\n"
            "    starts.write('start\\n')\n"
            + (wait if waits else "") + body + f"\nprint('{name} output')\n",
            encoding="utf-8",
        )
        return str(script)

    def starts(self, name):
        path = self.scratch / f"{name}.starts"
        return len(path.read_text().splitlines()) if path.exists() else 0

    def release(self, name):
        (self.scratch / f"{name}.release").touch()

    def seed(self, *images, chain=False, replay=False):
        """Independent nodes N0, N1, ... or a chain of them."""
        for node_id, image in enumerate(images):
            self.query(
                "CREATE (:ServiceNode {id: $id, name: $name, status: 'PENDING', platform: 'local', "
                "image: $image, retry_on_worker_loss: $replay})",
                id=node_id, name=f"N{node_id}", image=image, replay=replay,
            )
            if chain and node_id > 0:
                self.query(
                    "MATCH (a:ServiceNode {id: $id - 1}), (b:ServiceNode {id: $id}) "
                    "CREATE (a)-[:OUTFLOW]->(:Hyperedge {id: $id, label: 'NEXT', status: 'IDLE', "
                    "is_blocking: true, ack_status: 'NONE'})-[:INFLOW]->(b)", id=node_id,
                )

    def proxy(self):
        proxy = DatabaseProxy(URI)
        self.addCleanup(proxy.cut)
        return proxy

    def worker(self, *arguments, uri=URI):
        """Start `main.mojo --resume`, or main.mojo with other arguments."""
        log = self.scratch / "worker.log"
        with log.open("w", encoding="utf-8") as output:
            process = subprocess.Popen(
                [MOJO, "main.mojo", *map(str, arguments or ("--resume",))], cwd=ROOT,
                stdout=output, stderr=subprocess.STDOUT, text=True,
                env=dict(os.environ, NEO4J_URI=uri, NEO4J_USER=self.user, NEO4J_PASSWORD=self.password,
                         PYTHONUNBUFFERED="1"),
            )
        self.addCleanup(self.stop, process)
        return process, log

    def test_worker_runs_the_other_nodes_after_losing_a_claim(self):
        self.seed(self.service("slow", waits=True), self.service("other"))
        worker, log = self.worker("--resume", "--lease-ms", 1500)
        self.wait_for(lambda: self.starts("slow"), "the first service did not start", timeout=40)
        self.expire()
        self.assertNotEqual(worker.wait(timeout=30), 0, log.read_text())  # The lost node is a failure.
        self.assertIn("Gave up Node 0 :: N0: Worker claim expired during service execution", log.read_text())
        self.assertEqual(self.node(0)["status"], "FAILED")
        self.assertEqual(self.executions(0)[0]["reason"], "worker_lost")
        self.assertEqual(self.node(1)["status"], "COMPLETED")
        self.assertEqual(self.executions(0)[0]["worker"], self.executions(1)[0]["worker"])

    def test_normal_run_replays_the_node_it_lost(self):
        workflow = self.scratch / "workflow.yaml"
        workflow.write_text(
            "nodes:\n"
            f"  - {{id: 0, name: N0, platform: local, image: {self.service('slow', waits=True)}, retry_on_worker_loss: true}}\n"
            f"  - {{id: 1, name: N1, platform: local, image: {self.service('after')}}}\n"
            "edges:\n  - {id: 1, label: NEXT, source: 0, destinations: [1]}\n", encoding="utf-8",
        )
        worker, log = self.worker(workflow, "--backend", "neo4j", "--lease-ms", 1500)
        self.wait_for(lambda: self.starts("slow"), "the service did not start", timeout=40)
        self.expire()
        self.wait_for(lambda: self.starts("slow") == 2, "the lost node was not replayed")
        self.release("slow")
        self.assertEqual(worker.wait(timeout=30), 0, log.read_text())
        self.assertEqual([row["reason"] for row in self.executions(0)], ["worker_lost", ""])
        self.assertEqual(self.node(1)["status"], "COMPLETED")

    def test_outage_longer_than_the_lease_ends_only_that_attempt(self):
        self.seed(self.service("slow", waits=True), self.service("other"))
        proxy = self.proxy()
        worker, log = self.worker("--resume", "--lease-ms", 1500, uri=proxy.uri)
        self.wait_for(lambda: self.starts("slow"), "the first service did not start", timeout=40)
        proxy.cut()
        self.wait_for(lambda: "No connection to Neo4j" in log.read_text(), "the worker did not wait")
        self.assertIn("Gave up Node 0 :: N0: Worker claim could not be renewed", log.read_text())
        proxy.restore()
        worker.wait(timeout=30)
        self.assertIn("Neo4j is reachable again.", log.read_text())
        self.assertEqual(self.node(0)["failure_reason"], "worker_lost")
        self.assertEqual(self.node(1)["status"], "COMPLETED")
        self.assertEqual(self.starts("slow"), 1)

    def test_finished_result_is_saved_after_an_outage(self):
        for name, body, status in (("good", "", "COMPLETED"), ("bad", "raise SystemExit('broken sensor')", "FAILED")):
            with self.subTest(status):
                self.query("MATCH (n) DETACH DELETE n")
                self.seed(self.service(name, body, waits=True))
                proxy = self.proxy()
                worker, log = self.worker("--resume", "--lease-ms", 20_000, uri=proxy.uri)
                self.wait_for(lambda: self.starts(name), "the service did not start", timeout=40)
                proxy.cut()
                self.release(name)
                self.wait_for(lambda: "Could not save the result of Node 0" in log.read_text() or
                              "Could not renew worker claim" in log.read_text(), "the outage was not noticed")
                time.sleep(0.5)
                proxy.restore()
                worker.wait(timeout=40)
                self.assertEqual(self.node(0)["status"], status, log.read_text())
                self.assertEqual(len(self.executions(0)), 1)
                self.assertEqual(self.starts(name), 1 if status == "COMPLETED" else 3)

    def test_saved_result_is_recognized_when_the_reply_is_lost(self):
        self.seed(self.service("first", waits=True), self.service("second"), chain=True)
        proxy = self.proxy()
        worker, log = self.worker("--resume", uri=proxy.uri)
        self.wait_for(lambda: self.starts("first"), "the service did not start", timeout=40)
        proxy.lose_reply_to = COMMIT
        self.release("first")
        self.assertEqual(worker.wait(timeout=40), 0, log.read_text())
        self.assertEqual(proxy.replies_lost, 1)
        self.assertNotIn("Gave up", log.read_text())
        for node_id in (0, 1):
            self.assertEqual([row["status"] for row in self.executions(node_id)], ["COMPLETED"])

    def test_claim_is_taken_up_when_the_reply_is_lost(self):
        self.seed(self.service("only"))
        proxy = self.proxy()
        proxy.lose_reply_to = CLAIM
        worker, log = self.worker("--resume", uri=proxy.uri)
        self.assertEqual(worker.wait(timeout=40), 0, log.read_text())
        self.assertEqual(proxy.replies_lost, 1)
        self.assertEqual([row["status"] for row in self.executions(0)], ["COMPLETED"])
        self.assertEqual(self.starts("only"), 1)

    def test_json_input_is_kept_when_the_reply_to_a_claim_is_lost(self):
        copy = "import shutil, sys\nshutil.copy(sys.argv[sys.argv.index('--json-in') + 1], sys.argv[-1])"
        self.seed(self.service("producer"), self.service("consumer", copy), chain=True)
        self.query("MATCH (n:ServiceNode) SET n.json_io = true")
        self.query("MATCH (n:ServiceNode {id: 0}) SET n.status = 'COMPLETED', n.json_output = '{\"rate\": 7}', "
                   "n.json_execution_id = 'earlier'")
        self.query("MATCH (e:Hyperedge) SET e.status = 'ACTIVE'")
        proxy = self.proxy()
        proxy.lose_reply_to = CLAIM
        worker, log = self.worker("--resume", uri=proxy.uri)
        self.assertEqual(worker.wait(timeout=40), 0, log.read_text())
        self.assertEqual(proxy.replies_lost, 1)
        consumer = self.query("MATCH (n:ServiceNode {id: 1}) RETURN n.json_output AS output, "
                              "n.json_input_executions AS inputs")[0]
        self.assertEqual(consumer, {"output": '{"rate": 7}', "inputs": ["earlier"]})
        self.assertEqual(self.starts("consumer"), 1)

    def test_worker_exits_when_the_database_stays_away(self):
        self.seed(self.service("slow", waits=True))
        proxy = self.proxy()
        worker, log = self.worker("--resume", "--lease-ms", 900, "--reconnect-ms", 1000, uri=proxy.uri)
        self.wait_for(lambda: self.starts("slow"), "the service did not start", timeout=40)
        proxy.cut()
        self.assertNotEqual(worker.wait(timeout=20), 0)
        self.assertIn("Neo4j did not come back within 1000 ms", log.read_text())

    def test_error_that_is_not_an_outage_still_ends_the_worker(self):
        self.seed(self.service("one"), self.service("two"), self.service("three"), self.service("four"))
        self.query("CREATE (:ExecutionRecord {status: 'COMPLETED'})")
        self.query("CREATE CONSTRAINT interruption_test FOR (r:ExecutionRecord) REQUIRE r.status IS UNIQUE")
        self.addCleanup(lambda: self.query("DROP CONSTRAINT interruption_test IF EXISTS"))
        worker, log = self.worker("--resume")
        self.assertNotEqual(worker.wait(timeout=40), 0)
        self.assertIn("already exists with label `ExecutionRecord`", log.read_text())
        # Three nodes, in no set order, with three attempts each to save the result.
        self.assertEqual(log.read_text().count("Could not save the result of Node "), 6)
        self.assertEqual(sum(self.starts(name) for name in ("one", "two", "three", "four")), 3)


if __name__ == "__main__":
    unittest.main()
