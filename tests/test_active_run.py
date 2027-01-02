"""
A workflow that is still running is not replaced by accident, and a worker whose workflow was replaced says so.
The live tests need an empty, disposable Neo4j in ARARAT_RECOVERY_TEST_URI, like those in
test_neo4j_worker_recovery.py. They build main.mojo once, so that two starts can be as close as a user's.
"""

import functools
import json
import os
from pathlib import Path
import re
import shutil
import signal
import subprocess
import sys
from tempfile import TemporaryDirectory
import threading
import time
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from database_proxy import DatabaseProxy  # noqa: E402
from scripts.northbound_api import apply_hotswap_neo4j, get_provenance_neo4j, get_topology_neo4j  # noqa: E402

MOJO = shutil.which("mojo")
URI = os.getenv("ARARAT_RECOVERY_TEST_URI")
REFUSED = "[Run Error] Not started, because"
LOST = "[Run Error] The workflow of this worker"

SERVICE = """\
from pathlib import Path
import sys, time
name, folder = sys.argv[1], Path({folder!r})
with open(folder / "log", "a") as log:
    log.write(name + "\\n")
until = time.monotonic() + 60
while (folder / (name + ".hold")).exists() and time.monotonic() < until:
    time.sleep(0.02)
print(name, "done")
"""


@functools.cache
def build_programs():
    folder = TemporaryDirectory()
    unittest.addModuleCleanup(folder.cleanup)
    programs = [f"{folder.name}/main", f"{folder.name}/probe"]
    for source, program in zip(("main.mojo", "tests/active_run_probe.mojo"), programs):
        built = subprocess.run([MOJO, "build", "-I", ".", source, "-o", program], cwd=ROOT, capture_output=True, text=True)
        if built.returncode != 0:
            raise RuntimeError(built.stdout + built.stderr)
    return programs


@unittest.skipUnless(MOJO, "requires Mojo")
class TestReplaceOption(unittest.TestCase):
    def test_resume_does_not_replace_anything(self):
        process = subprocess.run([MOJO, "main.mojo", "--resume", "--replace"], cwd=ROOT, capture_output=True, text=True,
                                 timeout=90, env=dict(os.environ, NEO4J_PASSWORD="unused"))
        self.assertNotEqual(process.returncode, 0)
        self.assertIn("--resume continues the saved workflow and cannot be combined with --replace", process.stdout + process.stderr)


class Running:
    """A process whose output is read while it runs."""

    def __init__(self, arguments, env):
        self.process = subprocess.Popen(
            arguments, cwd=ROOT, env=env, text=True, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
        )
        self.lines = []
        self.reader = threading.Thread(target=lambda: self.lines.extend(self.process.stdout), daemon=True)
        self.reader.start()

    @property
    def output(self):
        return "".join(self.lines)

    def end(self, timeout=60):
        code = self.process.wait(timeout=timeout)
        self.reader.join(timeout=10)
        return code, self.output

    def kill(self):
        if self.process.poll() is None:
            self.process.kill()
        self.process.wait(timeout=15)
        self.reader.join(timeout=10)
        self.process.stdin.close()
        self.process.stdout.close()


class Program(Running):
    """A running active_run_probe.mojo, which holds its own Neo4jOrchestrator."""

    def __init__(self, arguments, env):
        super().__init__(arguments, env)
        self.answered = 0
        self.answer()

    def answer(self, timeout=60):
        until = time.monotonic() + timeout
        while time.monotonic() < until:
            answers = [line for line in list(self.lines) if line.startswith("ANSWER ")]
            if len(answers) > self.answered:
                self.answered += 1
                return answers[self.answered - 1].removeprefix("ANSWER ").strip()
            time.sleep(0.01)
        raise AssertionError("no answer:\n" + self.output)

    def send(self, *command):
        self.process.stdin.write(" ".join(map(str, command)) + "\n")
        self.process.stdin.flush()

    def ask(self, *command):
        self.send(*command)
        return self.answer()


@unittest.skipUnless(MOJO and URI, "requires Mojo and an empty, disposable Neo4j")
class ActiveRunTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from neo4j import GraphDatabase

        cls.auth = (os.getenv("ARARAT_RECOVERY_TEST_USER", "neo4j"), os.environ["ARARAT_RECOVERY_TEST_PASSWORD"])
        cls.driver = GraphDatabase.driver(URI, auth=cls.auth, warn_notification_severity=None)
        cls.addClassCleanup(cls.driver.close)
        if cls.query("MATCH (n) RETURN n LIMIT 1"):
            raise RuntimeError("ARARAT_RECOVERY_TEST_URI must point to an empty, disposable database")
        cls.main, cls.probe = build_programs()

    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.scratch = Path(directory.name)
        self.service = self.scratch / "service.py"
        self.service.write_text(SERVICE.format(folder=str(self.scratch)), encoding="utf-8")
        self.env = dict(os.environ, NEO4J_URI=URI, NEO4J_USER=self.auth[0], NEO4J_PASSWORD=self.auth[1], PYTHONUNBUFFERED="1")
        self.addCleanup(lambda: self.query("MATCH (n) DETACH DELETE n"))

    @classmethod
    def query(cls, cypher, **parameters):
        with cls.driver.session() as session:
            return session.run(cypher, parameters).data()

    def workflow(self, name, count, services=True, edges=None, **fields):
        """A chain of nodes <name>0, <name>1, ... Their services wait while the file <node>.hold exists."""
        started = {"platform": "local", "image": str(self.service)} if services else {}
        nodes = [
            {"id": i, "name": f"{name}{i}", **started, **({"arguments": [f"{name}{i}"]} if services else {})}
            for i in range(count)
        ]
        if edges is None:
            edges = [{"id": i, "label": f"{name}-{i}", "source": i, "destinations": [i + 1]} for i in range(count - 1)]
        path = self.scratch / f"{name}.yaml"  # JSON is YAML as well.
        path.write_text(json.dumps({"workflow_name": f"Study {name}", "nodes": nodes, "edges": edges, **fields}))
        return path

    def hold(self, *names):
        for name in names:
            (self.scratch / f"{name}.hold").touch()

    def release(self, name):
        (self.scratch / f"{name}.hold").unlink()

    def started(self):
        log = self.scratch / "log"
        return log.read_text().split() if log.exists() else []

    def start(self, *arguments, uri=URI):
        process = Running([self.main, *map(str, arguments), "--backend", "neo4j"], dict(self.env, NEO4J_URI=uri))
        self.addCleanup(process.kill)
        return process

    def run_main(self, *arguments):
        return self.start(*arguments).end()

    def program(self, lease_ms=30_000):
        program = Program([self.probe, str(lease_ms)], self.env)
        self.addCleanup(program.kill)
        return program

    def wait_for(self, condition, message, timeout=30):
        until = time.monotonic() + timeout
        while time.monotonic() < until:
            result = condition()
            if result:
                return result
            time.sleep(0.02)
        self.fail(message)

    def wait_until_started(self, name, process=None):
        self.wait_for(lambda: name in self.started() or (process and process.process.poll() is not None),
                      f"{name} did not start")
        self.assertIn(name, self.started(), process.output if process else "")

    def nodes(self):
        return {row["name"]: row["status"] for row in self.query("MATCH (n:ServiceNode) RETURN n.name AS name, n.status AS status")}

    def records(self):
        return sorted(row["name"] for row in self.query("MATCH (r:ExecutionRecord) RETURN r.node_name AS name"))

    def workers(self):
        return self.query("MATCH (w:RunWorker) RETURN w.worker_id AS id, w.run_id AS run_id, "
                          "w.expires_ms > datetime.realtime().epochMillis AS live")

    def assert_refused(self, result, name, *reasons):
        code, output = result
        self.assertNotEqual(code, 0, output)
        self.assertIn(f"{REFUSED} 'Study {name}' is still running: ", output)
        for reason in reasons:
            self.assertIn(reason, output)
        self.assertNotIn("WORKFLOW", output)

    def assert_replaced(self, result, name, by):
        code, output = result
        self.assertNotEqual(code, 0, output)
        self.assertRegex(output, rf"{re.escape(LOST)}, 'Study {name}', is no longer in the database: 'Study {by}' has replaced it")
        self.assertNotIn("WORKFLOW", output, "a run that was replaced printed a summary")

    def assert_succeeded(self, result, count):
        code, output = result
        self.assertEqual(code, 0, output)
        self.assertIn("WORKFLOW COMPLETED SUCCESSFULLY", output)
        self.assertIn(f"{count} of {count} nodes completed at least once", output)
        self.assertNotIn("notification from DBMS", output)


class TestSecondStart(ActiveRunTest):
    def test_the_second_start_is_refused_and_changes_nothing(self):
        """The scenario of issue #87: the second workflow deleted the first one, which then reported success."""
        self.hold("A1")
        first = self.start(self.workflow("A", 3, placement_policy="CARBON_AWARE"), "--place")
        self.wait_until_started("A1", first)
        everything = ("MATCH (n) WHERE NOT n:RunLock OPTIONAL MATCH (n)-[r]->(m) "
                      "WITH n, r, m ORDER BY elementId(n), elementId(r) "
                      "RETURN labels(n) AS labels, properties(n) AS node, type(r) AS type, properties(r) AS edge, m.id AS to")
        before = self.query(everything)
        second = self.workflow("B", 2, services=False)
        self.assert_refused(self.run_main(second, "--place"), "A", "Node 1 (A1) is claimed by cli-worker-", "--replace")
        self.assertEqual(self.query(everything), before)
        self.release("A1")
        self.assert_succeeded(first.end(), 3)
        self.assertEqual(self.records(), ["A0", "A1", "A2"])

        # The first run signed off, so the second can start at once.
        self.assertEqual(self.workers(), [])
        self.assert_succeeded(self.run_main(second), 2)
        self.assertEqual(self.records(), ["B0", "B1"])

    def test_the_first_run_fails_if_the_second_replaces_it(self):
        self.hold("A1")
        first = self.start(self.workflow("A", 3), "--lease-ms", 1500)
        self.wait_until_started("A1", first)
        result = self.run_main(self.workflow("B", 2), "--replace")
        self.assert_succeeded(result, 2)
        self.assertIn("Replacing 'Study A', which was still running: Node 1 (A1) is claimed by cli-worker-", result[1])
        self.assert_replaced(first.end(), "A", "B")
        self.assertEqual(self.started(), ["A0", "A1", "B0", "B1"])
        self.assertEqual(self.records(), ["B0", "B1"])

    def test_a_worker_never_takes_a_node_of_the_workflow_that_replaced_its_own(self):
        self.hold("A0")
        first = self.start(self.workflow("A", 2), "--lease-ms", 1500)
        self.wait_until_started("A0", first)
        other = self.program()
        # Several nodes are ready, and one of the abandoned kind that any worker used to give up on.
        self.assertEqual(other.ask("replace", self.workflow("B", 3, edges=[])), "OK done")
        self.query("MATCH (n:ServiceNode {id: 2}) SET n.status = 'RUNNING', n.claim_token = 'lost', n.claim_expires_ms = 0")
        self.assert_replaced(first.end(), "A", "B")
        self.assertEqual(self.nodes(), {"B0": "PENDING", "B1": "PENDING", "B2": "RUNNING"})
        self.assertEqual(self.records(), [])

    def test_stopping_at_a_failure_of_the_other_workflow_is_no_result(self):
        self.hold("A0")
        first = self.start(self.workflow("A", 1), "--lease-ms", 1500, "--stop-on-failure")
        self.wait_until_started("A0", first)
        self.assertEqual(self.program().ask("replace", self.workflow("B", 1)), "OK done")
        self.query("MATCH (n:ServiceNode) SET n.status = 'FAILED'")
        self.assert_replaced(first.end(), "A", "B")

    def test_explain_works_while_a_workflow_runs(self):
        self.hold("A0")
        first = self.start(self.workflow("A", 1))
        self.wait_until_started("A0", first)
        code, output = self.run_main(self.workflow("B", 2), "--explain")
        self.assertEqual(code, 0, output)
        self.release("A0")
        self.assert_succeeded(first.end(), 1)


class TestWhatCountsAsActive(ActiveRunTest):
    def test_a_program_between_two_claims_is_active(self):
        program = self.program()
        second = self.workflow("B", 1, services=False)
        self.assertEqual(program.ask("load", self.workflow("A", 2, services=False)), "OK done")
        self.assert_refused(self.run_main(second), "A", "a worker (")  # It has loaded, but not claimed anything yet.
        self.assertEqual(program.ask("pass", "embedded"), "OK True")
        self.assertEqual(self.nodes(), {"A0": "COMPLETED", "A1": "PENDING"})
        self.assert_refused(self.run_main(second), "A", " is working on it")
        self.assertEqual(program.ask("close"), "OK done")
        self.assert_succeeded(self.run_main(second), 1)

    def test_a_service_longer_than_the_lease_leaves_no_gap(self):
        lease_ms = 1200
        program = self.program(lease_ms)
        self.hold("A0")
        program.ask("load", self.workflow("A", 2))
        program.send("pass", "embedded")
        self.wait_until_started("A0")
        time.sleep(2 * lease_ms / 1000)
        self.release("A0")
        self.assertEqual(program.answer(), "OK True")
        self.assertEqual(self.workers()[0] | {"run_id": ""}, {"id": "embedded", "run_id": "", "live": True})

    def test_a_killed_run_blocks_only_until_its_lease_ends(self):
        self.hold("A0")
        first = self.start(self.workflow("A", 1), "--lease-ms", 6000)
        self.wait_until_started("A0", first)
        first.process.send_signal(signal.SIGKILL)
        second = self.workflow("B", 1, services=False)
        result = self.run_main(second)
        self.assert_refused(result, "A")
        self.assertRegex(result[1], r"it no longer counts as running in [1-6] s")
        self.wait_for(lambda: self.query(
            "MATCH (n:ServiceNode), (w:RunWorker) WITH datetime.realtime().epochMillis AS now, n, w "
            "WHERE n.claim_expires_ms < now AND w.expires_ms < now RETURN n"), "the lease did not end")
        self.assert_succeeded(self.run_main(second), 1)
        self.assertEqual(self.workers(), [])

    def test_every_worker_counts(self):
        """The one that loaded the workflow may end first."""
        path = self.workflow("A", 3, edges=[])
        self.hold("A0", "A1", "A2")
        loader = self.program()
        loader.ask("load", path)
        helpers = [self.start("--resume", "--iterations", 1, "--lease-ms", 1500) for _ in range(2)]
        self.wait_for(lambda: len(self.started()) == 2, "the helpers did not start")
        loader.ask("close")
        self.assertEqual(len(self.workers()), 2)
        second = self.workflow("B", 1, services=False)
        self.assert_refused(self.run_main(second), "A", ", ")
        ended = self.started()[0]
        self.release(ended)
        self.wait_for(lambda: len(self.workers()) == 1, "the first helper did not sign off")
        self.assert_refused(self.run_main(second), "A")
        self.assert_succeeded(self.run_main(second, "--replace"), 1)
        codes = sorted(helper.end()[0] for helper in helpers)
        self.assertEqual(codes, [0, 1])
        replaced = next(helper for helper in helpers if helper.process.returncode)
        self.assert_replaced(replaced.end(), "A", "B")

    def test_a_program_that_loaded_nothing_serves_every_workflow(self):
        """A daemon works on whatever is loaded, as before. It counts while it works, not while it waits."""
        daemon = self.program()
        self.assertEqual(daemon.ask("pass", "daemon"), "OK False")
        for name in ("A", "B"):
            loader = self.program()
            self.assertEqual(loader.ask("load", self.workflow(name, 2, services=False)), "OK done")
            loader.ask("close")
            self.assertEqual(daemon.ask("pass", "daemon"), "OK True")
            self.assert_refused(self.run_main(self.workflow("C", 1)), name, "daemon (")
            self.assertEqual([daemon.ask("pass", "daemon") for _ in range(2)], ["OK True", "OK False"])
            self.assertEqual(self.workers(), [])
        self.assertEqual(self.records(), ["B0", "B1"])

    def test_the_workflow_of_an_older_version(self):
        """It has no run. A live claim still protects it, and --resume continues it with its records."""
        self.query(
            "CREATE (a:ServiceNode {id: 0, name: 'Old0', status: 'RUNNING', platform: '', image: '', claimed_by: 'old-worker', "
            "claim_token: 'old', claim_expires_ms: datetime.realtime().epochMillis + 60000}) "
            "CREATE (b:ServiceNode {id: 1, name: 'Old1', status: 'PENDING', platform: '', image: ''}) "
            "CREATE (:ServiceNode {id: 2, name: 'Old2', status: 'COMPLETED', platform: '', image: ''})"
            "-[:EXECUTED]->(:ExecutionRecord {node_name: 'Old2', status: 'COMPLETED', timestamp_utc: '2026'}) "
            "CREATE (a)-[:OUTFLOW]->(:Hyperedge {id: 1, label: 'OLD', status: 'IDLE', is_blocking: true})-[:INFLOW]->(b)")
        second = self.workflow("B", 1, services=False)
        code, output = self.run_main(second)
        self.assertNotEqual(code, 0)
        self.assertIn(f"{REFUSED} the workflow in this database is still running: Node 0 (Old0) is claimed by old-worker", output)
        self.query("MATCH (n:ServiceNode {id: 0}) SET n.status = 'PENDING' REMOVE n.claim_token, n.claim_expires_ms")
        code, output = self.run_main("--resume")
        self.assert_succeeded((code, output), 3)
        self.assertEqual(self.records(), ["Old0", "Old1", "Old2"])
        self.assertEqual(self.query("MATCH (r:WorkflowRun) MATCH (n:ServiceNode {run_id: r.run_id}) RETURN count(n) AS n"), [{"n": 3}])
        self.assert_succeeded(self.run_main(second), 1)

    def test_an_older_version_that_replaces_a_run_is_noticed(self):
        """It does not know the :WorkflowRun, so that stays. The nodes say that they are not from this run."""
        self.hold("A0")
        first = self.start(self.workflow("A", 1), "--lease-ms", 1500)
        self.wait_until_started("A0", first)
        self.query("MATCH (n:ServiceNode) DETACH DELETE n")
        self.query("CREATE (:ServiceNode {id: 0, name: 'Old0', status: 'PENDING', platform: '', image: ''})")
        code, output = first.end()
        self.assertNotEqual(code, 0, output)
        self.assertIn(f"{LOST}, 'Study A', is no longer in the database.", output)
        self.assertEqual(self.nodes(), {"Old0": "PENDING"})
        # Resuming does not mistake it for the run whose vertex is still there.
        self.assert_succeeded(self.run_main("--resume"), 1)
        self.assertEqual(self.query("MATCH (r:WorkflowRun) RETURN r.workflow_name AS name"), [{"name": ""}])


class TestRaces(ActiveRunTest):
    def test_one_of_several_starts_wins(self):
        programs = [self.program() for _ in range(5)]
        paths = [self.workflow(name, 3, services=False) for name in "ABCDE"]
        for round_number in range(10):
            if round_number % 2 == 0:  # The first starts ever: not even the constraints are there.
                self.query("MATCH (n) DETACH DELETE n")
                for constraint in self.query("SHOW CONSTRAINTS YIELD name WHERE name STARTS WITH 'run_' RETURN name"):
                    self.query(f"DROP CONSTRAINT {constraint['name']}")
            for program, path in zip(programs, paths):
                program.send("load", path)
            answers = [program.answer() for program in programs]
            winners = [i for i, answer in enumerate(answers) if answer == "OK done"]
            self.assertEqual(len(winners), 1, answers)
            name = "ABCDE"[winners[0]]
            for i, answer in enumerate(answers):
                if i != winners[0]:
                    self.assertIn(f"{REFUSED} 'Study {name}' is still running", answer)
            self.assertEqual(self.nodes(), {f"{name}{i}": "PENDING" for i in range(3)})
            self.assertEqual(self.query("MATCH (e:Hyperedge) RETURN count(e) AS n"), [{"n": 2}])
            self.assertEqual(self.query("MATCH (r:WorkflowRun) RETURN r.workflow_name AS name"), [{"name": f"Study {name}"}])
            self.query("MATCH (w:RunWorker) DELETE w")  # As if it had signed off.

    def test_starts_that_replace_each_other(self):
        programs = [self.program() for _ in range(4)]
        paths = [self.workflow(name, 3, services=False) for name in "ABCD"]
        for _ in range(4):
            for program, path in zip(programs, paths):
                program.send("replace", path)
            answers = [program.answer() for program in programs]
            # A later one can already be there when an earlier one sets its policy, which then stops with an error.
            self.assertTrue(all(a == "OK done" or a.startswith(f"ERROR {LOST}") for a in answers), answers)
            [run] = self.query("MATCH (r:WorkflowRun) RETURN r.workflow_name AS name, r.run_id AS id")
            name = run["name"][-1]
            self.assertEqual(self.nodes(), {f"{name}{i}": "PENDING" for i in range(3)})
            self.assertEqual([worker["run_id"] for worker in self.workers()], [run["id"]])
            for other, program in zip("ABCD", programs):
                answer = program.ask("pass", other)
                if other == name:
                    self.assertEqual(answer, "OK True")
                else:
                    self.assertIn(f"ERROR {LOST}, 'Study {other}'", answer)
            self.assertEqual(self.records(), [f"{name}0"])

    def test_replacing_a_loop_that_workers_are_busy_with(self):
        """Completing a loop needs the locks of other nodes, which the load takes in another order."""
        ring = [{"id": i, "label": f"R{i}", "source": i, "destinations": [(i + 1) % 12]} for i in range(12)]
        ring += [{"id": 20 + i, "label": f"S{i}", "source": i, "destinations": [i]} for i in range(12)]
        path = self.workflow("A", 12, services=False, edges=ring)
        for _ in range(4):
            loader = self.program()
            self.assertEqual(loader.ask("load", path), "OK done")
            workers = [self.start("--resume", "--iterations", 100000) for _ in range(3)]
            self.wait_for(lambda: len(self.records()) > 15, "the workers did not start")
            for name in "BC":
                self.assertEqual(loader.ask("replace", self.workflow(name, 2, services=False)), "OK done")
            for worker in workers:
                self.assert_replaced(worker.end(), "A", "[BC]")  # Either can be there when it looks.
            self.assertEqual(self.nodes(), {"C0": "PENDING", "C1": "PENDING"})
            self.assertEqual(self.records(), [])
            loader.ask("close")

    def test_joining_while_another_workflow_is_loaded(self):
        loader, helper = self.program(), self.program()
        paths = [self.workflow(name, 2, services=False) for name in "AB"]
        loader.ask("load", paths[0])
        for i in range(1, 9):
            loader.send("load", paths[i % 2])
            helper.send("join")
            # The helper's own presence can be why the load is refused, but then it is in the workflow that stayed.
            loaded, joined = loader.answer(), helper.answer()
            self.assertEqual(joined, "OK True")
            self.assertTrue(loaded == "OK done" or REFUSED in loaded, loaded)
            answer = helper.ask("pass", "helper")
            [run] = self.query("MATCH (r:WorkflowRun) RETURN r.workflow_name AS name")
            if loaded == "OK done" and LOST in answer:
                self.assertIn(run["name"], answer)
            else:
                self.assertEqual(answer, "OK True")
                self.assertEqual(self.records(), [run["name"][-1] + "0"])
            helper.ask("close")
            helper = self.program()
            self.assertEqual(loader.ask("load", paths[i % 2]), "OK done")


class TestSeveralWorkers(ActiveRunTest):
    """A run with --workers: its main process is present for all of them."""

    def test_the_run_is_protected_as_one(self):
        self.hold("A0", "A1")
        first = self.start(self.workflow("A", 3, edges=[
            {"id": 0, "label": "join", "sources": [0, 1], "destinations": [2]}]), "--workers", 3)
        self.wait_until_started("A0", first)
        self.wait_until_started("A1", first)
        worker, = self.workers()
        self.assertRegex(worker["id"], r"^cli-worker-[0-9a-f]{8}$")
        run = self.query("MATCH (n:ServiceNode) RETURN DISTINCT n.run_id AS id")
        self.assertEqual(run, [{"id": worker["run_id"]}])
        second = self.workflow("B", 2)
        for workers in (1, 2):
            self.assert_refused(
                self.run_main(second, "--workers", workers), "A", "Node 0 (A0) is claimed by cli-worker-",
                "Node 1 (A1) is claimed by cli-worker-", f"process {first.process.pid}) is working on it")
        self.release("A0")
        self.release("A1")
        self.assert_succeeded(first.end(), 3)
        self.assertEqual(self.workers(), [])
        self.assert_succeeded(self.run_main(second, "--workers", 2), 2)

    def test_it_is_active_while_no_worker_has_a_claim(self):
        other = self.program(1500)
        other.ask("load", self.workflow("A", 2))
        self.assertEqual(other.ask("claim", "helper"), "OK A0")
        first = self.start("--resume", "--workers", 2)
        self.wait_for(lambda: any(row["id"].startswith("cli-worker-") for row in self.workers()), "the run did not join")
        other.kill()
        # Nobody renews the claim of the helper, and the run goes on once that has expired.
        self.query("MATCH (n:ServiceNode {id: 0}) SET n.claim_expires_ms = datetime.realtime().epochMillis + 2500")
        self.query("MATCH (w:RunWorker {worker_id: 'helper'}) DELETE w")
        self.assert_refused(self.run_main(self.workflow("B", 1)), "A", "is working on it")
        code, output = first.end()
        self.assertNotEqual(code, 0)
        self.assertIn("Node 0 (A0) failed after losing its worker", output)

    def test_it_ends_once_if_it_is_replaced(self):
        self.hold(*(f"A{i}" for i in range(6)))
        first = self.start(self.workflow("A", 6, edges=[]), "--workers", 2, "--lease-ms", 1500)
        self.wait_for(lambda: len(self.started()) == 2, "the services did not start")
        started = self.started()
        other = self.program()
        self.assertEqual(other.ask("replace", self.workflow("B", 3, edges=[])), "OK done")
        result = first.end()
        self.assert_replaced(result, "A", "B")
        self.assertEqual(result[1].count(LOST), 1, result[1])
        self.assertNotIn("ended early", result[1])
        self.assertEqual(self.nodes(), {"B0": "PENDING", "B1": "PENDING", "B2": "PENDING"})
        self.assertEqual(self.records(), [])
        self.assertEqual(self.started(), started)

    def test_it_can_replace_a_run(self):
        self.hold("A0")
        first = self.start(self.workflow("A", 1), "--lease-ms", 1500)
        self.wait_until_started("A0", first)
        result = self.run_main(self.workflow("B", 4, edges=[]), "--workers", 2, "--replace")
        self.assert_succeeded(result, 4)
        self.assertIn("Replacing 'Study A'", result[1])
        self.assert_replaced(first.end(), "A", "B")


class TestAfterReplacement(ActiveRunTest):
    def test_a_program_cannot_change_the_workflow_that_replaced_its_own(self):
        first, second = self.program(), self.program()
        edges = self.workflow("A", 2, services=False)
        self.assertEqual(first.ask("load", edges), "OK done")
        self.assertEqual(second.ask("replace", self.workflow("B", 2, services=False, placement_policy="COST_AWARE")), "OK done")
        for command in (("swap", edges), ("policy", "CARBON_AWARE"), ("place", edges), ("pass", "first"), ("report",)):
            with self.subTest(command=command[0]):
                self.assertIn(f"ERROR {LOST}, 'Study A', is no longer in the database: 'Study B'", first.ask(*command))
        self.assertEqual(first.ask("claim", "first"), "OK none")
        self.assertEqual(first.ask("prune", 0), "OK done")
        self.assertEqual(self.nodes(), {"B0": "PENDING", "B1": "PENDING"})
        self.assertEqual(self.query("MATCH (e:Hyperedge) RETURN e.label AS label"), [{"label": "B-0"}])
        self.assertEqual(self.query("MATCH (p:ControlPolicy) RETURN p.policy AS policy"), [{"policy": "COST_AWARE"}])
        self.assertEqual(self.query("MATCH (n:NetworkNode) RETURN n"), [])
        # It can load a workflow again, or join the new one.
        self.assertIn(REFUSED, first.ask("load", edges))
        self.assertEqual(first.ask("join"), "OK True")
        self.assertEqual(first.ask("pass", "first"), "OK True")

    def test_a_program_that_was_told_so_blocks_nobody(self):
        """An older version leaves the :WorkflowRun, which a change of the policy locks before it looks at the nodes."""
        first, second = self.program(1000), self.program()
        path = self.workflow("A", 1, services=False)
        self.assertEqual(first.ask("load", path), "OK done")
        self.query("MATCH (n:ServiceNode) SET n.run_id = null")
        for command in (("policy", "COST_AWARE"), ("place", path)):
            self.assertIn(f"ERROR {LOST}, 'Study A', is no longer in the database.", first.ask(*command))
        self.wait_for(lambda: not self.workers()[0]["live"], "the presence did not expire")
        self.assertEqual(second.ask("load", self.workflow("B", 1, services=False)), "OK done")

    def test_a_refused_program_keeps_its_own_run(self):
        first, helper = self.program(), self.program()
        first.ask("load", self.workflow("A", 2, services=False))
        self.assertEqual(helper.ask("join"), "OK True")
        self.assertIn(REFUSED, first.ask("load", self.workflow("B", 1, services=False)))
        self.assertEqual(first.ask("pass", "first"), "OK True")
        self.assertEqual(self.records(), ["A0"])
        helper.ask("close")
        self.assertEqual(first.ask("load", self.workflow("B", 1, services=False)), "OK done")

    def test_the_api_follows_the_loaded_workflow(self):
        self.hold("A0")
        first = self.start(self.workflow("A", 3))
        self.wait_until_started("A0", first)
        topology = get_topology_neo4j(self.driver)
        self.assertEqual([node["name"] for node in topology["nodes"]], ["A0", "A1", "A2"])
        # A hot-swap changes the hyperedges of the run, and not which run it is.
        apply_hotswap_neo4j(self.driver, [{"id": 9, "label": "DIRECT", "source": 0, "destinations": [1, 2]}])
        self.assert_refused(self.run_main(self.workflow("B", 1, services=False)), "A")
        self.release("A0")
        self.assert_succeeded(first.end(), 3)
        actions = [e for e in get_provenance_neo4j(self.driver)["@graph"] if e["@type"] == "ControlAction"]
        self.assertEqual(len(actions), 3)
        self.assertNotIn("RunWorker", json.dumps(topology) + json.dumps(actions))


class TestInterruptions(ActiveRunTest):
    def test_another_workflow_was_started_while_the_database_was_away(self):
        proxy = DatabaseProxy(URI)
        self.addCleanup(proxy.cut)
        self.hold("A0")
        first = self.start(self.workflow("A", 2), "--lease-ms", 1500, uri=proxy.uri)
        self.wait_until_started("A0", first)
        proxy.cut()
        second = self.workflow("B", 1, services=False)
        self.wait_for(lambda: not self.query(
            "MATCH (n) WHERE n.claim_expires_ms > datetime.realtime().epochMillis "
            "OR n.expires_ms > datetime.realtime().epochMillis RETURN n"), "the lease did not end")
        self.assert_succeeded(self.run_main(second), 1)
        proxy.restore()
        self.assert_replaced(first.end(), "A", "B")
        self.assertEqual(self.records(), ["B0"])

    def test_a_run_goes_on_after_its_presence_expired(self):
        proxy = DatabaseProxy(URI)
        self.addCleanup(proxy.cut)
        env, self.env = self.env, dict(self.env, NEO4J_URI=proxy.uri)
        program = self.program(1000)
        self.env = env
        program.ask("load", self.workflow("A", 2, services=False))
        proxy.cut()
        self.wait_for(lambda: not self.workers()[0]["live"], "the presence did not expire")
        proxy.restore()
        self.assertEqual([program.ask("pass", "embedded") for _ in range(3)].count("OK True"), 2, program.output)
        self.assertIn("OK True", program.ask("report"))


class TestSweeps(ActiveRunTest):
    def sweep(self, *arguments):
        path = self.scratch / "S.yaml"
        path.write_text(json.dumps({
            "workflow_name": "Study S", "parameters": {"x": 0}, "edges": [],
            "nodes": [{"id": i, "name": f"S{i}", "platform": "local", "image": str(self.service),
                       "arguments": ["S${x}" + "-helper" * i]} for i in range(2)],
        }))
        return self.start(path, "--sweep", "x=1,2,3", *arguments)

    def test_nothing_gets_between_the_runs_of_a_sweep(self):
        self.hold("S1", "S2", "S3")
        sweep = self.sweep()
        other, second = self.program(), self.workflow("B", 1, services=False)

        def refuse():
            self.assertIn(f"{REFUSED} 'Study S' is still running", other.ask("load", second))

        self.wait_until_started("S1", sweep)
        for name, following in (("S1", "S2"), ("S2", "S3")):
            refuse()  # During a run,
            self.release(name)
            while following not in self.started() and sweep.process.poll() is None:  # and until the next one has started.
                refuse()
        refuse()
        self.release("S3")
        code, output = sweep.end()
        self.assertEqual(code, 0, output)
        self.assertIn("3 runs of", output)
        self.assertEqual(self.workers(), [])
        self.assertEqual(other.ask("load", second), "OK done")

    def test_a_sweep_waits_for_the_workers_that_help_it(self):
        self.hold("S1", "S1-helper")
        sweep = self.sweep("--iterations", 1)
        self.wait_for(self.started, "the sweep did not start")
        helper = self.start("--resume", "--iterations", 1)
        self.wait_for(lambda: len(self.started()) == 2, "the helper did not start")
        self.release(self.started()[0])
        self.wait_for(lambda: "Waiting for the other workers of the last run: " in sweep.output or sweep.process.poll() is not None,
                      "the sweep did not wait")
        self.assertEqual(len(self.started()), 2, sweep.output)
        self.release(self.started()[1])
        self.assertEqual(helper.end()[0], 0, helper.output)
        code, output = sweep.end()
        self.assertEqual(code, 0, output)
        self.assertEqual(len(self.started()), 4)

    def test_a_sweep_that_is_replaced_ends(self):
        self.hold("S1", "S1-helper")
        sweep = self.sweep("--lease-ms", 1500)
        self.wait_for(self.started, "the sweep did not start")
        self.assert_succeeded(self.run_main(self.workflow("B", 1, services=False), "--replace"), 1)
        code, output = sweep.end()
        self.assert_replaced((code, output), "S", "B")
        self.assertEqual(self.records(), ["B0"])

    def test_a_sweep_can_replace_a_run_once(self):
        self.hold("A0")
        first = self.start(self.workflow("A", 1), "--lease-ms", 1500)
        self.wait_until_started("A0", first)
        code, output = self.sweep("--replace").end()
        self.assertEqual(code, 0, output)
        self.assertEqual(output.count("Replacing "), 1)
        self.assert_replaced(first.end(), "A", "S")


if __name__ == "__main__":
    unittest.main()
