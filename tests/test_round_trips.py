"""
How often a step of a workflow and a request to the HTTP API wait for Neo4j. Every wait costs time, also when the
query itself is fast, so a change that adds one has to change the number here as well.
The live tests need mojo with a C compiler and an empty, disposable Neo4j, like those in test_neo4j_worker_recovery.py.
"""

import json
import os
from pathlib import Path
import shutil
import socket
import subprocess
import sys
from tempfile import TemporaryDirectory
import threading
import time
import unittest
import urllib.request

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from scripts import northbound_api  # noqa: E402
from scripts.round_trips import RoundTrips  # noqa: E402

URI = os.getenv("ARARAT_RECOVERY_TEST_URI")
HAS_LIVE_SETUP = URI and shutil.which("mojo")


class TestCounter(unittest.TestCase):
    def setUp(self):
        """A server that answers each full line with two packets."""
        listener = socket.create_server(("127.0.0.1", 0))
        self.addCleanup(listener.close)

        def answer(connection):
            with connection, connection.makefile("rb") as lines:
                for _ in lines:
                    connection.sendall(b"first ")
                    time.sleep(0.02)
                    connection.sendall(b"second\n")

        def serve():
            while True:
                try:
                    connection, _ = listener.accept()
                except OSError:
                    return
                threading.Thread(target=answer, args=(connection,), daemon=True).start()

        threading.Thread(target=serve, daemon=True).start()
        self.trips = RoundTrips(f"bolt://127.0.0.1:{listener.getsockname()[1]}")
        self.addCleanup(self.trips.close)

    def connect(self):
        connection = socket.create_connection(("127.0.0.1", int(self.trips.uri.rsplit(":", 1)[1])), timeout=10)
        self.addCleanup(connection.close)
        lines = connection.makefile("rb")
        self.addCleanup(lines.close)
        return connection, lines

    def test_messages_sent_together_are_one_trip(self):
        began = time.perf_counter_ns()
        connection, lines = self.connect()
        for _ in range(3):
            connection.sendall(b"BEGIN ")
            time.sleep(0.02)  # Arrives on its own, but nothing was answered in between.
            connection.sendall(b"RUN\n")
            self.assertEqual(lines.readline(), b"first second\n")
        ended = time.perf_counter_ns()
        self.assertEqual(self.trips.between(began, ended), 3)
        self.assertEqual(self.trips.between(ended, ended + 10 ** 9), 0)

    def test_connections_are_counted_together(self):
        began = time.perf_counter_ns()
        clients = [self.connect() for _ in range(2)]
        for connection, _ in clients:
            connection.sendall(b"RUN\n")
        for _, lines in clients:
            self.assertEqual(lines.readline(), b"first second\n")
        self.assertEqual(self.trips.between(began, time.perf_counter_ns()), 2)

    def test_closing_ends_the_connections(self):
        connection, lines = self.connect()
        connection.sendall(b"RUN\n")
        lines.readline()
        self.trips.close()
        self.assertEqual(lines.readline(), b"")
        with self.assertRaises(OSError):
            socket.create_connection(("127.0.0.1", int(self.trips.uri.rsplit(":", 1)[1])), timeout=2)

    def test_encrypted_connections_are_refused(self):
        with self.assertRaisesRegex(ValueError, "only an unencrypted connection can be read"):
            RoundTrips("neo4j+s://example.databases.neo4j.io")


@unittest.skipUnless(HAS_LIVE_SETUP, "requires Mojo and an empty, disposable Neo4j")
class TestBudgets(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from neo4j import GraphDatabase

        cls.auth = (os.getenv("ARARAT_RECOVERY_TEST_USER", "neo4j"), os.environ["ARARAT_RECOVERY_TEST_PASSWORD"])
        cls.driver = GraphDatabase.driver(URI, auth=cls.auth, notifications_min_severity="OFF")
        cls.addClassCleanup(cls.driver.close)
        if cls.driver.execute_query("MATCH (n) RETURN n LIMIT 1").records:
            raise RuntimeError("ARARAT_RECOVERY_TEST_URI must point to an empty, disposable database")
        cls.addClassCleanup(cls.driver.execute_query, "MATCH (n) DETACH DELETE n")
        scratch = TemporaryDirectory()
        cls.addClassCleanup(scratch.cleanup)
        cls.scratch = Path(scratch.name)
        cls.probe = cls.scratch / "probe"
        subprocess.run(
            ["mojo", "build", "-I", str(ROOT), str(ROOT / "scripts" / "version_probe.mojo"), "-o", str(cls.probe)],
            cwd=ROOT, check=True, capture_output=True,
        )
        cls.trips = RoundTrips(URI)
        cls.addClassCleanup(cls.trips.close)

    def measure(self, workload, repeats, service=""):
        """The round trips of each repeat."""
        samples = self.scratch / "samples"
        process = subprocess.run(
            [str(self.probe), workload, str(repeats), str(samples), str(service)], cwd=ROOT, capture_output=True, text=True,
            env={**os.environ, "NEO4J_URI": self.trips.uri, "NEO4J_USER": self.auth[0], "NEO4J_PASSWORD": self.auth[1]},
        )
        self.assertEqual(process.returncode, 0, process.stdout + process.stderr)
        return [self.trips.between(*map(int, line.split())) for line in samples.read_text().splitlines()]

    def test_step(self):
        """The claim, the begin of a transaction, the statement that saves everything, and the commit."""
        self.assertEqual(self.measure("independent", 5), [4] * 5)

    def test_step_that_activates_hyperedges(self):
        """Forks and joins of three tasks. It does not matter how many hyperedges a step activates."""
        self.assertEqual(self.measure("fork_join", 2), [4] * 9)

    def test_step_that_closes_a_loop(self):
        """Each fourth step starts the next round: it resets the nodes, and the loops inside this one."""
        self.assertEqual(self.measure("loop", 8), [4, 4, 4, 6] * 2)

    def test_step_with_a_service(self):
        """The worker renews its claim once when the service starts. A longer service adds one for each renewal."""
        service = self.scratch / "service.py"
        service.write_text("print('done')")
        self.assertEqual(self.measure("service", 3, service), [5] * 3)

    def test_hot_swap(self):
        """
        Nine, for 20 hyperedges: begin, look at the nodes, lock them, delete, create, three to decide again
        which nodes are blocked, commit. If any are, marking them takes one more.
        """
        self.assertEqual(self.measure("hot_swap", 3), [9] * 3)

    def test_isolating_a_failed_node(self):
        self.assertEqual(self.measure("isolate_failure", 3), [3] * 3)

    def test_http_requests(self):
        """The number may not depend on how many nodes, hyperedges and records there are."""
        from neo4j import GraphDatabase

        driver = GraphDatabase.driver(self.trips.uri, auth=self.auth, notifications_min_severity="OFF")
        self.addCleanup(driver.close)
        server = northbound_api.NorthboundServer(("127.0.0.1", 0), driver)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)

        def request(path, payload=None):
            body = None if payload is None else json.dumps(payload).encode()
            began = time.perf_counter_ns()
            url = f"http://127.0.0.1:{server.server_address[1]}{path}"
            with urllib.request.urlopen(urllib.request.Request(url, data=body), timeout=30) as response:
                answer = json.load(response)
            return self.trips.between(began, time.perf_counter_ns()), answer

        driver.verify_connectivity()  # Opening the connection is not part of a request.
        for size in (2, 30):
            with self.subTest(nodes=size):
                self.driver.execute_query("MATCH (n) DETACH DELETE n")
                self.driver.execute_query(
                    "UNWIND range(0, $size - 1) AS id CREATE (n:ServiceNode {id: id, name: 'N' + id, status: 'PENDING'}) "
                    "CREATE (n)-[:EXECUTED]->(:ExecutionRecord {node_id: id, status: 'COMPLETED', "
                    "timestamp_utc: '2026-01-01T00:00:00+00:00'})", size=size,
                )
                ring = [{"id": i, "label": f"E{i}", "source": i, "destinations": [(i + 1) % size]} for i in range(size)]
                trips, _ = request("/hotswap", {"edges": ring})
                self.assertEqual(trips, 8)
                trips, topology = request("/topology")
                self.assertEqual((len(topology["nodes"]), len(topology["edges"])), (size, size))
                self.assertEqual(trips, 4)
                # A run is going on while a node is ready, although nobody has claimed it.
                for status, action in (("PENDING", "Active"), ("COMPLETED", "Completed")):
                    self.driver.execute_query("MATCH (n:ServiceNode) SET n.status = $status", status=status)
                    trips, crate = request("/provenance")
                    entities = {entity["@id"]: entity for entity in crate["@graph"]}
                    self.assertEqual(entities["#run"]["actionStatus"], f"http://schema.org/{action}ActionStatus")
                    self.assertEqual(sum(name.startswith("#exec-") for name in entities), size)
                    self.assertEqual(trips, 2)


if __name__ == "__main__":
    unittest.main()
