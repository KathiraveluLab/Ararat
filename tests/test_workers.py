"""
Runs with --workers. The live tests need an empty, disposable Neo4j in ARARAT_RECOVERY_TEST_URI, like
those in test_neo4j_worker_recovery.py.
"""

from collections import Counter
import json
import os
from pathlib import Path
import random
import re
import signal
import subprocess
import time
import unittest

from database_proxy import DatabaseProxy
from test_json_data import MOJO, ROOT, URI
from test_reuse import CompiledTest

COMMIT = b"\x00\x02\xb0\x12\x00\x00"  # The COMMIT message of the Bolt protocol, with its chunk framing.
# Notes when it starts and ends. {body} can use here, name, note and wait_for.
SERVICE = """\
import json, os, subprocess, sys, time
from pathlib import Path
here, name = Path({here!r}), {name!r}
def note(what):
    with open(here / "log", "a") as f:
        f.write(json.dumps([time.monotonic(), name, what, os.getpid()]) + "\\n")
def wait_for(done, what):
    until = time.monotonic() + 40
    while not done():
        if time.monotonic() > until:
            sys.exit("gave up waiting for " + what)
        time.sleep(0.01)
note("start")
{body}
note("end")
"""
RELEASED = "wait_for((here / 'release').exists, 'the release')"


def alive(pid):
    try:
        return Path(f"/proc/{pid}/stat").read_text().rpartition(")")[2].split()[0] != "Z"
    except OSError:
        return False


def processes_with(marker):
    """The processes that inherited an environment variable with this text."""
    found = []
    for entry in Path("/proc").glob("[0-9]*"):
        try:
            if marker.encode() in (entry / "environ").read_bytes() and alive(entry.name):
                found.append(int(entry.name))
        except OSError:
            pass
    return found


class ProgramTest(CompiledTest):
    def run_program(self, *arguments):
        process = subprocess.run(
            [self.program, *map(str, arguments)], cwd=ROOT, env=self.env, capture_output=True, text=True, timeout=90,
        )
        return process.returncode, process.stdout + process.stderr


class TestWorkerOptions(ProgramTest):
    def test_settings_that_cannot_work_are_rejected(self):
        workflow = self.scratch / "workflow.yaml"
        workflow.write_text("nodes: [{id: 0, name: Only}]\nedges: []\n", encoding="utf-8")
        neo4j = ("--backend", "neo4j")
        for arguments, message in (
            ((workflow, *neo4j, "--workers"), "--workers requires a number of workers"),
            ((workflow, *neo4j, "--workers", "many"), "--workers requires a number of workers"),
            ((workflow, *neo4j, "--workers", "2.5"), "--workers requires a number of workers"),
            ((workflow, *neo4j, "--workers", "0"), "--workers must be between 1 and 256"),
            ((workflow, *neo4j, "--workers", "-3"), "--workers must be between 1 and 256"),
            ((workflow, *neo4j, "--workers", "257"), "--workers must be between 1 and 256"),
            (("--resume", "--workers", "0"), "--workers must be between 1 and 256"),
            ((workflow, "--workers", "2"), "--workers needs --backend neo4j"),
            ((workflow, *neo4j, "--workers", "2", "--sweep", "a=1,2"), "--workers cannot be combined with --sweep"),
        ):
            with self.subTest(arguments=arguments[1:]):
                code, output = self.run_program(*arguments)
                self.assertNotEqual(code, 0)
                self.assertIn(message, output)
                self.assertNotIn("Started", output)

    def test_one_worker_is_what_every_backend_has(self):
        workflow = self.scratch / "workflow.yaml"
        workflow.write_text("nodes: [{id: 0, name: Only}]\nedges: []\n", encoding="utf-8")
        code, output = self.run_program(workflow, "--workers", 1, "--iterations", 1)
        self.assertEqual(code, 0, output)


@unittest.skipUnless(URI, "requires an empty, disposable Neo4j")
class TestWorkers(ProgramTest):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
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

    def service(self, node_id, body="", **fields):
        name = fields.pop("name", f"n{node_id}")
        script = self.scratch / f"{name}.py"
        script.write_text(SERVICE.format(here=str(self.scratch), name=name, body=body), encoding="utf-8")
        return {"id": node_id, "name": name, "platform": "local", "image": str(script), **fields}

    def saved(self, nodes, edges=()):
        self.write(nodes, edges)
        return self.workflow

    def run_workers(self, nodes, edges=(), workers=4, iterations=100, *more):
        return self.run_program(
            self.saved(nodes, edges), "--backend", "neo4j", "--workers", workers, "--iterations", iterations, *more,
        )

    def start(self, *arguments, program=None):
        """The program in a process group of its own, as a shell starts it."""
        output = self.scratch / "output"
        with output.open("w", encoding="utf-8") as file:
            process = subprocess.Popen(
                [*(program or (self.program,)), *map(str, arguments)], cwd=ROOT, env=self.env, stdout=file,
                stderr=subprocess.STDOUT,
                start_new_session=True,
            )

        def stop():
            if process.poll() is None:
                workers = self.worker_pids(process)
                process.kill()
                process.wait()
                for pid in workers:  # Each has its own process group.
                    if alive(pid):
                        os.killpg(pid, signal.SIGKILL)
        self.addCleanup(stop)
        return process, output

    def start_workers(self, nodes, edges=(), workers=4, iterations=100, *more):
        return self.start(
            self.saved(nodes, edges), "--backend", "neo4j", "--workers", workers, "--iterations", iterations, *more,
        )

    def notes(self, what=None):
        """[time, name, what, pid] of all services, or only the names for one kind of note."""
        text = self.log.read_text(encoding="utf-8") if self.log.exists() else ""
        rows = [json.loads(line) for line in text.splitlines()]
        return rows if what is None else [row[1] for row in rows if row[2] == what]

    def wait_for(self, done, what, timeout=40):
        until = time.monotonic() + timeout
        while not done():
            if time.monotonic() > until:
                output = self.scratch / "output"
                self.fail(f"{what}:\n{output.read_text() if output.exists() else ''}")
            time.sleep(0.02)

    def worker_pids(self, process):
        children = Path(f"/proc/{process.pid}/task/{process.pid}/children").read_text().split()
        return [int(pid) for pid in children]

    def statuses(self):
        return {row["id"]: row["status"] for row in self.query("MATCH (n:ServiceNode) RETURN n.id AS id, n.status AS status")}

    def executions(self, status="COMPLETED"):
        return self.query(
            "MATCH (r:ExecutionRecord {status: $status}) RETURN r.node_id AS id, r.worker_id AS worker, "
            "r.failure_reason AS reason", status=status,
        )

    def run_id(self, output):
        return re.search(r"cli-worker-([0-9a-f]{8})-1 to", output)[1]

    def assert_nothing_left(self, output):
        self.assertEqual(processes_with("ARARAT_WORKER_" + self.run_id(output)), [])

    def test_independent_services_run_at_the_same_time(self):
        # Each service waits until all four have started, so one after the other could never work.
        together = "wait_for(lambda: open(here / 'log').read().count('start') >= 4, 'the other services')"
        nodes = [self.service(k, together) for k in range(4)]
        arguments = (self.saved(nodes), "--backend", "neo4j", "--workers", 4, "--iterations", 4)
        for how, run in (
            ("mojo build", lambda: self.run_program(*arguments)),
            ("mojo run", lambda: self.run_mojo("main.mojo", *arguments)),
        ):
            with self.subTest(how):
                self.log.unlink(missing_ok=True)
                code, output = run()
                self.assertEqual(code, 0, output)
                self.assertEqual(output.count("WORKFLOW COMPLETED SUCCESSFULLY"), 1)
                self.assertIn("4 of 4 nodes completed at least once", output)
                # Provenance tells the workers apart.
                self.assertEqual(
                    {row["worker"] for row in self.executions()},
                    {f"cli-worker-{self.run_id(output)}-{k}" for k in (1, 2, 3, 4)},
                )
                self.assert_nothing_left(output)

    def test_workers_share_one_limit(self):
        nodes = [self.service(k, "time.sleep(0.05)") for k in range(12)]
        for workers in (2, 4, 9):
            with self.subTest(workers=workers):
                self.log.unlink(missing_ok=True)
                code, output = self.run_workers(nodes, workers=workers, iterations=5)
                self.assertEqual(code, 0, output)
                self.assertEqual(len(self.notes("start")), 5, output)
                self.assertEqual(Counter(self.statuses().values()), {"COMPLETED": 5, "PENDING": 7})
                self.assertIn("did not run: --iterations 5 was reached", output)
                self.assertIn("WORKFLOW NOT FINISHED", output)

        code, output = self.run_program("--resume", "--workers", 3, "--iterations", 6)
        self.assertEqual(code, 0, output)
        self.assertEqual(len(self.notes("start")), 11)
        code, output = self.run_program("--resume", "--workers", 3)
        self.assertEqual(code, 0, output)
        self.assertEqual(Counter(self.notes("start")), {f"n{k}": 1 for k in range(12)})
        self.assertIn("WORKFLOW COMPLETED SUCCESSFULLY", output)

    def test_a_failed_node_does_not_use_up_the_limit(self):
        failures = "wait_for(lambda: len(set(__import__('re').findall('n[0-3]', open(here / 'log').read()))) == 4, 'the failures')"
        nodes = [self.service(k, "sys.exit('broken')", max_attempts=1) for k in range(4)]
        nodes += [self.service(k, failures) for k in range(4, 9)] + [self.service(9), self.service(10)]
        edges = [{"id": 1, "label": "NEXT", "source": 4, "destinations": [9, 10]}]
        code, output = self.run_workers(nodes, edges, workers=6, iterations=6)
        self.assertNotEqual(code, 0)
        self.assertEqual(Counter(self.statuses().values()), {"COMPLETED": 6, "FAILED": 4, "PENDING": 1}, output)
        self.assertEqual(output.count("WORKFLOW COMPLETED WITH FAILURES"), 1)
        for k in range(4):
            self.assertIn(f"Node {k} (n{k}) failed: exit code 1: broken", output)
        self.assertIn("one or more nodes did not complete", output)

    def test_random_workflows_keep_their_order(self):
        """JSON data, retries and loops in graphs of several shapes. Each run would show a race in another way."""
        add = (
            "args = sys.argv\n"
            "data = json.load(open(args[args.index('--json-in') + 1])) if '--json-in' in args else None\n"
            "note(json.dumps(data))\n"
            "tries = here / (name + '.tries')\n"
            "if {flaky} and not tries.exists():\n"
            "    tries.touch()\n"
            "    sys.exit('try again')\n"
            "time.sleep({seconds})\n"
            "json.dump({{'from': {id}}}, open(args[args.index('--json-out') + 1], 'w'))"
        )
        for seed in range(6):
            with self.subTest(seed=seed):
                rng = random.Random(seed)
                self.log.unlink(missing_ok=True)
                for tries in self.scratch.glob("*.tries"):
                    tries.unlink()
                count = rng.randint(8, 16)
                nodes, edges, producers = [], [], {}
                for k in range(count):
                    producers[k] = rng.sample(range(k), min(k, rng.choice((0, 1, 1, 2, 3))))
                    if producers[k]:
                        edges.append({"id": k, "label": f"E{k}", "sources": producers[k], "destinations": [k]})
                    body = add.format(flaky=rng.random() < 0.25, seconds=rng.choice((0, 0, 0.05, 0.2)), id=k)
                    nodes.append(self.service(k, body, json_io=True, max_attempts=2))
                code, output = self.run_workers(nodes, edges, workers=rng.randint(2, 8))
                self.assertEqual(code, 0, output)
                self.assertEqual(Counter(self.notes("end")), {f"n{k}": 1 for k in range(count)}, output)
                ended = {name: at for at, name, what, _ in self.notes() if what == "end"}
                for at, name, what, _ in self.notes():
                    wanted = producers[int(name[1:])]
                    if what == "start":
                        for source in wanted:
                            self.assertLess(ended[f"n{source}"], at, f"{name} started before its input was there")
                    elif what != "end":
                        read = json.loads(what)
                        expected = {str(s): {"from": s} for s in wanted} if len(wanted) > 1 else (
                            {"from": wanted[0]} if wanted else None)
                        self.assertEqual(read, expected)

    def test_loops_run_as_often_as_with_one_worker(self):
        count = "json.dump({'n': 1}, open(sys.argv[sys.argv.index('--json-out') + 1], 'w'))"
        nodes = [self.service(k, count, json_io=True) for k in range(6)]
        edges = []
        for loop in range(3):  # Three independent loops of two nodes, with 2, 3 and 4 rounds.
            first, second = 2 * loop, 2 * loop + 1
            edges.append({"id": 10 + loop, "label": f"DO{loop}", "source": first, "destinations": [second]})
            edges.append({"id": 20 + loop, "label": f"BACK{loop}", "source": second, "destinations": [first],
                          "max_rounds": loop + 2})
        after = self.service(9, "")
        edges.append({"id": 30, "label": "AFTER", "sources": [1, 3, 5], "destinations": [9]})
        ran = {}
        for workers in (1, 3):
            self.log.unlink(missing_ok=True)
            code, output = self.run_workers(nodes + [after], edges, workers=workers)
            self.assertEqual(code, 0, output)
            ran[workers] = Counter(self.notes("start"))
        self.assertEqual(ran[3], ran[1])
        self.assertEqual(ran[3]["n9"], 1)

    def test_stop_on_failure_lets_running_services_finish(self):
        nodes = [
            self.service(0, "wait_for(lambda: '\"n1\", \"start\"' in open(here / 'log').read(), 'n1')\nsys.exit('broken')",
                         max_attempts=1),
            self.service(1, "wait_for((here / 'failed').exists, 'the failure')"),
            *(self.service(k) for k in range(2, 6)),
        ]
        edges = [{"id": 1, "label": "NEXT", "source": 1, "destinations": [2, 3, 4, 5]}]
        process, output = self.start_workers(nodes, edges, 2, 100, "--stop-on-failure")
        self.wait_for(lambda: self.statuses().get(0) == "FAILED", "the failure was not saved")
        time.sleep(0.3)
        (self.scratch / "failed").touch()
        self.assertNotEqual(process.wait(timeout=30), 0)
        text = output.read_text()
        self.assertEqual(self.statuses(), {0: "FAILED", 1: "COMPLETED", 2: "PENDING", 3: "PENDING", 4: "PENDING", 5: "PENDING"})
        self.assertIn("Node 2 (n2) did not run: stopped at the first failure (--stop-on-failure)", text)
        self.assertEqual(sorted(self.notes("start")), ["n0", "n1"])

        # The failure of the earlier run does not stop the next one.
        code, text = self.run_program("--resume", "--workers", 2, "--stop-on-failure")
        self.assertNotEqual(code, 0)
        self.assertEqual(Counter(self.statuses().values()), {"FAILED": 1, "COMPLETED": 5}, text)

    def test_time_limits_and_saved_results(self):
        slow = self.service(0, "time.sleep(60)", timeout_seconds=0.5, max_attempts=2)
        write = "json.dump({'id': name}, open(sys.argv[sys.argv.index('--json-out') + 1], 'w'))"
        nodes = [slow] + [self.service(k, write, json_io=True, reuse=True) for k in range(1, 6)]
        code, output = self.run_workers(nodes)
        self.assertNotEqual(code, 0)
        self.assertEqual([(row["id"], row["reason"]) for row in self.executions("FAILED")], [(0, "timed_out")])
        self.assertEqual(self.notes("start").count("n0"), 2)
        self.log.unlink()
        code, output = self.run_workers(nodes[1:])
        self.assertEqual(code, 0, output)
        self.assertEqual(self.notes(), [])
        self.assertIn("5 of 5 results were reused", output)

    def test_output_of_each_worker_stays_readable(self):
        # Long output must neither block a worker nor mix with the lines of another one.
        nodes = [self.service(k, f"print(('{k}' * 99 + chr(10)) * 5000 + 'caf\u00e9 {k}')") for k in range(3)]
        code, output = self.run_workers(nodes, workers=3)
        self.assertEqual(code, 0)
        for k in range(3):
            lines = [line for line in output.splitlines() if str(k) * 99 in line]
            self.assertEqual(len(lines), 5000)
            self.assertEqual(len(set(lines)), 1)
            self.assertRegex(lines[0], rf"^\[worker [123]\] {k}{{99}}$")
            self.assertRegex(output, rf"(?m)^\[worker [123]\] caf\u00e9 {k}$")

    def test_a_killed_worker_loses_only_its_own_node(self):
        child = (
            "note(subprocess.Popen(['sleep', '60'], start_new_session=True).pid)\n"
            "note(subprocess.Popen(['/bin/sleep', '60'], env={}).pid)\n"
        )
        nodes = [self.service(0, child + RELEASED, retry_on_worker_loss=True), *(self.service(k) for k in range(1, 6))]
        edges = [{"id": k, "label": f"E{k}", "source": k - 1, "destinations": [k]} for k in range(2, 6)]
        process, output = self.start_workers(nodes, edges, 2, 6, "--lease-ms", 2000)
        self.wait_for(lambda: self.notes("start").count("n0") == 1, "the service did not start")
        owner = self.query("MATCH (n:ServiceNode {id: 0}) RETURN n.claimed_by AS id")[0]["id"]
        def children():
            return [what for _, _, what, _ in self.notes() if type(what) is int]
        self.wait_for(lambda: len(children()) == 2, "the service has no children")
        service = next(pid for _, name, _, pid in self.notes() if name == "n0")
        os.kill(self.worker_pids(process)[int(owner.rpartition("-")[2]) - 1], signal.SIGKILL)
        self.wait_for(lambda: "ended early" in output.read_text(), "the end of the worker was not noticed")
        left = [pid for pid in (service, *children()) if alive(pid)]
        self.assertEqual(left, [], "the killed worker's service is still running")
        (self.scratch / "release").touch()
        self.assertEqual(process.wait(timeout=30), 0, output.read_text())
        text = output.read_text()
        self.assertIn("ended early (killed by signal 9 (SIGKILL))", text)
        self.assertIn("Workers left: 1", text)
        self.assertEqual([row["reason"] for row in self.executions("FAILED")], ["worker_lost"])
        self.assertEqual(Counter(row["id"] for row in self.executions()), {k: 1 for k in range(6)})
        self.assertIn("6 of 6 nodes completed at least once", text)

    def test_a_result_saved_just_before_a_crash_counts(self):
        # The worker saves its result, but ends before it can say so. A second one must not run in its place.
        proxy = DatabaseProxy(URI)
        self.addCleanup(proxy.cut)
        self.env["NEO4J_URI"] = proxy.uri
        nodes = [self.service(k, RELEASED) for k in range(2)] + [self.service(k) for k in range(2, 6)]
        edges = [{"id": 1, "label": "NEXT", "source": 0, "destinations": [2, 3]},
                 {"id": 2, "label": "NEXT", "source": 1, "destinations": [4, 5]}]
        process, output = self.start_workers(nodes, edges, 2, 3, "--lease-ms", 20_000)
        self.wait_for(lambda: len(self.notes("start")) == 2, "the services did not start")
        os.kill(self.worker_pids(process)[1], signal.SIGSTOP)
        proxy.lose_reply_to = COMMIT
        (self.scratch / "release").touch()
        self.wait_for(lambda: proxy.replies_lost, "no result was saved")
        first, second = self.worker_pids(process)
        proxy.cut()
        os.kill(first, signal.SIGKILL)
        os.kill(second, signal.SIGCONT)
        time.sleep(0.5)
        proxy.restore()
        self.assertEqual(process.wait(timeout=40), 0, output.read_text())
        self.assertEqual(len(self.executions()), 3, output.read_text())
        self.assertEqual(len(self.notes("start")), 3)

    def test_the_run_fails_if_all_workers_are_gone(self):
        nodes = [self.service(k, RELEASED) for k in range(3)]
        process, output = self.start_workers(nodes, (), 2)
        self.wait_for(lambda: len(self.notes("start")) == 2, "the services did not start")
        for pid in self.worker_pids(process):
            os.kill(pid, signal.SIGKILL)
        self.assertNotEqual(process.wait(timeout=20), 0)
        self.assertIn("Workers left: 0", output.read_text())
        self.assertIn("did not run: all workers ended early", output.read_text())
        self.assert_nothing_left(output.read_text())

    def test_an_interrupted_run_leaves_nothing_behind(self):
        # A service that ignores Ctrl-C and one that starts a process of its own.
        stubborn = "import signal\nsignal.signal(signal.SIGINT, signal.SIG_IGN)\nsignal.signal(signal.SIGTERM, signal.SIG_IGN)\n"
        child = "note(subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'], start_new_session=True).pid)\n"
        # Without the variables of its worker, as every service for a moment when it is started.
        child += "note(subprocess.Popen(['/bin/sleep', '60'], env={}).pid)\n"
        nodes = [self.service(0, stubborn + "note('ready')\n" + RELEASED), self.service(1, child + "note('ready')\n" + RELEASED)]
        for name, stop, number in (
            ("Ctrl-C", os.killpg, signal.SIGINT),  # A terminal sends it to all processes of the program.
            ("SIGINT", os.kill, signal.SIGINT),
            ("SIGTERM", os.kill, signal.SIGTERM),
            ("SIGTERM to all", os.killpg, signal.SIGTERM),
            ("closed terminal", os.killpg, signal.SIGHUP),
        ):
            with self.subTest(name):
                self.log.unlink(missing_ok=True)
                process, output = self.start_workers(nodes, (), 4, 100, "--replace")
                self.wait_for(lambda: len(self.notes("ready")) == 2, "the services did not start")
                workers = self.worker_pids(process)
                self.assertEqual(len(workers), 4)
                stop(process.pid, number)
                self.assertEqual(process.wait(timeout=10), -number, output.read_text())
                text = output.read_text()
                self.assertIn("Interrupted. Stopping", text)
                self.assertNotIn("Traceback", text)
                started = [pid for *_, pid in self.notes()] + [what for _, _, what, _ in self.notes() if type(what) is int]
                self.assertEqual(len(set(started)), 4)
                self.assertEqual([pid for pid in [*workers, *started] if alive(pid)], [])
                self.assert_nothing_left(text)
                # Nobody took the end of the services for a failure.
                self.assertEqual(self.statuses(), {0: "RUNNING", 1: "RUNNING"})
                self.assertEqual(self.executions("FAILED"), [])

    def test_mojo_run_can_be_interrupted(self):
        self.saved([self.service(k, RELEASED) for k in range(2)])
        arguments = (self.workflow, "--backend", "neo4j", "--workers", 2)
        process, output = self.start(*arguments, program=(MOJO, "run", "main.mojo"))
        self.wait_for(lambda: len(self.notes("start")) == 2, "the services did not start", 90)
        workers = self.worker_pids(process)
        os.killpg(process.pid, signal.SIGINT)
        self.assertNotEqual(process.wait(timeout=20), 0)
        self.assertIn("Interrupted. Stopping 2 workers", output.read_text())
        self.assertEqual([pid for pid in workers if alive(pid)], [])
        self.assert_nothing_left(output.read_text())

    def test_a_run_can_be_interrupted_at_any_moment(self):
        # With so many short services, the signal arrives while a worker starts one, saves a result or
        # reports it, and while the main process asks the database.
        nodes = [self.service(k) for k in range(200)]
        rng = random.Random(5)
        for round_number in range(12):
            with self.subTest(round_number):
                self.log.unlink(missing_ok=True)
                process, output = self.start_workers(nodes, (), 6, 200, "--replace")
                self.wait_for(lambda: self.notes(), "no service started")
                time.sleep(rng.random() / 2)
                number = rng.choice((signal.SIGINT, signal.SIGTERM))
                process.send_signal(number)
                self.assertEqual(process.wait(timeout=10), -number, output.read_text()[-2000:])
                self.assert_nothing_left(output.read_text())
                self.assertEqual(self.executions("FAILED"), [])

    def test_a_run_can_be_interrupted_without_the_database(self):
        proxy = DatabaseProxy(URI)
        self.addCleanup(proxy.cut)
        self.env["NEO4J_URI"] = proxy.uri
        nodes = [self.service(0, RELEASED), self.service(1)]

        def hang():
            proxy.answers = False
        for how, fail, seconds in (("refuses connections", proxy.cut, 6), ("does not answer", hang, 12)):
            with self.subTest(how):
                self.log.unlink(missing_ok=True)
                proxy.cut()
                proxy.answers = True
                proxy.restore()
                process, output = self.start_workers(nodes, (), 3, 100, "--replace")
                self.wait_for(lambda: self.notes("start").count("n0"), "the service did not start")
                workers = self.worker_pids(process)
                fail()
                time.sleep(1.5)  # The main process asks at least once a second.
                process.terminate()
                self.assertEqual(process.wait(timeout=seconds), -signal.SIGTERM, output.read_text())
                self.assertEqual([pid for pid in workers if alive(pid)], [])
                self.assert_nothing_left(output.read_text())

    def test_an_interrupted_run_removes_its_containers(self):
        fake = self.scratch / "bin" / "docker"
        fake.parent.mkdir()
        # A client that ends does not stop its container. This one writes down what it is told.
        fake.write_text(f'#!/bin/sh\necho "$@" >> {self.scratch / "docker"}\n[ "$1" = rm ] || sleep 60\n', encoding="utf-8")
        fake.chmod(0o755)
        self.env["PATH"] = f"{fake.parent}:{self.env['PATH']}"
        calls = self.scratch / "docker"
        nodes = [{"id": k, "name": f"n{k}", "platform": "docker", "image": "agent:1"} for k in range(2)]
        process, output = self.start_workers(nodes, (), 2)
        self.wait_for(lambda: calls.exists() and calls.read_text().count("run") == 2, "the containers did not start")
        process.terminate()
        process.wait(timeout=20)
        names = re.findall(r"--name=(ararat-[0-9a-f]{32})", calls.read_text())
        self.assertEqual(sorted(re.findall(r"rm --force (\S+)", calls.read_text())), sorted(names), output.read_text())

    def test_workers_finish_their_service_if_the_main_process_is_killed(self):
        nodes = [self.service(k, RELEASED) for k in range(2)] + [self.service(2)]
        edges = [{"id": 1, "label": "NEXT", "sources": [0, 1], "destinations": [2]}]
        process, output = self.start_workers(nodes, edges, 3)
        self.wait_for(lambda: len(self.notes("start")) == 2, "the services did not start")
        workers = self.worker_pids(process)
        process.kill()
        process.wait()
        self.wait_for(lambda: sum(map(alive, workers)) == 2, "the idle worker did not end")
        (self.scratch / "release").touch()
        self.wait_for(lambda: not any(map(alive, workers)), "the workers did not end")
        self.assertEqual(self.statuses(), {0: "COMPLETED", 1: "COMPLETED", 2: "PENDING"})
        self.assertEqual(self.run_program("--resume", "--workers", 2)[0], 0)
        self.assertEqual(self.statuses()[2], "COMPLETED")

    def test_idle_workers_leave_the_database_alone(self):
        proxy = DatabaseProxy(URI)
        self.addCleanup(proxy.cut)
        self.env["NEO4J_URI"] = proxy.uri
        nodes = [self.service(0, RELEASED), self.service(1)]
        edges = [{"id": 1, "label": "NEXT", "source": 0, "destinations": [1]}]
        process, output = self.start_workers(nodes, edges, 8)
        self.wait_for(lambda: self.notes("start"), "the service did not start")
        time.sleep(2)  # By now the pauses are at their longest.
        before = proxy.requests
        time.sleep(4)
        self.assertLess(proxy.requests - before, 30, "eight workers should not ask much more than once a second")
        (self.scratch / "release").touch()
        self.assertEqual(process.wait(timeout=20), 0, output.read_text())

    def test_two_runs_can_share_one_workflow(self):
        nodes = [self.service(k, "time.sleep(0.1)") for k in range(20)]
        self.assertEqual(self.run_workers(nodes, workers=1, iterations=0)[0], 0)
        first, output = self.start("--resume", "--workers", 3, "--iterations", 100)
        code, text = self.run_program("--resume", "--workers", 3, "--iterations", 100)
        self.assertEqual((first.wait(timeout=30), code), (0, 0), output.read_text() + text)
        self.assertEqual(Counter(self.notes("start")), {f"n{k}": 1 for k in range(20)})
        self.assertGreater(len({row["worker"][:20] for row in self.executions()}), 1)

    def test_workers_survive_a_short_outage(self):
        proxy = DatabaseProxy(URI)
        self.addCleanup(proxy.cut)
        self.env["NEO4J_URI"] = proxy.uri
        nodes = [self.service(k, RELEASED) for k in range(3)] + [self.service(3)]
        edges = [{"id": 1, "label": "NEXT", "sources": [0, 1, 2], "destinations": [3]}]
        process, output = self.start_workers(nodes, edges, 4, 100, "--lease-ms", 20_000)
        self.wait_for(lambda: len(self.notes("start")) == 3, "the services did not start")
        proxy.cut()
        (self.scratch / "release").touch()
        time.sleep(1.5)
        proxy.restore()
        self.assertEqual(process.wait(timeout=40), 0, output.read_text())
        self.assertEqual(Counter(self.notes("start")), {f"n{k}": 1 for k in range(4)})

    def test_a_run_that_cannot_start_ends_its_workers(self):
        broken = self.scratch / "broken.yaml"
        broken.write_text("nodes: [{id: 0, name: A, max_attempts: 0}]\nedges: []\n", encoding="utf-8")
        for arguments, message in (
            ((broken, "--backend", "neo4j", "--workers", 3), "max_attempts"),
            (("--resume", "--workers", 3), "There is no saved Neo4j workflow to resume"),
        ):
            with self.subTest(message):
                process, output = self.start(*arguments)
                self.assertEqual(process.wait(timeout=20), 1)
                self.assertIn(message, output.read_text())
                self.assertEqual(subprocess.run(["ps", "-g", str(process.pid)], capture_output=True).returncode, 1)


if __name__ == "__main__":
    unittest.main()
