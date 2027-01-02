"""
Several workers that want the same tasks and hyperedges at the same moment. Needs mojo with a C compiler and an empty,
disposable Neo4j, like the tests in test_neo4j_worker_recovery.py.
"""

import os
import subprocess
import time
from tempfile import TemporaryDirectory
from pathlib import Path
import unittest

import test_neo4j_worker_recovery as recovery  # The class itself would be collected as a test here, too.
from database_proxy import DatabaseProxy
from test_neo4j_worker_recovery import MOJO, ROOT, URI

WORKERS = 6
FIND_EXPIRED = b"RETURN n.id AS id, n.claim_token AS token"


@unittest.skipUnless(MOJO and URI, "requires Mojo and an empty, disposable Neo4j")
class TestWorkerContention(unittest.TestCase):
    query = recovery.TestWorkerRecovery.query
    node = recovery.TestWorkerRecovery.node
    executions = recovery.TestWorkerRecovery.executions

    @classmethod
    def setUpClass(cls):
        recovery.TestWorkerRecovery.setUpClass.__func__(cls)
        directory = TemporaryDirectory()
        cls.addClassCleanup(directory.cleanup)
        cls.programs = Path(directory.name)
        for source in ("main.mojo", "scripts/version_probe.mojo", "tests/worker_lease_probe.mojo"):
            subprocess.run(
                [MOJO, "build", "-I", str(ROOT), str(ROOT / source), "-o", str(cls.programs / Path(source).stem)],
                cwd=ROOT, check=True, capture_output=True,
            )

    def setUp(self):
        self.addCleanup(self.query, "MATCH (n) DETACH DELETE n")

    def environment(self, uri=URI):
        return {
            **os.environ, "NEO4J_URI": uri, "NEO4J_USER": self.user, "NEO4J_PASSWORD": self.password,
            "ARARAT_RECOVERY_TEST_URI": uri,
        }

    def tasks(self, count):
        self.query(
            "UNWIND range(0, $count - 1) AS id CREATE (:ServiceNode {id: id, name: 'T' + id, status: 'PENDING', "
            "platform: '', image: ''})", count=count,
        )

    def edge(self, edge_id, sources, destinations):
        # One relationship after the other: Neo4j returns the newest first, so the order here decides what a worker
        # would lock first if it did not sort.
        self.query("CREATE (:Hyperedge {id: $id, label: 'E' + $id, status: 'IDLE', is_blocking: true, ack_status: 'NONE'})",
                   id=edge_id)
        for source in sources:
            self.query("MATCH (n:ServiceNode {id: $node}), (e:Hyperedge {id: $edge}) CREATE (n)-[:OUTFLOW]->(e)",
                       node=source, edge=edge_id)
        for destination in destinations:
            self.query("MATCH (n:ServiceNode {id: $node}), (e:Hyperedge {id: $edge}) CREATE (e)-[:INFLOW]->(n)",
                       node=destination, edge=edge_id)

    def start(self, program, *arguments, **options):
        """
        Starts a worker without waiting for its end. It writes to a file, because a pipe that nobody reads fills up, and
        then the worker stops in the middle of a task.
        """
        log = self.programs / f"log-{time.monotonic_ns()}"
        with log.open("w") as output:
            process = subprocess.Popen(
                [str(self.programs / program), *map(str, arguments)], cwd=ROOT, env=self.environment(), text=True,
                stdout=output, stderr=subprocess.STDOUT, **options,
            )
        process.log = log
        self.addCleanup(self.end, process)
        return process

    @staticmethod
    def end(process):
        recovery.TestWorkerRecovery.stop(process)
        if process.stdin:
            process.stdin.close()

    def finish(self, process, timeout=30):
        """What the worker printed. Fails if it does not end by itself."""
        process.wait(timeout=timeout)
        output = process.log.read_text()
        self.assertEqual(process.returncode, 0, output[-2000:])
        return output

    def drain(self, workers=WORKERS):
        """Lets workers that all use the same slot do the whole workflow. Returns what each printed and its tasks."""
        files = [self.programs / f"worker-{i}" for i in range(workers)]
        processes = [
            self.start("version_probe", "drain", 0, file, f"worker-{i}", stdin=subprocess.PIPE) for i, file in enumerate(files)
        ]
        for process in processes:
            deadline = time.monotonic() + 60
            while "READY\n" not in process.log.read_text():
                self.assertIsNone(process.poll(), "a worker ended before it was ready")
                self.assertLess(time.monotonic(), deadline, "a worker did not get ready")
                time.sleep(0.05)
        for process in processes:
            process.stdin.write("go\n")
            process.stdin.flush()
        outputs = [self.finish(process, timeout=120) for process in processes]
        return outputs, [int(file.read_text().split()[2]) for file in files]

    def assert_ran_once(self, count):
        rows = self.query(
            "MATCH (n:ServiceNode) RETURN n.id AS id, n.status AS status, "
            "[(n)-[:EXECUTED]->(r) | r.status] AS runs ORDER BY id"
        )
        self.assertEqual(rows, [{"id": i, "status": "COMPLETED", "runs": ["COMPLETED"]} for i in range(count)])

    def test_workers_in_the_same_slot_share_the_tasks(self):
        self.tasks(120)
        outputs, completed = self.drain()
        self.assert_ran_once(120)
        self.assertEqual(sum(completed), 120)
        self.assertGreater(sum(count > 0 for count in completed), 1, completed)
        self.assertNotIn("Could not save", "".join(outputs))

    def ready_order(self):
        """The order in which Neo4j returns the nodes. It is not always the order of creation, because it reuses places."""
        return [row["id"] for row in self.query("MATCH (n:ServiceNode {status: 'PENDING'}) RETURN n.id AS id")]

    def test_one_worker_keeps_the_order_of_the_nodes(self):
        self.tasks(20)
        order = self.ready_order()
        (output,), _ = self.drain(workers=1)
        claimed = [int(line.split()[4]) for line in output.splitlines() if "Claimed Node" in line]
        self.assertEqual(claimed, order)

    def test_sources_that_finish_together_activate_a_join_once(self):
        """In each of 8 layers, 6 tasks finish at about the same time and share 3 joins to all tasks of the next one."""
        width, layers = 6, 8
        self.tasks(width * layers)
        for layer in range(layers - 1):
            sources = list(range(layer * width, (layer + 1) * width))
            targets = [node + width for node in sources]
            for k in range(3):
                # Half of the tasks get their relationships in the opposite order.
                self.edge(10 * layer + k, sources if k % 2 else sources[::-1], targets[2 * k:2 * k + 2])
        outputs, _ = self.drain()
        self.assert_ran_once(width * layers)
        text = "".join(outputs)
        activated = sorted(int(line.split("Hyperedge: E")[1].split()[0]) for line in text.splitlines() if "Activated" in line)
        self.assertEqual(activated, [10 * layer + k for layer in range(layers - 1) for k in range(3)])
        # Workers that lock shared hyperedges in different orders would run into a deadlock and save again.
        self.assertNotIn("Could not save", text)

    def hold(self, cypher, **parameters):
        """Another worker that has changed something and not committed yet. Its locks are held until then."""
        session = self.driver.session()
        self.addCleanup(session.close)
        transaction = session.begin_transaction()
        transaction.run(cypher, parameters).consume()
        return transaction

    def wait_until_blocked(self, process):
        deadline = time.monotonic() + 30
        while not self.query("SHOW TRANSACTIONS YIELD status WHERE status STARTS WITH 'Blocked' RETURN status"):
            self.assertIsNone(process.poll(), "the worker did not wait for the lock")
            self.assertLess(time.monotonic(), deadline, "the worker did not reach the lock")
            time.sleep(0.05)

    def running(self, node_id, token):
        self.query(
            "MATCH (n:ServiceNode {id: $id}) SET n.status = 'RUNNING', n.claim_token = $token, n.claimed_by = $token, "
            "n.execution_id = $token, n.claim_expires_ms = datetime.realtime().epochMillis + 60000",
            id=node_id, token=token,
        )

    def is_free(self, edge_id):
        """Whether nobody holds the lock of this hyperedge."""
        from neo4j.exceptions import Neo4jError

        with self.driver.session() as session:
            transaction = session.begin_transaction(timeout=1)
            try:
                transaction.run("MATCH (e:Hyperedge {id: $id}) SET e._probe = true", id=edge_id).consume()
                return True
            except Neo4jError:
                return False
            finally:
                transaction.close()  # Undoes the change.

    def test_result_is_refused_when_the_claim_is_replaced_while_the_worker_waits(self):
        """The save has to lock the node first and look at the claim afterwards."""
        self.tasks(1)
        self.running(0, "old")
        replacement = self.hold("MATCH (n:ServiceNode {id: 0}) SET n.claim_token = 'new', n.claimed_by = 'new'")
        worker = self.start("worker_lease_probe", "complete", 30000, 0, "old")
        self.wait_until_blocked(worker)
        replacement.commit()
        self.assertIn("COMPLETED False", self.finish(worker))
        node = self.node(0)
        self.assertEqual((node["status"], node["claim_token"]), ("RUNNING", "new"))
        self.assertEqual(self.executions(0), [])

    def test_join_is_activated_when_the_other_source_commits_during_the_save(self):
        """The save has to lock the hyperedge first and look at the other sources afterwards."""
        self.tasks(3)
        self.edge(1, [0, 1], [2])
        self.running(0, "first")
        self.running(1, "second")
        # What the save of node 1 does. It cannot activate the hyperedge, because node 0 is still running.
        other = self.hold("MATCH (n:ServiceNode {id: 1})-[:OUTFLOW]->(e) SET n.status = 'COMPLETED' SET e._act_lock = 1 "
                          "REMOVE e._act_lock")
        worker = self.start("worker_lease_probe", "complete", 30000, 0, "first")
        self.wait_until_blocked(worker)
        other.commit()
        self.assertIn("COMPLETED True", self.finish(worker))
        self.assertEqual(self.query("MATCH (e:Hyperedge) RETURN e.status AS status"), [{"status": "ACTIVE"}])

    def test_hyperedge_without_a_status_holds_its_node_back(self):
        """That is how it looks for a moment to everybody else while the save that activates it is committed."""
        self.tasks(2)
        self.edge(1, [0], [1])
        self.query("MATCH (n:ServiceNode {id: 0}) SET n.status = 'COMPLETED'")
        self.query("MATCH (e:Hyperedge) REMOVE e.status")
        self.one_pass()
        self.assertEqual((self.node(1)["status"], self.executions(1)), ("PENDING", []))
        self.query("MATCH (e:Hyperedge) SET e.status = 'ACTIVE'")
        self.one_pass()
        self.assertEqual(self.node(1)["status"], "COMPLETED")

    def test_claim_waits_for_the_outputs_that_are_being_saved(self):
        """A hyperedge can look ACTIVE before the output of its source can be seen."""
        self.tasks(2)
        self.edge(1, [0], [1])
        self.query("MATCH (n:ServiceNode) SET n.json_io = true")
        self.query("MATCH (n:ServiceNode {id: 0}) SET n.status = 'COMPLETED', n.json_output = '1', n.json_execution_id = 'old'")
        self.query("MATCH (e:Hyperedge) SET e.status = 'ACTIVE'")
        save = self.hold("MATCH (n:ServiceNode {id: 0})-[:OUTFLOW]->(e) SET e._act_lock = 1 REMOVE e._act_lock "
                         "SET n.json_output = '2', n.json_execution_id = 'new'")
        worker = self.start("worker_lease_probe", "claim", 30000, "reader")
        self.wait_until_blocked(worker)
        save.commit()
        self.finish(worker)
        self.assertEqual(self.node(1)["json_input_executions"], ["new"])

    def test_hyperedges_are_locked_in_the_order_of_their_ids(self):
        self.tasks(5)
        for edge_id in (2, 1, 4, 3):
            self.edge(edge_id, [0], [edge_id])
        self.running(0, "mine")
        other = self.hold("MATCH (e:Hyperedge {id: 3}) SET e._probe = true")
        worker = self.start("worker_lease_probe", "complete", 30000, 0, "mine")
        self.wait_until_blocked(worker)
        self.assertEqual([edge_id for edge_id in (1, 2, 4) if self.is_free(edge_id)], [4])
        other.rollback()
        self.assertIn("COMPLETED True", self.finish(worker))

    def test_worker_moves_aside_after_another_one_was_faster(self):
        """It must not try the first ready node again, which is what the other workers do."""
        self.tasks(40)
        order = self.ready_order()
        faster = self.hold("MATCH (n:ServiceNode {id: $id}) SET n.status = 'RUNNING'", id=order[0])
        worker = self.start("worker_lease_probe", "claim", 30000, "slower")
        self.wait_until_blocked(worker)
        faster.commit()
        claimed = int(self.finish(worker).split("CLAIM ")[1].split()[0])
        self.assertIn(claimed, order[2:17])  # The second node is the first ready one now, and it looks at 16.

    def expired_claim(self, replay):
        self.query(
            "MATCH (n:ServiceNode {id: 0}) SET n.status = 'RUNNING', n.claimed_by = 'gone', n.claim_token = 'old', "
            "n.execution_id = 'old', n.claim_expires_ms = datetime.realtime().epochMillis - 1000, "
            "n.retry_on_worker_loss = $replay", replay=replay,
        )

    def one_pass(self, uri=URI, command="run"):
        process = subprocess.run(
            [str(self.programs / "worker_lease_probe"), command, "30000", "worker-1"], cwd=ROOT, text=True,
            env=self.environment(uri), capture_output=True, timeout=60,
        )
        self.assertEqual(process.returncode, 0, process.stdout + process.stderr)
        return process.stdout

    def test_expired_claim_is_recovered_while_other_nodes_are_ready(self):
        for replay, status in ((True, "PENDING"), (False, "FAILED")):
            with self.subTest(replay=replay):
                self.query("MATCH (n) DETACH DELETE n")
                self.tasks(3)
                self.edge(1, [0], [2])
                self.expired_claim(replay)
                self.assertIn("RAN True", self.one_pass())
                self.assertEqual(self.node(1)["status"], "COMPLETED")
                self.assertEqual(self.node(0)["status"], status)
                self.assertEqual([row["reason"] for row in self.executions(0)], ["worker_lost"])
                self.assertEqual(self.node(2)["status"], "PENDING" if replay else "BLOCKED")

    def test_worker_without_a_ready_node_replays_the_expired_one_at_once(self):
        self.tasks(1)
        self.expired_claim(replay=True)
        self.assertIn("RAN True", self.one_pass())
        self.assertEqual([(row["status"], row["worker"]) for row in self.executions(0)],
                         [("FAILED", "gone"), ("COMPLETED", "worker-1")])

    def test_claim_is_kept_when_the_connection_drops_during_a_recovery(self):
        """The worker holds a node of its own when it looks for expired claims. It has to run that node afterwards."""
        self.tasks(2)
        self.expired_claim(replay=False)
        proxy = DatabaseProxy(URI)
        self.addCleanup(proxy.cut)
        proxy.lose_reply_to = FIND_EXPIRED
        process = subprocess.run(
            [str(self.programs / "main"), "--resume"], cwd=ROOT, env=self.environment(proxy.uri), capture_output=True,
            text=True, timeout=60,
        )
        self.assertEqual(proxy.replies_lost, 1, process.stdout)
        self.assertIn("Worker pass failed", process.stdout)
        self.assertEqual([row["status"] for row in self.executions(1)], ["COMPLETED"], process.stdout)
        self.assertEqual([row["reason"] for row in self.executions(0)], ["worker_lost"])

    def test_two_records_are_used_only_once_each(self):
        """The save joins the node with its inputs and its hyperedges. That must not multiply either of them."""
        self.tasks(5)
        self.query("MATCH (n:ServiceNode) SET n.json_io = true")
        for node_id in (0, 1):
            self.query(
                "MATCH (n:ServiceNode {id: $id}) SET n.status = 'COMPLETED', n.json_output = '{\"x\": 1}', "
                "n.json_execution_id = 'run-' + $id CREATE (n)-[:EXECUTED]->(:ExecutionRecord "
                "{node_id: $id, execution_id: 'run-' + $id, status: 'COMPLETED', timestamp_utc: ''})", id=node_id,
            )
        self.edge(1, [0, 1], [2])
        self.query("MATCH (e:Hyperedge) SET e.status = 'ACTIVE'")
        self.edge(2, [2], [3])
        self.edge(3, [2], [4])
        self.assertIn("RAN True", self.one_pass())
        records = self.query(
            "MATCH (:ServiceNode {id: 2})-[:EXECUTED]->(r) RETURN [(r)-[:USED]->(u) | u.execution_id] AS used"
        )
        self.assertEqual([sorted(row["used"]) for row in records], [["run-0", "run-1"]])
        self.assertEqual(self.query("MATCH (e:Hyperedge) RETURN e.id AS id, e.status AS status ORDER BY id"),
                         [{"id": i, "status": "ACTIVE"} for i in (1, 2, 3)])


if __name__ == "__main__":
    unittest.main()
