"""
Packing, checking and comparing runs. The live tests need an empty, disposable Neo4j in
ARARAT_RECOVERY_TEST_URI, like those in test_neo4j_worker_recovery.py.
"""

import contextlib
import hashlib
import io
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
import zipfile

import test_neo4j_worker_recovery as recovery  # The class itself would be collected as a test here, too.
from test_neo4j_worker_recovery import MOJO, ROOT, URI

try:
    import yaml  # noqa: F401
    from scripts import run_bundle as bundles, trace_data
    from scripts.northbound_api import build_rocrate_provenance
except ImportError:
    bundles = None

SERVICES = {"sensor.py": "import helper\n", "filter.py": "print('filter')\n", "helper.py": "SCALE = 1\n"}


def digest(value):
    return hashlib.sha256(json.dumps(value).encode()).hexdigest()


class BundleTest(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.scratch = Path(directory.name)

    def command(self, *arguments):
        """Runs the command line in this process: exit code, stdout, stderr."""
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = bundles.main([str(argument) for argument in arguments])
        return code, out.getvalue(), err.getvalue()


@unittest.skipUnless(bundles, "requires PyYAML")
class OfflineTest(BundleTest):
    """A sensor (node 0) feeds a filter (node 1). Each step is (node, value written, steps read) or (node, failure reason)."""

    def definition(self, **sensor):
        return {
            "workflow_name": "Test",
            "nodes": [
                {"id": 0, "name": "Sensor", "platform": "local", "image": "sensor.py", **sensor},
                {"id": 1, "name": "Filter", "platform": "local", "image": "filter.py"},
            ],
            "edges": [{"id": 1, "label": "DATA", "source": 0, "destinations": [1]}],
        }

    def crate(self, steps, definition):
        records = []
        for number, (node_id, *rest) in enumerate(steps):
            node = definition["nodes"][node_id]
            record = {
                "node_id": node_id, "node_name": node["name"], "platform": "local", "image": node["image"],
                "timestamp_utc": f"2026-12-01T10:00:{number:02}+00:00", "execution_id": f"e{number}",
            }
            if len(rest) == 1:
                record.update(status="FAILED", failure_reason=rest[0])
            else:
                value, used = rest
                record.update(
                    status="COMPLETED", output_sha256=digest(f"text {number}"), json_sha256=digest(value),
                    json_bytes=len(json.dumps(value)), used_executions=[f"e{i}" for i in used],
                )
            records.append(record)
        return build_rocrate_provenance(definition["nodes"], definition["edges"], records, {}, "Test")

    def bundle(self, name, steps, services=SERVICES, software=None, **sensor):
        """Writes a bundle which, like a real one, holds only the newest output of each node."""
        root = self.scratch / f"{name}-files"
        root.mkdir()
        for path, text in services.items():
            (root / path).write_text(text, encoding="utf-8")
        definition = self.definition(**sensor)
        crate = self.crate(steps, definition)
        newest = {
            step[0]: {"node_id": step[0], "execution_id": f"e{i}", "output": json.dumps(step[1])}
            for i, step in enumerate(steps) if len(step) == 3
        }
        sources, needed, notes = bundles.collect_sources(root, definition, [])
        self.assertEqual(notes, [])
        outputs, names = bundles.collect_outputs(crate, newest.values())
        crate = bundles.describe_software(crate, software or {}, "abc123" if software else None)
        path = self.scratch / f"{name}.zip"
        workflow = ("workflow.yaml", json.dumps(definition).encode())
        bundles.write_bundle(path, bundles.build_bundle(crate, workflow, sources, needed, outputs, names))
        return path

    def compare(self, first, second, *options):
        code, out, err = self.command("compare", first, second, "--format", "json", *options)
        self.assertIn(code, (0, 1), err)
        report = json.loads(out)
        self.assertEqual(report["same"], code == 0)
        return report


ROUND = [(0, {"x": 1}, []), (1, {"y": 2}, [0])]


class TestCompare(OfflineTest):
    def test_equal_results_match_although_the_printed_text_and_replays_differ(self):
        replayed = [(0, "worker_lost"), (0, {"x": 1}, []), (1, {"y": 2}, [1])]
        report = self.compare(self.bundle("a", ROUND), self.bundle("b", replayed))
        self.assertTrue(report["same"])
        self.assertEqual(report["matching"], 2)

    def test_first_difference_is_told_apart_from_its_consequences(self):
        a = self.bundle("a", [*ROUND, (0, {"x": 3}, []), (1, {"y": 4}, [2])])
        b = self.bundle("b", [*ROUND, (0, {"x": 3.5}, []), (1, {"y": 4.5}, [2])])
        report = self.compare(a, b)
        self.assertEqual(report["matching"], 2)
        cause, = report["causes"]
        self.assertEqual((cause["node_id"], cause["result"], cause["cause"]), (0, 2, "output"))
        self.assertEqual(cause["changes"], ["x: 3 -> 3.5"])
        self.assertEqual(report["consequences"], ["Filter (node 1, result 2)"])
        text = self.command("compare", a, b)[1]
        self.assertIn("First difference: Sensor (node 0, result 2)\n", text)
        self.assertIn("1 result(s) differ after reading one that already differed", text)

    def test_result_after_equal_input_is_the_service_itself(self):
        report = self.compare(self.bundle("a", ROUND), self.bundle("b", [ROUND[0], (1, {"y": 9}, [0])]))
        cause, = report["causes"]
        self.assertEqual((cause["node_id"], cause["cause"]), (1, "output"))
        self.assertIn("read the same input in both runs", cause["explanation"])

    def test_changed_settings_and_files_are_named(self):
        a = self.bundle("a", ROUND)
        changed = [(0, {"x": 7}, []), ROUND[1]]
        settings, = self.compare(a, self.bundle("b", changed, json_input={"gain": 2}))["causes"]
        self.assertEqual(settings["cause"], "settings")
        self.assertIn("json_input", settings["explanation"])
        report = self.compare(a, self.bundle("c", changed, dict(SERVICES, **{"helper.py": "SCALE = 7\n"})))
        self.assertEqual(report["changed_files"], ["helper.py"])
        self.assertEqual(report["causes"][0]["cause"], "service")
        self.assertIn("different versions of helper.py", report["causes"][0]["explanation"])

    def test_other_inputs_are_named(self):
        twice = [ROUND[0], (0, {"x": 1}, [])]
        report = self.compare(
            self.bundle("a", [*twice, (1, {"y": 2}, [0])]), self.bundle("b", [*twice, (1, {"y": 3}, [1])]),
        )
        self.assertEqual(report["causes"][0]["cause"], "inputs")
        self.assertIn("Sensor (node 0, result 1) and from Sensor (node 0, result 2)", report["causes"][0]["explanation"])

    def test_missing_results_and_failures_are_counted(self):
        a, b = self.bundle("a", ROUND), self.bundle("b", [ROUND[0], (1, "service_failed")])
        report = self.compare(a, b)
        self.assertEqual(report["causes"], [])
        self.assertEqual(report["counts"], [{"node_id": 1, "results": [1, 0], "failures": [None, "service_failed"]}])
        self.assertIn("Node 1 has 1 result(s) in A and 0 result(s) in B, then it failed (service_failed).",
                      self.command("compare", a, b)[1])

    def test_exported_crate_can_be_compared_with_a_bundle(self):
        exported = self.scratch / "provenance.json"
        exported.write_text(json.dumps(self.crate([ROUND[0], (1, {"y": 9}, [0])], self.definition())), encoding="utf-8")
        cause, = self.compare(self.bundle("a", ROUND), exported)["causes"]
        self.assertEqual((cause["node_id"], cause["changes"]), (1, None))

    def test_other_software_versions_are_named(self):
        old, new = {"Python": "3.14.0", "numpy": "2.1"}, {"Python": "3.14.0", "numpy": "2.2", "scipy": "1.0"}
        a = self.bundle("a", ROUND, software=old)
        b = self.bundle("b", [ROUND[0], (1, {"y": 9}, [0])], software=new)
        report = self.compare(a, b)
        self.assertEqual(report["software"], {"numpy": ["2.1", "2.2"], "scipy": [None, "1.0"]})
        self.assertIn("or from the other software versions", report["causes"][0]["explanation"])
        self.assertIn("numpy: 2.1 in A, 2.2 in B\nscipy: not used in A, 1.0 in B\n", self.command("compare", a, b)[1])
        self.assertNotIn("softwareVersion", bundles.ARARAT_ENGINE, "the version leaked into other crates")

    def test_software_covers_what_the_services_import(self):
        software = bundles.collect_software({"a.py": b"import yaml.nodes\nimport json\nimport no_such_module\n"})
        self.assertIn("Python", software)
        self.assertEqual([name for name in software if name.lower() == "pyyaml"], ["PyYAML"])
        self.assertEqual(len(software), 3)  # With Python and the system. json is a part of Python.

    def test_tolerance_accepts_rounding_differences_only(self):
        def steps(x, y, unit="mV"):
            return [(0, {"x": x, "unit": unit}, []), (1, {"y": y}, [0])]

        a, b = self.bundle("a", steps(1.0, 100)), self.bundle("b", steps(1.0 + 1e-12, 100.5))
        self.assertEqual(self.compare(a, b)["causes"][0]["node_id"], 0)
        # The input is close enough now, so the difference in the filter is its own.
        report = self.compare(a, b, "--tolerance", "1e-9")
        self.assertEqual((report["matching"], report["within_tolerance"]), (1, 1))
        self.assertEqual((report["causes"][0]["node_id"], report["causes"][0]["changes"]), (1, ["y: 100 -> 100.5"]))
        self.assertTrue(self.compare(a, b, "--tolerance", "0.01")["same"])
        self.assertIn("2 result(s) are the same in both runs, 2 of them within the tolerance.",
                      self.command("compare", a, b, "--tolerance", "0.01")[1])
        text = self.compare(a, self.bundle("c", steps(1.0, 100, "V")), "--tolerance", "0.5")
        self.assertEqual(text["causes"][0]["changes"], ['unit: "mV" -> "V"'])

    def test_tolerance_does_not_hide_results_that_are_not_in_the_bundle(self):
        # Neo4j keeps only the newest output, so the first round is known by its digest.
        a = self.bundle("a", [(0, {"x": 1.0}, []), (0, {"x": 2.0}, [])])
        b = self.bundle("b", [(0, {"x": 1.0 + 1e-12}, []), (0, {"x": 2.0}, [])])
        code, out, _ = self.command("compare", a, b, "--tolerance", "1e-9")
        self.assertEqual(code, 1)
        self.assertIn("The tolerance does not apply to 1 other result(s)", out)

    def test_changes_inside_an_output(self):
        for first, second, lines in (
            ({"a": [1, {"b": 2}]}, {"a": [1, {"b": 3}]}, ["a[1].b: 2 -> 3"]),
            ({"a": 1, "b": 2}, {"b": 2, "c": 3}, ["a: 1 -> missing", "c: missing -> 3"]),
            ({"a": 1}, {"a": True}, ["a: 1 -> true"]),
            ([1, 2], [1], ["value: [1, 2] -> [1]"]),
        ):
            with self.subTest(first=first):
                self.assertEqual(list(bundles.json_changes(first, second)), lines)
        a = self.bundle("a", [(0, list(range(50)), [])])
        changes = self.compare(a, self.bundle("b", [(0, list(range(1, 51)), [])]))["causes"][0]["changes"]
        self.assertEqual((len(changes), changes[-1]), (11, "and 40 more"))


class TestParametersAndReuse(OfflineTest):
    def records(self, threshold):
        return [{"node_id": 0, "node_name": "Sensor", "platform": "local", "image": "sensor.py", "status": "COMPLETED",
                 "timestamp_utc": "2026-12-01T10:00:00+00:00", "execution_id": "e0", "output_sha256": digest("text"),
                 "json_sha256": digest(threshold), "json_bytes": 3, "used_executions": [],
                 "arguments": json.dumps(["--threshold", str(threshold)]), "parameters": json.dumps({"threshold": threshold})}]

    def test_a_different_parameter_explains_a_different_result(self):
        paths = []
        for threshold in (0.1, 0.2):
            crate = build_rocrate_provenance([self.definition()["nodes"][0]], [], self.records(threshold), {}, "Test")
            paths.append(self.scratch / f"{threshold}.json")
            paths[-1].write_text(json.dumps(crate), encoding="utf-8")
        cause, = self.compare(*paths)["causes"]
        self.assertEqual((cause["cause"], cause["explanation"]),
                         ("settings", "The runs used different values of threshold (0.1 and 0.2)."))
        self.assertEqual(bundles.replaced_parameters(crate, {"parameters": {"threshold": 0.1}}), ["--set threshold=0.2"])
        self.assertEqual(bundles.replaced_parameters(crate, {"parameters": {"threshold": 0.2}}), [])

    def test_listed_files_are_packed_and_missing_ones_are_named(self):
        for path in ("filter.py", "sensor.py", "table.csv"):
            (self.scratch / path).write_text("", encoding="utf-8")
        definition = self.definition(reuse={"files": ["table.csv", "gone.csv"]})
        files, _, notes = bundles.collect_sources(self.scratch, definition, [])
        self.assertEqual(sorted(files), ["filter.py", "sensor.py", "table.csv"])
        self.assertEqual(len(notes), 1)
        self.assertIn("reads gone.csv, which is not a file below", notes[0])


class TestVerify(OfflineTest):
    def rewrite(self, path, change):
        """Applies change to the list of (name, content) of a bundle."""
        with zipfile.ZipFile(path) as archive:
            files = [(name, archive.read(name)) for name in archive.namelist()]
        target = self.scratch / "changed.zip"
        with zipfile.ZipFile(target, "w") as archive:
            for name, data in change(files):
                archive.writestr(name, data)
        return target

    def test_untouched_bundle_is_accepted(self):
        code, out, _ = self.command("verify", self.bundle("a", ROUND))
        self.assertEqual((code, out), (0, "All 6 files match ro-crate-metadata.json.\n"))

    def test_every_kind_of_change_is_found(self):
        original = self.bundle("a", ROUND)
        output = "outputs/node-1-result-1.json"
        for problem, change in (
            (f"{output} was changed", lambda files: [(n, b'{"y": 3}' if n == output else d) for n, d in files]),
            (f"{output} is missing", lambda files: [(n, d) for n, d in files if n != output]),
            ("extra.py is not described in ro-crate-metadata.json", lambda files: [*files, ("extra.py", b"")]),
        ):
            with self.subTest(problem):
                changed = self.rewrite(original, change)
                code, out, _ = self.command("verify", changed)
                self.assertEqual((code, out), (1, problem + "\n"))
                code, _, err = self.command("compare", original, changed)
                self.assertEqual(code, 2)
                self.assertIn(problem, err)

    def test_other_files_are_refused(self):
        text = self.scratch / "text.zip"
        text.write_text("not an archive", encoding="utf-8")
        other = self.scratch / "other.zip"
        with zipfile.ZipFile(other, "w") as archive:
            archive.writestr("readme.txt", "hello")
        foreign = self.scratch / "foreign.json"
        foreign.write_text('{"@graph": [{"@id": "./"}]}', encoding="utf-8")
        for arguments, message in (
            (("verify", text), "is not a ZIP file"),
            (("verify", other), "is not a run bundle"),
            (("verify", self.scratch / "none.zip"), "No such file"),
            (("compare", foreign, foreign), "does not describe an Ararat run"),
        ):
            with self.subTest(message):
                code, _, err = self.command(*arguments)
                self.assertEqual(code, 2)
                self.assertIn(message, err)


class TestTraceFromBundle(OfflineTest):
    """scripts/trace_data.py reads a bundle without Neo4j."""

    def trace(self, *arguments):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err), patch.dict(os.environ, {"NEO4J_PASSWORD": ""}):
            code = trace_data.main([str(argument) for argument in arguments])
        return code, out.getvalue(), err.getvalue()

    def test_lineage_is_read_from_a_bundle(self):
        path = self.bundle("a", [(0, "worker_lost"), (0, {"x": 1}, []), (1, {"y": 2}, [1])])
        code, out, _ = self.trace("--node", 1, "--bundle", path)
        self.assertEqual((code, out), (0, (
            f"Filter (node 1, run 1): 8 bytes, sha256 {digest({'y': 2})[:12]}\n"
            f"<- Sensor (node 0, run 2): 8 bytes, sha256 {digest({'x': 1})[:12]}\n"
        )))
        self.assertIn("failed: worker_lost", self.trace("--node", 0, "--run", 1, "--bundle", path)[1])

    def test_unreadable_bundle_is_reported(self):
        path = self.scratch / "text.zip"
        path.write_text("not a bundle", encoding="utf-8")
        code, _, err = self.trace("--node", 1, "--bundle", path)
        self.assertEqual(code, 2)
        self.assertIn("does not describe an Ararat run", err)


class TestPackedFiles(OfflineTest):
    def test_imports_of_the_bundled_services_are_found(self):
        found = bundles.collect_script(ROOT, "scripts/eo_agents/fusion.py")
        self.assertEqual(sorted(found), ["scripts/agent_io.py", "scripts/eo_agents/fusion.py"])

    def test_imports_may_be_nested_circular_or_a_package(self):
        for path, text in {
            "services/run.py": "def main():\n    from tools import scale\n",
            "tools/__init__.py": "import tools.scale\n", "tools/scale.py": "import tools\nimport json\n",
        }.items():
            (self.scratch / path).parent.mkdir(exist_ok=True)
            (self.scratch / path).write_text(text, encoding="utf-8")
        found = bundles.collect_script(self.scratch, "services/run.py")
        self.assertEqual(sorted(found), ["services/run.py", "tools/__init__.py", "tools/scale.py"])

    def test_relative_imports_are_found_where_python_finds_them(self):
        """The packed files have to be the ones that Python loads from the folder, no more and no less."""
        package = {"run.py": "import a.b.c\n", "a/__init__.py": "", "a/b/__init__.py": "", "util.py": "",
                   "a/util.py": "", "a/b/util.py": ""}
        loaded = "; import json, os, sys; print(json.dumps([os.path.realpath(m.__file__) for m in " \
                 "list(sys.modules.values()) if getattr(m, '__file__', None)]))"
        for name, files, link in (
            ("one dot", {"a/b/c.py": "from .util import __name__\n"}, None),
            ("two dots", {"a/b/c.py": "from ..util import __name__\n"}, None),
            ("no module name", {"a/b/c.py": "from .. import util\n"}, None),
            ("both", {"a/b/c.py": "from . import util\nfrom ..util import __name__\n"}, None),
            ("package initializer", {"a/b/__init__.py": "from ..util import __name__\n", "a/b/c.py": ""}, None),
            ("function", {"a/b/c.py": "def f():\n    from ..util import __name__\n\n\nf()\n"}, None),
            ("three dots", {"run.py": "import a.b.c.d\n", "a/b/c/__init__.py": "", "a/b/c/util.py": "",
                            "a/b/c/d.py": "from ...util import __name__\n"}, None),
            ("a package before a module",
             {"a/b/c.py": "from ..data import __name__\n", "a/data.py": "", "a/data/__init__.py": ""}, None),
            ("a link into the package", {"a/b/impl/c.py": "from .util import __name__\n"}, ("a/b/c.py", "impl/c.py")),
            ("a link out of the package", {"impl/c.py": "from ..util import __name__\n"}, ("a/b/c.py", "../../impl/c.py")),
            ("a link next to the same name", {"impl/c.py": "from .util import __name__\n", "impl/util.py": ""},
             ("a/b/c.py", "../../impl/c.py")),
            ("a linked package", {"impl/b/__init__.py": "", "impl/b/c.py": "from ..data import __name__\n", "a/data.py": "",
                                  "impl/data.py": "", "run.py": "import a.e.c\n"}, ("a/e", "../impl/b")),
            ("a link to its own folder", {"a/b/c.py": "def f():\n    from .again import c\n"}, ("a/b/again", ".")),
        ):
            with self.subTest(name), TemporaryDirectory() as folder:
                root = Path(folder).resolve()
                for path, text in {**package, **files}.items():
                    (root / path).parent.mkdir(parents=True, exist_ok=True)
                    (root / path).write_text(text, encoding="utf-8")
                if link:
                    (root / link[0]).symlink_to(link[1])
                process = subprocess.run([sys.executable, "-c", "import run" + loaded], cwd=root, capture_output=True, text=True)
                self.assertEqual(process.returncode, 0, process.stderr)
                paths = [Path(path) for path in json.loads(process.stdout)]
                expected = [path.relative_to(root).as_posix() for path in paths if path.is_relative_to(root)]
                self.assertEqual(sorted(bundles.collect_script(root, "run.py")), sorted(expected))

    def test_relative_imports_do_not_leave_the_root(self):
        root = self.scratch / "root"
        (root / "tools").mkdir(parents=True)
        (self.scratch / "secret.py").write_text("KEY = 1\n", encoding="utf-8")
        (root / "run.py").write_text("import tools.a\n", encoding="utf-8")
        (root / "tools" / "a.py").write_text("from ...secret import KEY\nfrom ....secret import KEY\n", encoding="utf-8")
        self.assertEqual(sorted(bundles.collect_script(root, "run.py")), ["run.py", "tools/a.py"])

    def test_a_relative_import_is_not_an_installed_package(self):
        self.assertIn("PyYAML", bundles.collect_software({"run.py": b"import yaml\n"}))
        self.assertNotIn("PyYAML", bundles.collect_software({"tools/a.py": b"from .yaml import load\n"}))

    def test_files_outside_the_root_are_left_out(self):
        root = self.scratch / "root"
        root.mkdir()
        (self.scratch / "secret.py").write_text("KEY = 1\n", encoding="utf-8")
        (root / "link.py").symlink_to(self.scratch / "secret.py")
        for image in ("../secret.py", str(self.scratch / "secret.py"), "link.py"):
            with self.subTest(image):
                files, _, notes = bundles.collect_sources(root, {"nodes": [{"id": 4, "platform": "local", "image": image}]}, [])
                self.assertEqual(files, {})
                self.assertIn(f"Node 4 runs {image}, which is not a file below", notes[0])
        with self.assertRaisesRegex(bundles.BundleError, "--include ../secret.py is not a file below"):
            bundles.collect_sources(root, {"nodes": []}, ["../secret.py"])

    def test_workflow_file_must_be_the_one_that_ran(self):
        definition = self.definition()
        nodes = [dict(node) for node in definition["nodes"]]
        edges = [{"id": 1, "sources": [0], "destinations": [1]}]
        self.assertEqual(bundles.check_definition(definition, nodes, edges, "w.yaml"), [])
        self.assertIn("hot-swapped", bundles.check_definition(definition, nodes, [], "w.yaml")[0])
        nodes[1]["image"] = "other.py"
        with self.assertRaisesRegex(bundles.BundleError, "node 1 differs"):
            bundles.check_definition(definition, nodes, edges, "w.yaml")

    def test_stored_output_must_match_its_record(self):
        crate = self.crate(ROUND, self.definition())
        with self.assertRaisesRegex(bundles.BundleError, "node 0 does not match its execution record"):
            bundles.collect_outputs(crate, [{"node_id": 0, "execution_id": "e0", "output": "{}"}])
        with self.assertRaisesRegex(bundles.BundleError, "Node 0 finished again"):
            bundles.collect_outputs(crate, [{"node_id": 0, "execution_id": "e7", "output": "{}"}])


@unittest.skipUnless(bundles and MOJO and URI, "requires Mojo and an empty, disposable Neo4j")
class TestLiveRuns(BundleTest):
    setUpClass = classmethod(recovery.TestWorkerRecovery.setUpClass.__func__)
    query = recovery.TestWorkerRecovery.query

    def setUp(self):
        super().setUp()
        self.addCleanup(lambda: self.query("MATCH (n) DETACH DELETE n"))
        self.env = {"NEO4J_URI": URI, "NEO4J_USER": self.user, "NEO4J_PASSWORD": self.password}
        self.enterContext(patch.dict(os.environ, self.env))

    def run_and_pack(self, name, workflow, *options, iterations=6):
        process = subprocess.run(
            [MOJO, "main.mojo", str(workflow), "--backend", "neo4j", "--iterations", str(iterations)],
            cwd=ROOT, capture_output=True, text=True, timeout=90,
        )
        self.assertEqual(process.returncode, 0, process.stdout + process.stderr)
        path = self.scratch / f"{name}.zip"
        code, out, err = self.command("pack", workflow, "--output", path, "--root", ROOT, *options)
        self.assertEqual(code, 0, err)
        return path, out

    def test_changed_sensor_is_traced_through_the_fusion_workflow(self):
        # Neo4j may start the sensors in any order. Without the hyperedge of the backup sensors, the fusion nodes
        # always read the primary ones.
        text = (ROOT / "workflows" / "multisource_fusion.yaml").read_text(encoding="utf-8")
        text, backup, _ = text.partition("  - id: 2\n    label: BACKUP_COHORT_FUSION\n")
        self.assertTrue(backup)
        workflow = self.scratch / "fusion.yaml"
        workflow.write_text(text, encoding="utf-8")
        first, _ = self.run_and_pack("first", workflow)
        self.assertEqual(self.command("verify", first)[0], 0)
        self.assertEqual(self.command("pack", workflow, "--output", first)[0], 2, "replaced a bundle without --force")

        changed = self.scratch / "changed.yaml"
        self.assertIn("anomaly: 1.4", text)
        changed.write_text(text.replace("anomaly: 1.4", "anomaly: 1.9"), encoding="utf-8")
        second, _ = self.run_and_pack("second", changed)
        code, out, _ = self.command("compare", first, second)
        self.assertEqual(code, 1)
        self.assertIn("First difference: Primary Radar Sensor (node 1, result 1)\n"
                      "   The workflow files set json_input of this node differently.\n", out)
        self.assertNotIn("Also differs on its own", out)

    def test_rounds_of_a_loop_match_and_the_unpacked_bundle_runs_again(self):
        workflow = ROOT / "workflows" / "carbon_aware_eo.yaml"
        first, out = self.run_and_pack("first", workflow, "--include", "main.mojo", iterations=12)
        self.assertNotIn("Note:", out)
        with zipfile.ZipFile(first) as archive:
            names = archive.namelist()
            archive.extractall(self.scratch / "unpacked")
        self.assertIn("scripts/agent_io.py", names)
        self.assertIn("main.mojo", names)
        run = bundles.Run(first)
        self.assertIn("Python", run.software)
        with patch.dict(os.environ, {"NEO4J_PASSWORD": ""}), contextlib.redirect_stdout(io.StringIO()) as traced:
            self.assertEqual(trace_data.main(["--node", "4", "--bundle", str(first)]), 0)
        self.assertIn("(node 4, run 2)", traced.getvalue())
        shutil.copytree(ROOT / "src", self.scratch / "unpacked" / "src")
        with patch(f"{__name__}.ROOT", self.scratch / "unpacked"):
            second, _ = self.run_and_pack("second", self.scratch / "unpacked" / "workflows" / workflow.name, iterations=12)
        code, out, _ = self.command("compare", first, second)
        self.assertEqual(code, 0, out)
        self.assertIn("12 result(s) are the same in both runs.", out)


if __name__ == "__main__":
    unittest.main()
