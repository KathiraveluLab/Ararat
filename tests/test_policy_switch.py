"""
Switches the placement policy of a workflow that is under way.

TestSamePlacement compares the Python and the Mojo placement and needs only Mojo. The other tests need an empty,
disposable Neo4j in ARARAT_RECOVERY_TEST_URI, like the tests in test_neo4j_worker_recovery.py.
"""

from concurrent.futures import ThreadPoolExecutor
import copy
import json
import os
from pathlib import Path
import random
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory
import threading
import time
import unittest
from unittest.mock import MagicMock, patch
import urllib.error
import urllib.request

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from scripts.northbound_api import NorthboundServer, get_provenance_neo4j, set_policy_neo4j  # noqa: E402
from scripts.placement import POLICY_WEIGHTS, WEIGHTS, Host, Link, Service, place_services  # noqa: E402
from scripts.policy_switch import MAX_ATTEMPTS, NOT_PLACED, OTHER_HOSTS, policy_weights, switch_policy  # noqa: E402

MOJO = shutil.which("mojo")
URI = os.getenv("ARARAT_RECOVERY_TEST_URI")
WAIT = 60
SERVICE = "import sys\nopen(sys.argv[sys.argv.index('--json-out') + 1], 'w').write('{\"x\": 1}')\n"


def run_probe(*arguments):
    process = subprocess.run(
        [MOJO, "-I", ".", "tests/placement_probe.mojo", *map(str, arguments)],
        cwd=ROOT, capture_output=True, text=True, timeout=180,
    )
    if process.returncode:
        raise AssertionError(process.stdout + process.stderr)
    return json.loads(process.stdout.partition("RESULT ")[2])


def random_problem(rng):
    """A network with room for some of the services. Many hosts are alike, so that ties are common."""
    def pick(*common):
        return rng.choice([*common, round(rng.uniform(min(common), max(common)), 3)])

    hosts = []
    for i in range(rng.randint(1, 12)):
        cpu, memory = pick(50.0, 100.0), pick(512.0, 1024.0)
        hosts.append({
            "id": i, "name": rng.choice(["Edge"] * 12 + ["SDN", "CLIENT"]), "cpu_capacity": cpu, "memory_capacity": memory,
            "available_cpu": cpu - rng.choice([0.0, 0.0, 15.0, 33.3]), "available_memory": memory - rng.choice([0.0, 128.0]),
            "idle_power_w": pick(0.0, 100.0), "peak_power_w": pick(200.0, 300.0), "pue": pick(1.0, 1.25),
            "carbon_intensity": pick(30.0, 614.0), "unit_cpu_cost": pick(0.02, 0.08),
        })
    links = []
    for _ in range(rng.randint(0, 3 * len(hosts))):
        bandwidth = pick(100.0, 1000.0)
        links.append({
            "source": rng.randrange(len(hosts)), "bandwidth": bandwidth, "latency": pick(5.0, 10.0),
            "available_bandwidth": bandwidth - rng.choice([0.0, 0.0, 55.0]),
            "energy_per_mbps_w": pick(0.001, 0.002), "unit_bw_cost": pick(0.001, 0.005),
        })
    services = [
        {"id": i, "name": f"S{i}", "cpu": pick(5.0, 60.0), "memory": pick(64.0, 512.0), "bandwidth": pick(0.0, 100.0, 300.0)}
        for i in range(rng.randint(1, 8))
    ]
    weights = rng.choice([
        *POLICY_WEIGHTS,
        [pick(0.0, 1.0), pick(0.0, 0.1), pick(0.0, 5.0), pick(0.0, 20.0), pick(0.0, 500.0)],
        [0.0] * 5, [0.5, 0.01, 1e9, 1e9, 1e9], [1e308] * 5,
    ])
    return {"hosts": hosts, "links": links, "services": services, "weights": weights}


@unittest.skipUnless(MOJO, "requires Mojo")
class TestSamePlacement(unittest.TestCase):
    """The API places with scripts/placement.py and the orchestrator with Mojo. They have to agree exactly."""

    def test_random_networks(self):
        rng = random.Random(89)
        problems = [random_problem(rng) for _ in range(1500)]
        with TemporaryDirectory() as directory:
            path = Path(directory) / "problems.json"
            path.write_text(json.dumps(problems), encoding="utf-8")
            expected = run_probe("choose", path)
        self.assertEqual(len(expected), len(problems))
        seen = {"placed": 0, "unplaced": 0, "without link": 0}
        for problem, wanted in zip(copy.deepcopy(problems), expected, strict=True):
            hosts = [Host(**host) for host in problem["hosts"]]
            links = [Link(**link) for link in problem["links"]]
            weights = problem["weights"]
            placements = place_services(
                hosts, links, [Service(**service) for service in problem["services"]],
                POLICY_WEIGHTS[weights] if isinstance(weights, str) else weights,
            )
            result = [[-1 if host is None else host.id, -1 if link is None else link] for host, link in placements]
            for host, link in result:
                seen["unplaced" if host == -1 else "without link" if link == -1 else "placed"] += 1
            result += [[host.available_cpu, host.available_memory] for host in hosts]
            result += [link.available_bandwidth for link in links]
            self.assertEqual(result, wanted, problem)
        # Problems that all have the same outcome would prove nothing.
        self.assertGreater(min(seen.values()), 300, seen)


class TestSwitchTransaction(unittest.TestCase):
    """What happens around the transaction, without a database."""

    def driver(self, *outcomes):
        """A driver whose transactions fail or, for None, commit. It has no nodes."""
        driver = MagicMock()
        session = driver.session.return_value.__enter__.return_value
        self.transactions = session.begin_transaction
        self.transactions.return_value.__enter__.return_value.commit.side_effect = outcomes
        self.transactions.return_value.__exit__.return_value = False
        return driver

    def test_deadlock_is_tried_again(self):
        from neo4j.exceptions import TransientError

        driver = self.driver(TransientError("deadlock"), TransientError("deadlock"), None)
        with patch("time.sleep"):
            result = switch_policy(driver, "CARBON_AWARE", policy_weights("CARBON_AWARE"))
        self.assertEqual(result["moved"], [])
        self.assertEqual(self.transactions.call_count, 3)

    def test_gives_up_after_some_attempts_with_an_answer(self):
        from neo4j.exceptions import TransientError

        driver = self.driver(*[TransientError("deadlock")] * MAX_ATTEMPTS)
        with NorthboundServer(("127.0.0.1", 0), driver) as server, patch("scripts.policy_switch.time.sleep"):
            thread = threading.Thread(target=server.serve_forever)
            thread.start()
            try:
                request = urllib.request.Request(
                    f"http://127.0.0.1:{server.server_address[1]}/policy", data=b'{"policy": "CARBON_AWARE"}',
                )
                with patch("sys.stderr"), self.assertRaises(urllib.error.HTTPError) as caught:
                    urllib.request.urlopen(request, timeout=WAIT)
                with caught.exception as error:
                    self.assertEqual(error.code, 503)
                    self.assertIn("Please retry", json.load(error)["error"])
            finally:
                server.shutdown()
                thread.join()
        self.assertEqual(self.transactions.call_count, MAX_ATTEMPTS)

    def test_given_weights_replace_those_of_the_policy(self):
        self.assertEqual(policy_weights("CARBON_AWARE", {"carbon_w": 0, "policy": "CARBON_AWARE"}), {
            "lambda_w": 0.5, "mu_w": 0.01, "eta_w": 0.0, "carbon_w": 0.0, "kappa_w": 0.0,
        })


# What a placement has written: per node its needs' host, policy and reservation, and what is left everywhere.
SNAPSHOT = (
    "MATCH (n:ServiceNode) OPTIONAL MATCH (n)-[m:MAPPED_TO]->(h:NetworkNode) WITH n, m, h ORDER BY n.id "
    "WITH collect([n.id, n.placement_policy, n.placement_weights, n.placement_host, h.name, "
    "m.cpu, m.memory, m.bandwidth, m.link]) AS nodes "
    "MATCH (h:NetworkNode) WITH nodes, h ORDER BY h.id "
    "WITH nodes, collect([h.name, h.available_cpu, h.available_memory]) AS hosts "
    "MATCH (:NetworkNode)-[l:LINK]->(:NetworkNode) WITH nodes, hosts, l ORDER BY l.position "
    "RETURN nodes, hosts, collect(l.available_bandwidth) AS links"
)


@unittest.skipUnless(MOJO and URI, "requires Mojo and an empty, disposable Neo4j")
class TestPolicySwitch(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from neo4j import GraphDatabase

        cls.auth = (os.getenv("ARARAT_RECOVERY_TEST_USER", "neo4j"), os.environ["ARARAT_RECOVERY_TEST_PASSWORD"])
        cls.driver = GraphDatabase.driver(URI, auth=cls.auth, warn_notification_severity=None)
        cls.addClassCleanup(cls.driver.close)
        if cls.query("MATCH (n) RETURN n LIMIT 1"):
            raise RuntimeError("ARARAT_RECOVERY_TEST_URI must point to an empty, disposable database")
        cls.env = dict(os.environ, NEO4J_URI=URI, NEO4J_USER=cls.auth[0], NEO4J_PASSWORD=cls.auth[1])

    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.scratch = Path(directory.name)
        self.addCleanup(lambda: self.query("MATCH (n) DETACH DELETE n"))

    @classmethod
    def query(cls, cypher, **parameters):
        with cls.driver.session() as session:
            return session.run(cypher, parameters).data()

    # Running workflows

    def ararat(self, *arguments):
        process = subprocess.run(
            [MOJO, "main.mojo", *map(str, arguments)],
            cwd=ROOT, env=self.env, capture_output=True, text=True, timeout=90,
        )
        output = process.stdout + process.stderr
        self.assertEqual(process.returncode, 0, output)
        return output

    def start(self, nodes, policy="LATENCY_FIRST", edges=(), *, place=True, iterations=0):
        """Places a workflow and runs some of its nodes. A node can be given by its needs only."""
        nodes = [{"id": i, "name": f"P{i}", **node} for i, node in enumerate(nodes)]
        path = self.scratch / "workflow.yaml"  # JSON is YAML as well.
        path.write_text(json.dumps({"nodes": nodes, "edges": list(edges), "placement_policy": policy}), encoding="utf-8")
        return self.ararat(path, "--backend", "neo4j", "--iterations", iterations, *["--place"] * place)

    def resume(self, iterations):
        return self.ararat("--resume", "--iterations", iterations)

    def set_status(self, status, *ids):
        self.query("MATCH (n:ServiceNode) WHERE n.id IN $ids SET n.status = $status", ids=ids, status=status)

    # Looking at the result

    def hosts(self):
        rows = self.query(
            "MATCH (n:ServiceNode) OPTIONAL MATCH (n)-[:MAPPED_TO]->(h:NetworkNode) RETURN h.name AS host ORDER BY n.id"
        )
        return [row["host"] for row in rows]

    def snapshot(self):
        return self.query(SNAPSHOT)[0]

    def records(self):
        """Node, host and policy of each execution, oldest first."""
        rows = self.query(
            "MATCH (r:ExecutionRecord) RETURN r.node_id AS node, r.host AS host, r.policy AS policy ORDER BY r.timestamp_utc"
        )
        return [(row["node"], row["host"], row["policy"]) for row in rows]

    def check_reservations(self):
        """What is left on each host and link is what the bindings leave there, and never less than nothing."""
        for host in self.query(
            "MATCH (h:NetworkNode) OPTIONAL MATCH (h)<-[m:MAPPED_TO]-() "
            "WITH h, sum(coalesce(m.cpu, 0)) AS cpu, sum(coalesce(m.memory, 0)) AS memory "
            "RETURN h.name AS name, h.available_cpu AS cpu, h.available_memory AS memory, "
            "h.cpu_capacity - cpu AS free_cpu, h.memory_capacity - memory AS free_memory"
        ):
            self.assertAlmostEqual(host["cpu"], host["free_cpu"], msg=host)
            self.assertAlmostEqual(host["memory"], host["free_memory"], msg=host)
            self.assertGreaterEqual(min(host["cpu"], host["memory"]), 0, host)
        for link in self.query(
            "MATCH (h:NetworkNode)-[l:LINK]->() OPTIONAL MATCH (h)<-[m:MAPPED_TO {link: l.position}]-() "
            "WITH l, sum(coalesce(m.bandwidth, 0)) AS used "
            "RETURN l.position AS link, l.available_bandwidth AS left, l.bandwidth - used AS free"
        ):
            self.assertAlmostEqual(link["left"], link["free"], msg=link)
            self.assertGreaterEqual(link["left"], 0, link)
        different = self.query(
            "MATCH (n:ServiceNode) OPTIONAL MATCH (n)-[:MAPPED_TO]->(h:NetworkNode) "
            "WITH n, collect(h.name) AS hosts WHERE hosts <> CASE WHEN n.placement_host IS NULL THEN [] ELSE [n.placement_host] END "
            "RETURN n.id AS node, n.placement_host AS saved, hosts"
        )
        self.assertEqual(different, [])

    # Tests

    def test_switch_moves_the_nodes_that_have_not_started(self):
        # Before, the hosts stayed Paris, Berlin and Prague, but the records of P1 and P2 said CARBON_AWARE.
        self.start([{}] * 3, iterations=1)
        self.assertEqual(self.hosts(), ["Paris", "Berlin", "Prague"])
        first = self.records()[0][0]
        result = set_policy_neo4j(self.driver, "CARBON_AWARE")

        before = ["Paris", "Berlin", "Prague"]
        self.assertEqual(result["moved"], [
            {"node_id": i, "name": f"P{i}", "from": before[i], "to": "Paris"} for i in range(3) if i != first and i != 0
        ])
        self.assertEqual((result["status"], result["policy"], result["unplaced"]), ("updated", "CARBON_AWARE", []))
        self.assertNotIn("note", result)
        self.check_reservations()
        after = [before[i] if i == first else "Paris" for i in range(3)]
        self.assertEqual(self.hosts(), after)

        self.resume(2)
        self.assertEqual(self.hosts(), after)
        self.assertEqual(sorted(self.records()), [
            (i, after[i], "LATENCY_FIRST" if i == first else "CARBON_AWARE") for i in range(3)
        ])

    def test_switch_before_the_start_places_like_the_file_would(self):
        # The order in the file decides who chooses first, not the IDs.
        nodes = [{"id": 8 - i, "cpu": 20 + 9 * i, "memory": 100 + 90 * i, "bandwidth": 60 * i} for i in range(9)]
        placed = {}
        for policy in POLICY_WEIGHTS:
            self.start(nodes, policy)
            placed[policy] = self.snapshot()
        self.assertGreater(len({json.dumps(hosts["hosts"]) for hosts in placed.values()}), 2)
        for policy in POLICY_WEIGHTS:
            with self.subTest(policy=policy):
                set_policy_neo4j(self.driver, policy)
                self.assertEqual(self.snapshot(), placed[policy])
                self.check_reservations()

    def test_api_and_orchestrator_write_the_same(self):
        rng = random.Random(7)
        self.start([
            {"cpu": rng.choice([15, 40, 62.5]), "memory": rng.choice([128, 300.1]), "bandwidth": rng.choice([0, 100, 4000, 0.3])}
            for _ in range(24)
        ])
        steps = []
        for number in range(12):
            policy = rng.choice(list(POLICY_WEIGHTS))
            weights = policy_weights(policy, {name: round(rng.uniform(0, 9), 2) for name in WEIGHTS} if number % 3 == 2 else {})
            statements = [
                f"MATCH (n:ServiceNode {{id: {i}}}) SET n.status = '{rng.choice(['PENDING', 'PENDING', 'RUNNING', 'COMPLETED'])}'"
                for i in range(24)
            ]
            if number == 0:  # Both start with nothing placed.
                statements = [
                    "MATCH (:ServiceNode)-[m:MAPPED_TO]->() DELETE m",
                    "MATCH (n:ServiceNode) SET n.status = 'PENDING' "
                    "REMOVE n.placement_policy, n.placement_weights, n.placement_host",
                ]
            store = f"MERGE (p:ControlPolicy {{id: 'active'}}) SET p.policy = '{policy}'" + "".join(
                f", p.{name} = {weight}" for name, weight in weights.items()
            )
            steps.append((statements, store, policy, weights))

        by_api = []
        unplaced = 0
        for statements, _, policy, weights in steps:
            for statement in statements:
                self.query(statement)
            unplaced += len(switch_policy(self.driver, policy, weights)["unplaced"])
            self.check_reservations()
            by_api.append(self.snapshot())
        self.assertGreater(unplaced, 0)
        path = self.scratch / "steps.json"
        path.write_text(json.dumps(
            [{"statements": [*statements, store], "show": SNAPSHOT} for statements, store, _, _ in steps]
        ), encoding="utf-8")
        by_mojo = run_probe("switch", path, URI, *self.auth)
        for number, (first, second) in enumerate(zip(by_api, by_mojo, strict=True)):
            self.assertEqual(first, second, f"step {number}")

    def test_running_and_finished_nodes_keep_what_they_reserve(self):
        # CARBON_AWARE wants Paris for all of them, but P0 and P1 hold on to most of it.
        self.start([{"cpu": 50}, {"cpu": 40}, {"cpu": 10}, {"cpu": 10}], "CARBON_AWARE")
        self.assertEqual(self.hosts(), ["Paris", "Paris", "Paris", "Zurich"])
        self.set_status("RUNNING", 0)
        self.set_status("COMPLETED", 1)
        moved = set_policy_neo4j(self.driver, "COST_AWARE")["moved"]
        self.assertEqual([move["node_id"] for move in moved], [2, 3])
        self.assertEqual(self.hosts()[:2], ["Paris", "Paris"])
        self.assertNotIn("Paris", self.hosts()[2:])
        self.check_reservations()
        # Only P2 fits next to them. The nodes that failed or are blocked do not run again either.
        set_policy_neo4j(self.driver, "CARBON_AWARE")
        self.assertEqual(self.hosts(), ["Paris", "Paris", "Paris", "Zurich"])
        self.set_status("FAILED", 2)
        self.set_status("BLOCKED", 3)
        self.assertEqual(set_policy_neo4j(self.driver, "COST_AWARE")["moved"], [])
        self.check_reservations()

    def test_same_policy_again_moves_nothing_but_other_weights_do(self):
        self.start([{}] * 3)
        weights = {"carbon_w": 0.5, "eta_w": 0}
        moved = set_policy_neo4j(self.driver, "CARBON_AWARE", weights)["moved"]
        self.assertTrue(moved)
        self.set_status("COMPLETED", 0)
        before = self.snapshot()
        self.assertEqual(set_policy_neo4j(self.driver, "CARBON_AWARE", weights)["moved"], [])
        self.assertEqual(self.snapshot(), before)
        # LATENCY_FIRST spreads the nodes, and so does CARBON_AWARE if carbon does not count.
        self.set_status("PENDING", 0)
        set_policy_neo4j(self.driver, "CARBON_AWARE", {"carbon_w": 0})
        self.assertEqual(self.hosts(), ["Paris", "Berlin", "Prague"])
        self.resume(1)
        self.assertEqual(self.query("MATCH (r:ExecutionRecord) RETURN r.policy AS policy, r.policy_weights AS weights"), [
            {"policy": "CARBON_AWARE", "weights": [0.5, 0.01, 0.0, 0.0, 0.0]},
        ])

    def test_node_that_fits_on_no_host_after_the_switch(self):
        # CARBON_AWARE puts the small nodes together. If only the free room counts, each host gets one of them,
        # and then none has 95 CPU left.
        self.start([{"cpu": 7}] * 12 + [{"cpu": 95, "name": "Large"}], "CARBON_AWARE")
        host = self.hosts()[12]
        self.assertIsNotNone(host)
        result = set_policy_neo4j(self.driver, "LATENCY_FIRST", {"mu_w": 0})
        large = {"node_id": 12, "name": "Large"}
        self.assertEqual(result["unplaced"], [large])
        self.assertIn({**large, "from": host, "to": None}, result["moved"])
        self.assertIsNone(self.hosts()[12])
        # Sending the same again moves nothing, but the node still has no host.
        result = set_policy_neo4j(self.driver, "LATENCY_FIRST", {"mu_w": 0})
        self.assertEqual((result["moved"], result["unplaced"]), ([], [large]))
        self.check_reservations()
        # It still runs, and its record does not claim a host.
        self.resume(13)
        self.assertIn((12, None, "LATENCY_FIRST"), self.records())
        self.set_status("PENDING", 12, *range(12))
        self.assertIn({**large, "from": None, "to": host}, set_policy_neo4j(self.driver, "CARBON_AWARE")["moved"])
        self.check_reservations()

    LOOP = (
        {"id": 1, "label": "AB", "source": 0, "destinations": [1]},
        {"id": 2, "label": "BA", "source": 1, "destinations": [0]},
    )

    def test_node_moves_between_two_rounds_of_a_loop(self):
        self.start([{}] * 2, edges=self.LOOP, iterations=1)
        self.assertEqual(self.hosts(), ["Paris", "Berlin"])
        # P0 is done with its round and P1 is running it, so both stay for now.
        self.set_status("RUNNING", 1)
        self.assertEqual(set_policy_neo4j(self.driver, "COST_AWARE")["moved"], [])
        self.set_status("PENDING", 1)
        # P1 had its turn under the old policy. Then both start the next round on another host.
        output = self.resume(3)
        self.assertIn("[Placement] COST_AWARE moved Node 0 (P0) from Paris to ", output)
        self.assertIn("[Placement] COST_AWARE moved Node 1 (P1) from Berlin to ", output)
        self.assertEqual(output.count("[Placement]"), 2)
        hosts = self.hosts()
        self.assertEqual(self.records(), [
            (0, "Paris", "LATENCY_FIRST"), (1, "Berlin", "LATENCY_FIRST"),
            (0, hosts[0], "COST_AWARE"), (1, hosts[1], "COST_AWARE"),
        ])
        self.assertEqual(self.query("MATCH (n:ServiceNode) RETURN DISTINCT n.placement_policy AS policy"), [{"policy": "COST_AWARE"}])
        self.check_reservations()

    def test_node_moves_when_its_worker_was_lost(self):
        self.start([{"retry_on_worker_loss": True}, {}])
        self.query(
            "MATCH (n:ServiceNode {id: 0}) SET n.status = 'RUNNING', n.claim_token = 'lost', n.claimed_by = 'crashed', "
            "n.claim_expires_ms = 0, n.execution_id = 'lost'"
        )
        self.set_status("COMPLETED", 1)
        self.assertEqual(set_policy_neo4j(self.driver, "COST_AWARE")["moved"], [])
        self.assertIn("COST_AWARE moved Node 0 (P0) from Paris to ", self.resume(1))
        self.assertEqual(self.records(), [(0, "Paris", "LATENCY_FIRST"), (0, self.hosts()[0], "COST_AWARE")])
        self.check_reservations()

    def test_reused_result_has_no_host(self):
        script = self.scratch / "service.py"
        script.write_text(SERVICE, encoding="utf-8")
        node = {"platform": "local", "image": str(script), "json_io": True, "reuse": True}
        for expected in ("Paris", None):  # The second time, the service does not run anywhere.
            self.start([node], iterations=1)
            self.assertEqual(self.records(), [(0, expected, "LATENCY_FIRST")])
            self.assertEqual(self.hosts(), ["Paris"])

    def test_workflow_without_place(self):
        output = self.start([{}] * 2, place=False, iterations=1)
        result = set_policy_neo4j(self.driver, "CARBON_AWARE")
        self.assertEqual((result["moved"], result["unplaced"], result["note"]), ([], [], NOT_PLACED))
        output += self.resume(1)
        for text in ("UnknownPropertyKey", "UnknownRelationshipType", "placement_"):
            self.assertNotIn(text, output)
        # As before, the record names the active policy. Without a host it did not decide anything.
        self.assertEqual([(host, policy) for _, host, policy in self.records()], [
            (None, "LATENCY_FIRST"), (None, "CARBON_AWARE"),
        ])
        for entity in get_provenance_neo4j(self.driver)["@graph"]:
            self.assertNotIn("location", entity)
            self.assertNotIn("ararat:policyWeights", entity)

    def test_workflow_that_an_older_version_placed(self):
        self.start([{}] * 3, iterations=1)
        self.query(
            "MATCH (n:ServiceNode) REMOVE n.cpu, n.memory, n.bandwidth, n.placement_order, n.placement_policy, "
            "n.placement_weights, n.placement_host"
        )
        self.query("MATCH (h:NetworkNode) REMOVE h.pue, h.idle_power_w, h.peak_power_w, h.carbon_intensity, h.unit_cpu_cost")
        self.query("MATCH ()-[l:LINK]->() REMOVE l.position, l.energy_per_mbps_w, l.unit_bw_cost")
        self.query("MATCH ()-[m:MAPPED_TO]->() REMOVE m.link")
        self.query("MATCH (r:ExecutionRecord) REMOVE r.host, r.policy_weights")
        before = self.hosts()
        result = set_policy_neo4j(self.driver, "CARBON_AWARE")
        self.assertEqual((result["moved"], result["note"]), ([], OTHER_HOSTS))
        self.resume(2)
        self.assertEqual(self.hosts(), before)
        self.assertEqual([policy for _, _, policy in self.records()], ["LATENCY_FIRST", "CARBON_AWARE", "CARBON_AWARE"])
        self.assertEqual({host for _, host, _ in self.records()}, {None})
        get_provenance_neo4j(self.driver)

    def test_switch_waits_for_a_claim_and_leaves_that_node(self):
        self.start([{}] * 3)
        with ThreadPoolExecutor() as pool, self.driver.session() as session:
            with session.begin_transaction() as claim:
                # A worker has claimed node 1, but its transaction is not over yet.
                claim.run("MATCH (n:ServiceNode {id: 1}) SET n.status = 'RUNNING'").consume()
                switched = pool.submit(set_policy_neo4j, self.driver, "CARBON_AWARE")
                time.sleep(1)
                self.assertFalse(switched.done())
                self.assertEqual(self.query("MATCH (p:ControlPolicy) RETURN p.policy AS policy"), [{"policy": "LATENCY_FIRST"}])
                claim.commit()
            moved = switched.result(WAIT)["moved"]
        self.assertEqual([move["node_id"] for move in moved], [2])
        self.assertEqual(self.hosts(), ["Paris", "Berlin", "Paris"])
        self.check_reservations()

    def test_records_stay_right_while_workers_run_and_the_policy_changes(self):
        """Two loops, three workers and a switch now and then. Each record has to name a host that its policy chose."""
        edges = [
            {"id": 2 * i + part, "label": f"E{2 * i + part}", "source": i + 3 * part, "destinations": [i + 3 * (1 - part)]}
            for i in range(3) for part in range(2)
        ]
        self.start([{"cpu": 30}] * 6, edges=edges)
        # Into files, because a worker stops when it has filled a pipe that nobody reads.
        logs = [self.scratch / f"worker{i}.log" for i in range(3)]
        workers = []
        for log in logs:
            with log.open("w") as sink:
                workers.append(subprocess.Popen(
                    [MOJO, "main.mojo", "--resume", "--iterations", "25"], cwd=ROOT, env=self.env,
                    stdout=sink, stderr=subprocess.STDOUT,
                ))
            self.addCleanup(workers[-1].wait)
            self.addCleanup(workers[-1].kill)
        switches = 0
        deadline = time.monotonic() + 300
        while any(worker.poll() is None for worker in workers):
            self.assertLess(time.monotonic(), deadline, [log.read_text() for log in logs])
            set_policy_neo4j(self.driver, ("CARBON_AWARE", "LATENCY_FIRST", "COST_AWARE")[switches % 3])
            switches += 1
            self.check_reservations()
            time.sleep(0.1)
        for worker, log in zip(workers, logs, strict=True):
            self.assertEqual(worker.returncode, 0, log.read_text())
        records = self.records()
        self.assertEqual(len(records), 75)
        self.assertEqual({policy for _, _, policy in records}, {"CARBON_AWARE", "LATENCY_FIRST", "COST_AWARE"})
        # Six nodes of 30 CPU: CARBON_AWARE has them in Paris and Zurich, where COST_AWARE has none.
        chosen = {policy: {host for _, host, by in records if by == policy} for policy in ("CARBON_AWARE", "COST_AWARE")}
        self.assertFalse(chosen["CARBON_AWARE"] & chosen["COST_AWARE"], chosen)

    def test_switch_over_http_reaches_the_crate_the_trace_and_a_bundle(self):
        """The whole way: a placed run, POST /policy, the other nodes, and what each reader of the records shows."""
        script = self.scratch / "service.py"
        script.write_text(SERVICE, encoding="utf-8")
        service = {"platform": "local", "image": str(script), "json_io": True}
        edges = [{"id": i, "label": f"E{i}", "source": i, "destinations": [i + 1]} for i in range(2)]
        self.start([service] * 3, edges=edges, iterations=1)
        with NorthboundServer(("127.0.0.1", 0), self.driver, "secret") as server:
            thread = threading.Thread(target=server.serve_forever)
            thread.start()
            try:
                def request(path, body=None):
                    message = urllib.request.Request(
                        f"http://127.0.0.1:{server.server_address[1]}{path}",
                        data=body and json.dumps(body).encode(), headers={"Authorization": "Bearer secret"},
                    )
                    with urllib.request.urlopen(message, timeout=WAIT) as reply:
                        return json.load(reply)

                reply = request("/policy", {"policy": "CARBON_AWARE", "carbon_w": 12})
                self.assertEqual([(move["from"], move["to"]) for move in reply["moved"]], [("Berlin", "Paris"), ("Prague", "Paris")])
                self.assertEqual(request("/policy")["carbon_w"], 12.0)
                self.resume(2)
                crate = request("/provenance")
            finally:
                server.shutdown()
                thread.join()
        entities = {entity["@id"]: entity for entity in crate["@graph"]}
        shown = [
            (e["ararat:nodeId"], entities[e["location"]["@id"]]["name"], e["ararat:policy"], e["ararat:policyWeights"][3])
            for e in crate["@graph"] if e["@id"].startswith("#exec-")
        ]
        self.assertEqual(shown, [
            (0, "Paris", "LATENCY_FIRST", "carbon_w=0.0"), (1, "Paris", "CARBON_AWARE", "carbon_w=12.0"),
            (2, "Paris", "CARBON_AWARE", "carbon_w=12.0"),
        ])

        bundle = self.scratch / "run.zip"
        for command in (
            ["run_bundle.py", "pack", str(self.scratch / "workflow.yaml"), "--output", str(bundle)],
            ["run_bundle.py", "verify", str(bundle)],
        ):
            process = subprocess.run([sys.executable, f"scripts/{command[0]}", *command[1:]], cwd=ROOT, env=self.env,
                                     capture_output=True, text=True, timeout=WAIT)
            self.assertEqual(process.returncode, 0, process.stdout + process.stderr)
        traces = [
            subprocess.run([sys.executable, "scripts/trace_data.py", "--node", "2", *source], cwd=ROOT, env=self.env,
                           capture_output=True, text=True, timeout=WAIT).stdout
            for source in ([], ["--bundle", str(bundle)])
        ]
        self.assertEqual(traces[0], traces[1])
        lines = traces[0].splitlines()
        self.assertEqual(len(lines), 3)
        self.assertTrue(lines[0].endswith("on Paris by CARBON_AWARE"), lines)
        self.assertTrue(lines[2].endswith("on Paris by LATENCY_FIRST"), lines)


if __name__ == "__main__":
    unittest.main()
