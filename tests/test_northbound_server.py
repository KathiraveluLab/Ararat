import contextlib
import http.client
import io
import json
import os
import socket
import sys
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from email.message import Message
from unittest.mock import Mock, patch

from scripts import northbound_api as api


WAIT = 5
POLICY = {"policy": "CARBON_AWARE"}
EDGES = [{"id": 1, "label": "FORWARD", "source": 0, "destinations": [1]}]

try:
    from neo4j.exceptions import ServiceUnavailable
except ImportError:
    HAS_NEO4J = False
else:
    HAS_NEO4J = True


class TestPostBodyReader(unittest.TestCase):
    def setUp(self):
        handler_type = api.make_handler(Mock(), max_body_bytes=24)
        self.handler = handler_type.__new__(handler_type)
        self.handler.headers = Message()
        self.handler.rfile = Mock()
        self.handler._send_json = Mock()

    def assert_rejected(self, status):
        self.assertIsNone(self.handler._read_post_body())
        call = self.handler._send_json.call_args
        self.assertEqual(call.args[0], status)
        self.assertIn("error", call.args[1])

    def test_invalid_length_headers_are_rejected_before_a_read(self):
        for headers in (
            [],
            ["12", "12"],
            ["12, 12"],
            ["-1"],
            ["+1"],
            ["1e2"],
            ["１２"],
        ):
            with self.subTest(headers=headers):
                self.handler.headers = Message()
                for value in headers:
                    self.handler.headers["Content-Length"] = value
                self.assert_rejected(400)
                self.handler.rfile.read.assert_not_called()

    def test_unsupported_transfer_encoding_is_rejected_before_a_read(self):
        self.handler.headers["Transfer-Encoding"] = "chunked"
        self.handler.headers["Content-Length"] = "12"
        self.assert_rejected(400)
        self.handler.rfile.read.assert_not_called()

    def test_body_limits_are_checked_before_integers_or_reads(self):
        self.handler.headers["Content-Length"] = "25"
        for length in ("25", "8" * 5000):
            with self.subTest(length_digits=len(length)):
                self.handler.headers.replace_header("Content-Length", length)
                self.assert_rejected(413)
                self.handler.rfile.read.assert_not_called()

    def test_length_allows_optional_whitespace_and_leading_zeroes(self):
        self.handler.headers["Content-Length"] = "0002\t "
        self.handler.rfile.read.return_value = b"{}"
        self.assertEqual(self.handler._read_post_body(), b"{}")
        self.handler.rfile.read.assert_called_once_with(2)
        self.handler._send_json.assert_not_called()

    def test_truncated_body_is_rejected_even_if_the_bytes_are_valid_json(self):
        self.handler.headers["Content-Length"] = "3"
        self.handler.rfile.read.return_value = b"{}"
        self.assert_rejected(400)
        self.handler.rfile.read.assert_called_once_with(3)

    def test_socket_read_timeout_is_reported_as_408(self):
        self.handler.headers["Content-Length"] = "2"
        self.handler.rfile.read.side_effect = TimeoutError
        self.assert_rejected(408)


class TestServerConfiguration(unittest.TestCase):
    def test_invalid_settings_fail_before_opening_a_socket(self):
        for options in (
            {"workers": 0},
            {"workers": -1},
            {"workers": 2.5},
            {"request_timeout": 0},
            {"request_timeout": -1},
            {"request_timeout": float("nan")},
            {"request_timeout": float("inf")},
            {"request_timeout": threading.TIMEOUT_MAX},
            {"max_body_bytes": 0},
            {"max_body_bytes": sys.maxsize + 1},
        ):
            with self.subTest(options=options), self.assertRaises(ValueError):
                api.NorthboundLimits(**options)

    def test_socket_timeout_is_applied_to_accepted_connections(self):
        limits = api.NorthboundLimits(request_timeout=1.25)
        with api.NorthboundServer(("127.0.0.1", 0), Mock(), limits=limits) as server:
            with socket.create_connection(server.server_address, timeout=WAIT):
                accepted, _ = server.get_request()
                with accepted:
                    self.assertEqual(accepted.gettimeout(), 1.25)

    def test_invalid_cli_setting_reports_usage(self):
        for flag, value in (
            ("--workers", "0"),
            ("--request-timeout", "inf"),
            ("--max-body-bytes", "-1"),
        ):
            with self.subTest(flag=flag), contextlib.redirect_stderr(io.StringIO()) as stderr:
                with self.assertRaises(SystemExit) as exc:
                    api.main([flag, value])
                self.assertEqual(exc.exception.code, 2)
                self.assertIn(f"{flag} must be", stderr.getvalue())

    @unittest.skipUnless(HAS_NEO4J, "neo4j driver is not installed")
    def test_cli_passes_limits_and_closes_driver_after_serving(self):
        env = {"NEO4J_PASSWORD": "test-password", "ARARAT_API_TOKEN": "test-token"}
        with (
            patch.dict(os.environ, env, clear=True),
            patch("neo4j.GraphDatabase.driver") as connect,
            patch.object(api, "NorthboundServer") as server,
            contextlib.redirect_stdout(io.StringIO()) as stdout,
        ):
            driver_context = connect.return_value
            driver = driver_context.__enter__.return_value
            opened_server = server.return_value.__enter__.return_value
            opened_server.server_address = ("127.0.0.1", 49152)
            opened_server.serve_forever.side_effect = KeyboardInterrupt
            cleanup_order = []
            server.return_value.__exit__.side_effect = lambda *_: cleanup_order.append("server")
            driver_context.__exit__.side_effect = lambda *_: cleanup_order.append("driver")

            api.main(["--port", "0", "--workers", "3", "--request-timeout", "1.5", "--max-body-bytes", "256"])

        connect.assert_called_once_with("bolt://localhost:7687", auth=("neo4j", "test-password"))
        server.assert_called_once_with(
            ("127.0.0.1", 0), driver, "test-token", limits=api.NorthboundLimits(3, 1.5, 256),
        )
        opened_server.serve_forever.assert_called_once_with()
        self.assertEqual(cleanup_order, ["server", "driver"])
        self.assertIn("127.0.0.1:49152", stdout.getvalue())

    @unittest.skipUnless(HAS_NEO4J, "neo4j driver is not installed")
    def test_cli_closes_driver_when_the_listener_cannot_bind(self):
        with (
            patch.dict(os.environ, {"NEO4J_PASSWORD": "test-password"}),
            patch("neo4j.GraphDatabase.driver") as connect,
            socket.socket() as listener,
        ):
            listener.bind(("127.0.0.1", 0))
            listener.listen()
            with self.assertRaises(OSError):
                api.main(["--port", str(listener.getsockname()[1])])
            connect.return_value.__exit__.assert_called_once()


class TrackedServer(api.NorthboundServer):
    def __init__(self, *args, **kwargs):
        self.finished_requests = threading.Semaphore(0)
        self.closing = threading.Event()
        super().__init__(*args, **kwargs)

    def process_request_thread(self, request, client_address):
        try:
            super().process_request_thread(request, client_address)
        finally:
            self.finished_requests.release()

    def server_close(self):
        self.closing.set()
        super().server_close()


class NorthboundHTTPTestCase(unittest.TestCase):
    def start_server(self, *, api_token=None, **options):
        server = TrackedServer(
            ("127.0.0.1", 0), self.driver, api_token,
            limits=api.NorthboundLimits(**options),
        )
        self.server = server
        thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01})
        thread.start()
        self.addCleanup(server.server_close)
        self.addCleanup(thread.join, WAIT)
        self.addCleanup(server.shutdown)

    def request(self, path, *, payload=None, body=None, headers=None):
        if payload is not None:
            body = json.dumps(payload).encode("utf-8")
        method = "POST" if body is not None else "GET"
        connection = http.client.HTTPConnection(*self.server.server_address, timeout=WAIT)
        try:
            connection.request(method, path, body, headers=headers or {})
            with connection.getresponse() as response:
                return response.status, response.headers, json.load(response)
        finally:
            connection.close()

    def assert_worker_finished(self):
        self.assertTrue(self.server.finished_requests.acquire(timeout=WAIT), "worker did not finish")


@unittest.skipUnless(HAS_NEO4J, "neo4j driver is not installed")
class TestConcurrentNorthboundServer(NorthboundHTTPTestCase):
    def setUp(self):
        self.driver = Mock()

    def test_health_can_finish_while_a_policy_read_is_waiting_on_neo4j(self):
        self.start_server(workers=2)
        entered = threading.Event()
        release = threading.Event()

        def read_policy(driver):
            entered.set()
            self.assertTrue(release.wait(WAIT))
            return POLICY

        with patch.object(api, "get_policy_neo4j", side_effect=read_policy), ThreadPoolExecutor() as clients:
            pending = clients.submit(self.request, "/policy")
            try:
                self.assertTrue(entered.wait(WAIT))
                status, _, body = self.request("/health")
                self.assertEqual(status, 200)
                self.assertEqual(body["database"], "ok")
                self.assertFalse(pending.done())
            finally:
                release.set()
            self.assertEqual(pending.result(WAIT)[2], POLICY)

    def test_worker_cap_returns_json_503_and_capacity_is_reused(self):
        self.start_server(workers=1)
        entered = threading.Event()
        release = threading.Event()

        def read_policy(driver):
            entered.set()
            self.assertTrue(release.wait(WAIT))
            return POLICY

        with patch.object(api, "get_policy_neo4j", side_effect=read_policy), ThreadPoolExecutor() as clients:
            pending = clients.submit(self.request, "/policy")
            try:
                self.assertTrue(entered.wait(WAIT))
                status, headers, body = self.request("/health")
                self.assertEqual(status, 503)
                self.assertEqual(headers["Content-Type"], "application/json")
                self.assertEqual(headers["Connection"], "close")
                self.assertIn("busy", body["error"])
                self.driver.verify_connectivity.assert_not_called()
            finally:
                release.set()
            self.assertEqual(pending.result(WAIT)[0], 200)
            self.assert_worker_finished()
        self.assertEqual(self.request("/health")[0], 200)
        self.driver.verify_connectivity.assert_called_once_with()

    def test_server_close_waits_for_inflight_work(self):
        self.start_server()
        entered = threading.Event()
        release = threading.Event()

        def read_policy(driver):
            entered.set()
            self.assertTrue(release.wait(WAIT))
            return POLICY

        with patch.object(api, "get_policy_neo4j", side_effect=read_policy), ThreadPoolExecutor() as clients:
            pending = clients.submit(self.request, "/policy")
            try:
                self.assertTrue(entered.wait(WAIT))
                self.server.shutdown()
                closed = clients.submit(self.server.server_close)
                self.assertTrue(self.server.closing.wait(WAIT))
                self.assertFalse(closed.done())
            finally:
                release.set()
            self.assertEqual(pending.result(WAIT)[0], 200)
            closed.result(WAIT)

    def test_worker_capacity_is_reused_after_a_neo4j_error(self):
        self.start_server(workers=1)
        with patch.object(api, "get_policy_neo4j", side_effect=ServiceUnavailable("offline")):
            status, _, body = self.request("/policy")
            self.assertEqual(status, 503)
            self.assertEqual(body["error"], "Database unavailable")
            self.assert_worker_finished()
        self.assertEqual(self.request("/health")[0], 200)

    def test_concurrent_mutations_are_serialized_while_reads_can_proceed(self):
        self.start_server(workers=3)
        first_writing = threading.Event()
        release = threading.Event()
        second_validated = threading.Event()
        second_writing = threading.Event()
        validate = api.validate_policy_payload

        def replace_topology(driver, edges):
            first_writing.set()
            self.assertTrue(release.wait(WAIT))
            return 0.5

        def validate_policy(payload):
            result = validate(payload)
            second_validated.set()
            return result

        def update_policy(driver, policy, weights):
            second_writing.set()
            return {"status": "updated", "policy": policy}

        with (
            patch.object(api, "apply_hotswap_neo4j", side_effect=replace_topology),
            patch.object(api, "validate_policy_payload", side_effect=validate_policy),
            patch.object(api, "set_policy_neo4j", side_effect=update_policy),
            ThreadPoolExecutor() as clients,
        ):
            topology = clients.submit(self.request, "/hotswap", payload={"edges": EDGES})
            try:
                self.assertTrue(first_writing.wait(WAIT))
                policy = clients.submit(self.request, "/policy", payload=POLICY)
                self.assertTrue(second_validated.wait(WAIT))
                self.assertEqual(self.request("/health")[0], 200)
                self.assertFalse(second_writing.is_set())
            finally:
                release.set()
            self.assertEqual(topology.result(WAIT)[2]["status"], "swapped")
            self.assertEqual(policy.result(WAIT)[2]["status"], "updated")
            self.assertTrue(second_writing.is_set())

    def test_both_mutating_routes_reject_bodies_over_the_byte_limit(self):
        self.start_server(max_body_bytes=128)
        edge = dict(EDGES[0], label="Δ")
        for path, payload in (("/policy", POLICY), ("/hotswap", {"edges": [edge]})):
            with self.subTest(path=path):
                encoded = json.dumps(payload, ensure_ascii=False).encode("utf-8")
                body = encoded.ljust(129, b" ")
                status, _, response = self.request(path, body=body)
                self.assertEqual(status, 413)
                self.assertIn("128 bytes", response["error"])
        self.driver.session.assert_not_called()

    def test_body_at_exact_limit_is_accepted(self):
        body = json.dumps(POLICY, ensure_ascii=False).encode("utf-8")
        self.start_server(max_body_bytes=len(body))
        with patch.object(api, "set_policy_neo4j", return_value={"status": "updated"}) as update:
            status, _, response = self.request("/policy", body=body)
        self.assertEqual(status, 200)
        self.assertEqual(response["status"], "updated")
        update.assert_called_once_with(self.driver, POLICY["policy"], POLICY)

    def test_authentication_and_routing_precede_body_checks(self):
        self.start_server(api_token="test-token", max_body_bytes=1)
        for path, headers, expected in (
            ("/policy", {}, 401),
            ("/unknown", {}, 404),
            ("/policy", {"Authorization": "Bearer test-token"}, 413),
        ):
            with self.subTest(path=path, headers=headers):
                self.assertEqual(self.request(path, payload=POLICY, headers=headers)[0], expected)
        self.driver.session.assert_not_called()


@unittest.skipUnless(HAS_NEO4J, "neo4j driver is not installed")
@unittest.skipUnless(os.getenv("ARARAT_NORTHBOUND_TEST_URI"), "no disposable Neo4j configured")
class TestNorthboundLiveNeo4j(NorthboundHTTPTestCase):
    token = "local-integration-test"

    def setUp(self):
        from neo4j import GraphDatabase

        self.driver = GraphDatabase.driver(
            os.environ["ARARAT_NORTHBOUND_TEST_URI"],
            auth=(
                os.getenv("ARARAT_NORTHBOUND_TEST_USER", "neo4j"),
                os.environ["ARARAT_NORTHBOUND_TEST_PASSWORD"],
            ),
        )
        self.addCleanup(self.driver.close)
        with self.driver.session() as session:
            count = session.run("MATCH (n) RETURN count(n) AS n").single()["n"]
            self.assertEqual(count, 0, "the integration test requires an empty, disposable database")
            self.addCleanup(self.driver.execute_query, "MATCH (n) DETACH DELETE n")
            session.run(
                "UNWIND range(0, 3) AS id "
                "CREATE (:ServiceNode {id: id, name: 'Node ' + toString(id), "
                "status: 'PENDING', join_mode: 'ALL', last_output: ''})"
            ).consume()
        self.start_server(api_token=self.token, workers=4)

    def test_topology_retries_when_workflow_is_replaced_between_reads(self):
        from neo4j import Session, Transaction

        def replace_graph(tx, start, name):
            tx.run("MATCH (n) DETACH DELETE n").consume()
            tx.run(
                "CREATE (a:ServiceNode {id: $start, name: $name}), "
                "(b:ServiceNode {id: $start + 1, name: $name}), "
                "(a)-[:OUTFLOW]->(:Hyperedge {id: 7, label: $name, status: 'IDLE', "
                "is_blocking: true, is_feedback_override: $feedback_override})-[:INFLOW]->(b)",
                start=start, name=name, feedback_override=False if name == "new" else None,
            ).consume()

        for start in (10, 0):
            with self.subTest(replacement_start=start):
                with self.driver.session() as session:
                    session.execute_write(replace_graph, 0, "old")
                reload_pending = True

                def reload_before_edges(run):
                    def run_query(session, query, *args, **kwargs):
                        nonlocal reload_pending
                        if reload_pending and query.startswith("MATCH (s:ServiceNode)-[:OUTFLOW]"):
                            reload_pending = False
                            with self.driver.session() as writer:
                                writer.execute_write(replace_graph, start, "new")
                        return run(session, query, *args, **kwargs)
                    return run_query

                with (
                    patch.object(Session, "run", reload_before_edges(Session.run)),
                    patch.object(Transaction, "run", reload_before_edges(Transaction.run)),
                ):
                    status, _, topology = self.request("/topology")

                self.assertFalse(reload_pending)
                self.assertEqual(status, 200)
                self.assertEqual([(n["id"], n["name"]) for n in topology["nodes"]],
                                 [(start, "new"), (start + 1, "new")])
                self.assertEqual(topology["edges"][0]["sources"], [start])
                self.assertEqual(topology["edges"][0]["destinations"], [start + 1])
                self.assertIs(topology["edges"][0]["is_feedback"], False)

    def test_provenance_never_mixes_two_workflows(self):
        from neo4j import Session

        def load(name, same_ids=False):
            if same_ids:  # Neo4j gives the IDs of deleted nodes to new ones.
                self.driver.execute_query(
                    "MATCH (n:ServiceNode)-[:EXECUTED]->(r) SET n.name = $name, n.run_id = $name, r.node_name = $name", name=name)
                return
            self.driver.execute_query("MATCH (n) DETACH DELETE n")
            self.driver.execute_query(
                "CREATE (n:ServiceNode {id: 0, name: $name, status: 'COMPLETED', platform: '', image: ''}) "
                "CREATE (n)-[:EXECUTED]->(:ExecutionRecord {node_id: 0, node_name: $name, worker_id: 'w', "
                "status: 'COMPLETED', timestamp_utc: '2026-01-01T00:00:00+00:00', output_sha256: '00', output_bytes: 0})", name=name)

        run = Session.run
        for times, expected, same_ids in ((1, 200, False), (1, 200, True), (3, 503, False)):
            with self.subTest(replaced=times, same_ids=same_ids):
                load("old")
                left = times

                def reload_before_records(session, query, *args, **kwargs):
                    nonlocal left
                    if left and query.startswith("MATCH (r:ExecutionRecord)"):
                        left -= 1
                        load(f"new {left}", same_ids)
                    return run(session, query, *args, **kwargs)

                with patch.object(Session, "run", reload_before_records):
                    status, _, crate = self.request("/provenance")
                self.assertEqual((status, left), (expected, 0))
                if status == 200:
                    self.assertIn("new 0", json.dumps(crate))
                    self.assertNotIn("old", json.dumps(crate))
                else:
                    self.assertIn("is being replaced", crate["error"])

    def test_topology_keeps_isolated_nodes_and_handles_an_empty_graph(self):
        status, _, topology = self.request("/topology")
        self.assertEqual(status, 200)
        self.assertEqual([node["id"] for node in topology["nodes"]], [0, 1, 2, 3])
        self.assertEqual(topology["edges"], [])

        self.driver.execute_query("MATCH (n) DETACH DELETE n")
        status, _, topology = self.request("/topology")
        self.assertEqual(status, 200)
        self.assertEqual(topology, {"nodes": [], "edges": []})

    def test_hot_swap_rejects_workflow_replaced_before_lock(self):
        from neo4j import Transaction

        run = Transaction.run
        headers = {"Authorization": f"Bearer {self.token}"}

        for source, destination in ((10, 11), (0, 11), (0, 1)):
            with self.subTest(source=source, destination=destination):
                self.driver.execute_query("MATCH (n) DETACH DELETE n")
                self.driver.execute_query(
                    "CREATE (a:ServiceNode {id: 0}), (b:ServiceNode {id: 1}), "
                    "(a)-[:OUTFLOW]->(:Hyperedge {id: 1})-[:INFLOW]->(b)"
                )
                reloaded = False

                def replace_workflow(tx):
                    tx.run("MATCH (n:ServiceNode) WITH n ORDER BY n.id "
                           "SET n._load_lock = true REMOVE n._load_lock").consume()
                    tx.run("MATCH (n:ServiceNode) DETACH DELETE n").consume()
                    tx.run("MATCH (e:Hyperedge) DETACH DELETE e").consume()
                    tx.run(
                        "CREATE (a:ServiceNode {id: $source}), (b:ServiceNode {id: $destination}), "
                        "(a)-[:OUTFLOW]->(:Hyperedge {id: 2})-[:INFLOW]->(b)",
                        source=source, destination=destination,
                    ).consume()

                def reload_before_lock(tx, query, *args, **kwargs):
                    nonlocal reloaded
                    if not reloaded and "SET n._hotswap_lock" in query:
                        with self.driver.session() as session:
                            session.execute_write(replace_workflow)
                        reloaded = True
                    return run(tx, query, *args, **kwargs)

                with patch.object(Transaction, "run", reload_before_lock):
                    status, _, body = self.request("/hotswap", payload={"edges": EDGES}, headers=headers)

                self.assertTrue(reloaded)
                self.assertEqual(status, 400, body)
                self.assertIn("The workflow changed during the hot-swap", body["error"])
                edges = self.driver.execute_query(
                    "MATCH (e:Hyperedge) OPTIONAL MATCH (s:ServiceNode)-[:OUTFLOW]->(e) "
                    "OPTIONAL MATCH (e)-[:INFLOW]->(d:ServiceNode) "
                    "RETURN e.id AS id, s.id AS source, d.id AS destination"
                ).records
                self.assertEqual([dict(edge) for edge in edges], [{"id": 2, "source": source, "destination": destination}])

    def test_topology_retries_a_hot_swap_that_keeps_node_and_edge_ids(self):
        from neo4j import Transaction

        initial = {"id": 7, "label": "first", "sources": [0, 1], "destinations": [2, 3]}
        replacement = dict(initial, label="second", sources=[2, 3], destinations=[0, 1])
        api.apply_hotswap_neo4j(self.driver, [initial])
        run = Transaction.run
        needs_swap = True

        def swap_before_validation(tx, query, *args, **kwargs):
            nonlocal needs_swap
            if needs_swap and query.startswith("MATCH (n:ServiceNode)") and "RETURN n.id AS id" not in query:
                needs_swap = False
                api.apply_hotswap_neo4j(self.driver, [replacement])
            return run(tx, query, *args, **kwargs)

        with patch.object(Transaction, "run", swap_before_validation):
            status, _, topology = self.request("/topology")
        self.assertFalse(needs_swap)
        self.assertEqual(status, 200)
        self.assertEqual([node["id"] for node in topology["nodes"]], [0, 1, 2, 3])
        self.assertEqual(len(topology["edges"]), 1)
        edge = topology["edges"][0]
        self.assertEqual((edge["id"], edge["label"], edge["source"]), (7, "second", 2))
        self.assertEqual(sorted(edge["sources"]), [2, 3])
        self.assertEqual(sorted(edge["destinations"]), [0, 1])

    def test_topology_round_trip_preserves_only_explicit_feedback_settings(self):
        headers = {"Authorization": f"Bearer {self.token}"}
        forward = dict(EDGES[0], is_feedback=True)
        back = {"id": 2, "label": "BACK", "source": 1, "destinations": [0], "is_feedback": False}

        def save(edges):
            status, _, response = self.request("/hotswap", payload={"edges": edges}, headers=headers)
            self.assertEqual(status, 200, response)

        def read_edges():
            status, _, response = self.request("/topology")
            self.assertEqual(status, 200, response)
            return response["edges"]

        save([forward, back])
        edges = read_edges()
        self.assertEqual([edge["is_feedback"] for edge in edges], [True, False])
        self.assertEqual([edge["status"] for edge in edges], ["ACTIVE", "IDLE"])
        save(edges)
        self.assertEqual(read_edges(), edges)

        # Clearing the forward override still lets detection pick it because the back edge is forbidden.
        save([dict(edges[0], is_feedback=None), edges[1]])
        detected, back = read_edges()
        self.assertEqual(detected["status"], "ACTIVE")
        self.assertNotIn("is_feedback", detected)
        self.assertIs(back["is_feedback"], False)

        # The auto-detected edge can be sent back after removing the loop.
        save([detected])
        self.assertEqual(read_edges(), [dict(detected, status="IDLE")])

    def test_concurrent_hot_swaps_and_policy_write_commit_complete_updates(self):
        routes = (
            [
                {"id": 10, "label": "SYNC", "sources": [0, 1], "destinations": [2], "is_blocking": True},
                {"id": 11, "label": "FANOUT", "source": 2, "destinations": [3], "is_blocking": False},
            ],
            [
                {"id": 10, "label": "THIN", "source": 0, "destinations": [2, 3], "is_blocking": False},
                {"id": 12, "label": "JOIN", "sources": [1, 2], "destinations": [3], "is_blocking": True},
            ],
        )
        launch = threading.Barrier(3, timeout=WAIT)
        headers = {"Authorization": f"Bearer {self.token}"}

        def post(path, payload):
            launch.wait()
            return self.request(path, payload=payload, headers=headers)

        with ThreadPoolExecutor(max_workers=3) as clients:
            swaps = [clients.submit(post, "/hotswap", {"edges": edges}) for edges in routes]
            update = clients.submit(post, "/policy", POLICY)
            for swap in swaps:
                status, _, body = swap.result(WAIT)
                self.assertEqual(status, 200)
                self.assertEqual(body["hyperedges"], 2)
            status, _, body = update.result(WAIT)
            self.assertEqual(status, 200)
            self.assertEqual(body["policy"], POLICY["policy"])

        status, _, topology = self.request("/topology")
        self.assertEqual(status, 200)
        self.assertEqual([node["id"] for node in topology["nodes"]], [0, 1, 2, 3])

        # The final graph must be one complete replacement, including every endpoint.
        def edge_signature(edge):
            sources = edge["sources"] if "sources" in edge else [edge["source"]]
            return (
                edge["id"], edge["label"], edge["is_blocking"],
                sorted(sources), sorted(edge["destinations"]),
            )

        actual = [edge_signature(edge) for edge in topology["edges"]]
        expected = [[edge_signature(edge) for edge in route] for route in routes]
        self.assertIn(actual, expected)
        self.assertEqual(self.request("/policy")[2]["policy"], POLICY["policy"])

        invalid_edges = [dict(EDGES[0], destinations=[99])]
        status, _, body = self.request("/hotswap", payload={"edges": invalid_edges}, headers=headers)
        self.assertEqual(status, 400)
        self.assertIn("unknown destination node ID: 99", body["error"])
        status, _, after = self.request("/topology")
        self.assertEqual(status, 200)
        self.assertEqual(after["nodes"], topology["nodes"])
        self.assertEqual([edge_signature(edge) for edge in after["edges"]], actual)
