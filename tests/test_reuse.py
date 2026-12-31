"""
Nodes with `reuse` take an earlier result while nothing they depend on has changed. The same scenarios run on
both backends. Neo4j needs an empty, disposable database in ARARAT_RECOVERY_TEST_URI, like the tests in
test_neo4j_worker_recovery.py.
"""

import contextlib
import hashlib
import io
import json
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
import zipfile

from test_json_data import COUNTER, MOJO, ROOT, URI, JsonDataTest

COPY = "json.dump(data, open(out, 'w'))"


def edge(edge_id, sources, destinations, **fields):
    return {"id": edge_id, "label": f"E{edge_id}", "sources": sources, "destinations": destinations, **fields}


# A package in which files share their names. Each number in it is one item of the result.
PACKAGE = {
    "eeg/__init__.py": "",
    "eeg/values.py": "GAIN = 1\n",
    "eeg/setup.py": "START = 2\n",
    "eeg/late.py": "END = 3\n",
    "eeg/filters/__init__.py": "from ..setup import START\n",
    "eeg/filters/values.py": "OFFSET = 4\n",
    "eeg/filters/fast/__init__.py": "",
    "eeg/filters/fast/values.py": "STEP = 5\n",
    "eeg/filters/fast/kernel.py":
        "from ...values import GAIN\nfrom ..values import OFFSET\nfrom .values import STEP\nfrom .. import START\n\n\n"
        "def result():\n    from ...late import END\n    return [GAIN, START, END, OFFSET, STEP]\n",
    # Python loads none of these.
    "eeg/filters/setup.py": "", "eeg/filters/fast/late.py": "", "values.py": "",
}


class CompiledTest(JsonDataTest):
    """Compiles main.mojo once, because these tests start it many times."""

    backend = ("--backend", "memory")
    program = None
    directory = ROOT  # Where Ararat is started.

    @classmethod
    def setUpClass(cls):
        if CompiledTest.program is None:
            directory = TemporaryDirectory()
            unittest.addModuleCleanup(directory.cleanup)
            unittest.addModuleCleanup(setattr, CompiledTest, "program", None)
            program = Path(directory.name) / "ararat"
            subprocess.run([MOJO, "build", "main.mojo", "-o", program], cwd=ROOT, check=True, capture_output=True)
            CompiledTest.program = program

    def setUp(self):
        super().setUp()
        self.log.touch()
        self.results = self.scratch / "results"
        self.env["ARARAT_RESULTS_DIR"] = str(self.results)
        self.workflow = self.scratch / "workflow.yaml"

    def ararat(self, *arguments):
        process = subprocess.run(
            [self.program, *map(str, arguments), *self.backend], cwd=self.directory, env=self.env, capture_output=True, text=True,
            timeout=60,
        )
        return process.returncode, process.stdout + process.stderr

    def files(self, files):
        for path, text in files.items():
            (self.scratch / path).parent.mkdir(parents=True, exist_ok=True)
            (self.scratch / path).write_text(text, encoding="utf-8")

    def write(self, nodes, edges=(), **document):
        self.workflow.write_text(json.dumps({**document, "nodes": nodes, "edges": list(edges)}), encoding="utf-8")

    def services(self, *options, succeeds=True, iterations=1):
        """Runs the workflow and returns the names of the services it started, in order."""
        self.log.write_text("", encoding="utf-8")
        count = iterations if self.backend[1] == "memory" else 50  # Neo4j counts executions instead of passes.
        code, self.output = self.ararat(self.workflow, "--iterations", count, *options)
        self.assertEqual(code == 0, succeeds, self.output)
        return [name for name, _ in self.received()]

    def plan(self, *options):
        """What --explain says: node name -> (action, reason)."""
        self.log.write_text("", encoding="utf-8")
        code, output = self.ararat(self.workflow, "--explain", *options)
        self.assertEqual(code, 0, output)
        self.assertEqual(self.received(), [], "--explain started a service")
        lines = [line for line in output.split("What a run would do:\n")[1].splitlines() if "Node" in line]
        return {line.split("(")[1].split(")")[0]: (line.split()[0], line.split("): ", 1)[1]) for line in lines}


class Scenarios:
    """What both backends have to do. A backend says how to damage and to count its saved results."""

    def reusable(self, node_id, name, body, **fields):
        return self.agent(node_id, name, body, **{"reuse": True, **fields})

    def diamond(self):
        """source -> left and right -> join, where only left imports the module `scale`."""
        self.scale = self.scratch / "scale.py"
        self.scale.write_text("FACTOR = 2\n", encoding="utf-8")
        return [
            self.reusable(0, "source", "json.dump({'x': 3}, open(out, 'w'))"),
            self.reusable(1, "left", "import scale; json.dump({'y': data['x'] * scale.FACTOR}, open(out, 'w'))"),
            self.reusable(2, "right", COPY),
            self.reusable(3, "join", "print('joined'); " + COPY),
        ], [edge(1, [0], [1, 2]), edge(2, [1, 2], [3])]

    def test_only_what_a_change_affects_runs_again(self):
        self.write(*self.diamond())
        self.assertEqual(self.plan()["source"], ("run", "no saved result yet"))
        self.assertEqual(self.plan()["join"], ("maybe", "only if node(s) 1, 2 write the same output as before"))
        self.assertEqual(sorted(self.services()), ["join", "left", "right", "source"])
        self.assertEqual({action for action, _ in self.plan().values()}, {"reuse"})
        self.assertEqual(self.services(), [])
        self.assertIn("4 of 4 results were reused from earlier executions", self.output)

        # The changed module still leads to the same output, so nothing behind it has to run.
        self.scale.write_text("FACTOR = 1 + 1\n", encoding="utf-8")
        action, reason = self.plan()["left"]
        self.assertEqual(action, "run")
        self.assertRegex(reason, r"^\S*scale.py changed$")
        self.assertEqual(self.services(), ["left"])

        self.scale.write_text("FACTOR = 5\n", encoding="utf-8")
        self.assertEqual(self.services(), ["left", "join"])
        self.assertEqual(json.loads(self.received("join")[0]), {"1": {"y": 15}, "2": {"x": 3}})

        # The first version is still there, together with everything that followed from it.
        self.scale.write_text("FACTOR = 2\n", encoding="utf-8")
        self.assertEqual(self.services(), [])

    def test_each_setting_that_can_change_the_result_counts(self):
        table = self.scratch / "table.csv"
        table.write_text("1", encoding="utf-8")
        body = "json.dump({'a': 1}, open(out, 'w'))"
        first = {"arguments": ["--level", 1], "json_input": {"x": 1}, "reuse": {"files": [str(table)]}}
        self.write([self.reusable(0, "n", body, **first)])
        self.assertEqual(self.services(), ["n"])
        for changed, reason in (
            ({"arguments": ["--level", "1 2"]}, "arguments changed from '--level 1' to '--level '\"'\"'1 2'\"'\"''"),
            ({"json_input": {"x": 2}}, "its input changed"),
            ({"json_fields": {"a": "number"}}, "json_fields changed"),
            ({"reuse": True}, f"no longer depends on {table}"),
        ):
            with self.subTest(changed=changed):
                self.write([self.reusable(0, "n", body, **{**first, **changed})])
                action, told = self.plan()["n"]
                self.assertEqual(action, "run")
                self.assertEqual(told.replace("'\"'\"'", "'"), reason.replace("'\"'\"'", "'"))
                self.assertEqual(self.services(), ["n"])
                self.assertEqual(self.services(), [])

        # How often and how long a service is tried does not change what it writes.
        self.write([self.reusable(0, "n", body, **first, max_attempts=1, timeout_seconds=30)])
        self.assertEqual(self.services(), [])
        table.write_text("2", encoding="utf-8")
        self.assertEqual(self.plan()["n"], ("run", f"{table} changed"))
        self.assertEqual(self.services(), ["n"])
        table.unlink()
        self.assertIn("No such file", self.plan()["n"][1])
        self.assertEqual(self.services(), ["n"])
        self.assertIn("The result of Node 0 will not be saved: ", self.output)

    def test_results_nobody_can_vouch_for_are_not_saved(self):
        data = self.scratch / "data.txt"
        data.write_text("", encoding="utf-8")
        self.write([
            self.reusable(0, "fails", "sys.exit(1)", max_attempts=1),
            self.reusable(1, "invalid", "open(out, 'w').write('{')", max_attempts=1),
            self.reusable(2, "restless", f"open({str(data)!r}, 'a').write('x'); " + COUNTER, reuse={"files": [str(data)]}),
            self.agent(3, "plain", COUNTER),
        ])
        for _ in range(2):
            self.assertEqual(sorted(self.services(succeeds=False)), ["fails", "invalid", "plain", "restless"])
            self.assertIn("Not saving the result: the service or one of its files changed while it ran", self.output)
        self.assertEqual(self.count(), 0)
        self.assertEqual(self.plan()["plain"], ("run", "it does not set 'reuse: true'"))

    def test_rounds_of_a_loop_are_reused_one_by_one(self):
        counter = self.reusable(0, "n", COUNTER, json_fields={"count": "number"})
        loop = edge(1, [0], [0], until={"field": "count", "at_least": 3})
        self.write([counter], [loop])
        self.assertEqual(self.services(iterations=9), ["n"] * 3)
        self.assertEqual(self.services(iterations=9), [])
        self.assertIn("3 round(s), reached its goal with count = 3", self.output)
        loop["until"]["at_least"] = 5
        self.write([counter], [loop])
        self.assertEqual(self.services(iterations=9), ["n"] * 2)

    def test_relative_imports_count_as_python_resolves_them(self):
        body = "from eeg.filters.fast import kernel; json.dump(kernel.result(), open(out, 'w'))"
        changes = (
            ("eeg/values.py", "GAIN"), ("eeg/setup.py", "START"), ("eeg/late.py", "END"),
            ("eeg/filters/values.py", "OFFSET"), ("eeg/filters/fast/values.py", "STEP"),
        )
        # With the services inside of the working directory, and outside.
        for directory, changed in ((self.scratch, changes), (ROOT, changes[:1])):
            self.directory = directory
            self.files(PACKAGE)
            self.write([self.reusable(0, "n", body), self.reusable(1, "after", COPY)], [edge(1, [0], [1])])
            self.ararat("--clear-results")
            self.assertEqual(self.services(), ["n", "after"])
            expected = [1, 2, 3, 4, 5]
            for i, (path, name) in enumerate(changed):
                with self.subTest(directory=directory, changed=path):
                    self.files({path: f"{name} = {i + 60}\n"})
                    expected[i] = i + 60
                    self.assertRegex(" ".join(self.plan()["n"]), rf"^run (\S*/)?{path} changed$")
                    self.assertEqual(self.services(), ["n", "after"])
                    self.assertEqual(json.loads(self.received("after")[0]), expected)
            with self.subTest(directory=directory, changed="only files that Python does not load"):
                self.assertEqual(self.services(), [])
                self.files({path: "CHANGED = 1\n" for path in ("eeg/filters/setup.py", "eeg/filters/fast/late.py", "values.py")})
                self.assertEqual(self.services(), [])

    def link(self):
        """The package `radar` holds a link to radar/impl/track.py, which imports `.units`."""
        self.directory = self.scratch
        self.files({"radar/__init__.py": "", "radar/units.py": "SCALE = 1\n", "radar/impl/track.py": "from .units import SCALE\n"})
        (self.scratch / "radar" / "track.py").symlink_to("impl/track.py")
        self.write([self.reusable(0, "n", "from radar import track; json.dump(track.SCALE, open(out, 'w'))")])

    def test_relative_imports_start_where_a_link_is(self):
        self.link()
        self.assertEqual(self.services(), ["n"])
        for path, text, started in (
            ("radar/units.py", "SCALE = 2\n", ["n"]),
            ("radar/impl/track.py", "from .units import SCALE  # Changed\n", ["n"]),
            ("radar/impl/units.py", "SCALE = 3\n", []),  # Next to the file, but Python looks next to the link.
            ("radar/units.py", "SCALE = 4\n", ["n"]),
        ):
            with self.subTest(changed=path, text=text):
                self.files({path: text})
                self.assertEqual(self.services(), started)

    def test_a_damaged_result_is_replaced(self):
        self.write([self.reusable(0, "n", COUNTER)])
        self.assertEqual(self.services(), ["n"])
        self.damage()
        self.assertEqual(self.plan()["n"][0], "run")
        self.assertEqual(self.services(), ["n"])
        self.assertIn("Ignoring the damaged saved result", self.output)
        self.assertEqual(self.services(), [])

    def test_no_reuse_runs_everything_and_clearing_forgets(self):
        self.write([self.reusable(0, "n", COUNTER)])
        self.assertEqual(self.services(), ["n"])
        self.assertEqual(self.services("--no-reuse"), ["n"])
        self.assertEqual(self.services(), [])
        code, output = self.ararat("--clear-results")
        self.assertEqual((code, output.splitlines()[-1]), (0, "Removed 1 saved result(s)."))
        self.assertEqual(self.services(), ["n"])


class TestMemoryReuse(Scenarios, CompiledTest):
    def saved(self):
        return sorted(self.results.glob("*.json"))

    def count(self):
        return len(self.saved())

    def damage(self):
        file, = self.saved()
        entry = json.loads(file.read_text(encoding="utf-8"))
        file.write_text(json.dumps({**entry, "output": '{"count": 7}'}), encoding="utf-8")

    def test_the_directory_is_bounded_and_keeps_what_others_put_there(self):
        self.results.mkdir()
        (self.results / "notes.json").write_text("mine", encoding="utf-8")
        for i in range(502):
            file = self.results / f"{i:064x}.json"
            file.touch()
            os.utime(file, (i, i))
        self.write([self.reusable(0, "n", COUNTER)])
        self.assertEqual(self.services(), ["n"])
        self.assertEqual(len(self.saved()), 501)  # 500 results and the notes
        self.assertFalse((self.results / f"{2:064x}.json").exists())
        self.assertTrue((self.results / f"{3:064x}.json").exists())
        self.ararat("--clear-results")
        self.assertEqual([file.name for file in self.results.iterdir()], ["notes.json"])

    def test_a_store_that_does_not_work_does_not_fail_the_run(self):
        self.results.write_text("not a directory", encoding="utf-8")
        self.write([self.reusable(0, "n", COUNTER)])
        self.assertEqual(self.services(), ["n"])
        self.assertIn("Could not save the result", self.output)

    def test_a_bundle_holds_the_files_that_a_result_depends_on(self):
        from scripts.run_bundle import collect_script

        self.link()
        self.files({**PACKAGE, "eeg/loop.py": "def f():\n    from .again import loop\n"})
        (self.scratch / "eeg" / "again").symlink_to(".")  # The search has to end in spite of it.
        self.write([self.reusable(0, "n", "import eeg.loop, radar.track, eeg.filters.fast.kernel; " + COUNTER)])
        self.assertEqual(self.services(), ["n"])
        file, = self.saved()
        packed = collect_script(self.scratch, "n.py")
        self.assertEqual(json.loads(json.loads(file.read_text(encoding="utf-8"))["parts"])["code"],
                         {path: hashlib.sha256(source).hexdigest() for path, source in packed.items()})

    def test_an_image_counts_with_its_content(self):
        docker = self.scratch / "docker"
        image_id = self.scratch / "id"
        docker.write_text(
            f"#!{sys.executable}\nimport os, sys\nargs = sys.argv[1:]\n"
            f"if args[0] == 'image':\n    sys.exit(print(open({str(image_id)!r}).read()) if os.path.exists({str(image_id)!r}) else 1)\n"
            "host = args[args.index('--mount') + 1].split('source=')[1].split(',')[0]\n"
            f"open({str(self.log)!r}, 'a').write('[\"image\", null]\\n')\n"
            "open(host + '/out.json', 'w').write('{}')\n", encoding="utf-8")
        docker.chmod(0o755)
        self.env["PATH"] = f"{self.scratch}{os.pathsep}{self.env['PATH']}"
        self.write([{"id": 0, "name": "n", "platform": "docker", "image": "lab/tool:1", "json_io": True, "reuse": True}])
        # Nobody knows which content the tag stands for before Docker has pulled it.
        self.assertEqual(self.plan()["n"], ("run", "Docker has no local image lab/tool:1 yet"))
        self.assertEqual(self.services(), ["image"])
        self.assertEqual(self.count(), 0)
        image_id.write_text("sha256:1", encoding="utf-8")
        self.assertEqual(self.services(), ["image"])
        self.assertEqual(self.services(), [])
        image_id.write_text("sha256:2", encoding="utf-8")
        self.assertEqual(self.plan()["n"], ("run", "lab/tool:1 changed"))
        self.assertEqual(self.services(), ["image"])

    def test_any_join_is_not_predicted(self):
        nodes = [self.reusable(0, "a", COUNTER), self.reusable(1, "b", COUNTER), self.reusable(2, "c", COPY, join_mode="ANY")]
        self.write(nodes, [edge(1, [0], [2]), edge(2, [1], [2])])
        self.services()
        self.assertEqual(self.plan()["c"], ("maybe", "it reads whatever has arrived when it starts (join_mode: ANY)"))


@unittest.skipUnless(URI, "requires ARARAT_RECOVERY_TEST_URI")
class TestNeo4jReuse(Scenarios, CompiledTest):
    backend = ("--backend", "neo4j")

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

    def count(self):
        return self.query("MATCH (s:SavedResult) RETURN count(s) AS n")[0]["n"]

    def damage(self):
        self.query("MATCH (s:SavedResult) SET s.entry = replace(s.entry, '1', '2')")

    def test_old_results_make_room_for_new_ones(self):
        self.query("UNWIND range(1, 502) AS i CREATE (:SavedResult {key: toString(i), image: 'x', entry: '', used_ms: i})")
        self.write([self.reusable(0, "n", COUNTER)])
        self.assertEqual(self.services(), ["n"])
        self.assertEqual(self.count(), 500)
        self.assertEqual(self.query("MATCH (s:SavedResult) RETURN min(s.used_ms) AS oldest"), [{"oldest": 4}])

    def test_workers_that_join_a_run_share_the_results(self):
        nodes = [self.reusable(i, f"n{i}", f"import time; time.sleep(0.2); json.dump({i}, open(out, 'w'))") for i in range(6)]
        self.write(nodes)
        self.assertEqual(len(self.services()), 6)
        # Load the workflow again and stop, then let two workers take what is left.
        self.log.write_text("", encoding="utf-8")
        self.ararat(self.workflow, "--iterations", 1)
        command = [self.program, "--resume", "--iterations", "50"]
        workers = [subprocess.Popen(command, cwd=ROOT, env=self.env, stdout=subprocess.PIPE, text=True) for _ in range(2)]
        for worker in workers:
            output = worker.communicate(timeout=60)[0]
            self.assertEqual(worker.returncode, 0, output)
        self.assertEqual(self.received(), [])
        self.assertEqual(self.query("MATCH (r:ExecutionRecord) RETURN count(r) AS n, count(DISTINCT r.node_id) AS nodes"),
                         [{"n": 6, "nodes": 6}])

    def test_provenance_says_where_a_reused_result_comes_from(self):
        from scripts import run_bundle, trace_data
        from scripts.northbound_api import get_provenance_neo4j

        def records():
            return {row["name"]: row for row in self.query(
                "MATCH (r:ExecutionRecord) RETURN r.node_name AS name, r.execution_id AS id, r.reused_from AS origin, "
                "r.output_sha256 AS stdout, r.json_sha256 AS json")}

        nodes, edges = self.diamond()
        nodes[3]["arguments"] = ["--label", "${label}"]
        self.write(nodes, edges, parameters={"label": "caf\u00e9"})
        self.services()
        first = records()
        self.assertEqual(self.services("--set", "label=tea"), ["join"])
        second = records()
        self.assertEqual(second["left"]["origin"], first["left"]["id"])
        self.assertEqual(second["join"]["origin"], "")
        self.assertEqual(self.services(), [])
        third = records()
        for name in first:
            self.assertEqual(third[name]["origin"], first[name]["id"])
            self.assertNotEqual(third[name]["id"], first[name]["id"])
            self.assertEqual([third[name][key] for key in ("stdout", "json")], [first[name][key] for key in ("stdout", "json")])
        self.assertEqual(first["join"]["stdout"], hashlib.sha256(b"joined\n").hexdigest())

        actions = {e["instrument"]["@id"]: e for e in get_provenance_neo4j(self.driver)["@graph"]
                   if "identifier" in e and "instrument" in e}
        join = actions["#node-3"]
        self.assertEqual(join["name"], "Reuse an earlier result of join (3)")
        self.assertEqual(join["ararat:reusedFrom"], first["join"]["id"])
        self.assertIn("The service was not started", join["description"])
        self.assertEqual(join["ararat:arguments"], ["--label", "caf\u00e9"])
        self.assertEqual(join["ararat:parameters"], ['label="caf\u00e9"'])
        self.assertEqual(len(join["object"]), 2)

        # A bundle of a reused run holds the outputs, and names the options a new run needs.
        self.services("--set", "label=tea")
        environment = {"NEO4J_URI": URI, "NEO4J_USER": self.auth[0], "NEO4J_PASSWORD": self.auth[1]}
        bundle, out = self.scratch / "run.zip", io.StringIO()
        with patch.dict(os.environ, environment), contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
            packed = run_bundle.main(["pack", str(self.workflow), "--output", str(bundle), "--root", str(self.scratch)])
            traced = trace_data.main(["--node", "3", "--verify"])
        self.assertEqual((packed, traced), (0, 0), out.getvalue())
        self.assertIn("To repeat it, add --set label=tea", out.getvalue())
        self.assertIn(f"reused from execution {second['join']['id']}", out.getvalue())

    def test_an_unpacked_bundle_with_relative_imports_runs_again(self):
        from scripts import run_bundle

        self.directory = self.scratch
        self.files(PACKAGE)
        body = "from eeg.filters.fast import kernel; json.dump(kernel.result(), open(out, 'w'))"
        self.write([self.reusable(0, "n", body, image="n.py")])
        self.assertEqual(self.services(), ["n"])
        bundle, unpacked = self.scratch / "run.zip", self.scratch / "unpacked"
        environment = {"NEO4J_URI": URI, "NEO4J_USER": self.auth[0], "NEO4J_PASSWORD": self.auth[1]}
        with patch.dict(os.environ, environment), contextlib.redirect_stdout(io.StringIO()) as out:
            code = run_bundle.main(["pack", str(self.workflow), "--output", str(bundle), "--root", str(self.scratch)])
        self.assertEqual(code, 0, out.getvalue())
        with zipfile.ZipFile(bundle) as archive:
            archive.extractall(unpacked)
        self.directory, self.workflow = unpacked, unpacked / self.workflow.name
        self.assertEqual(self.services("--no-reuse"), ["n"])
        self.assertEqual(self.query("MATCH (n:ServiceNode) RETURN n.json_output AS output"), [{"output": "[1, 2, 3, 4, 5]"}])


if __name__ == "__main__":
    unittest.main()
