"""
Services with json_io read the JSON their producers wrote. The live tests need an empty, disposable
Neo4j in ARARAT_RECOVERY_TEST_URI, like those in test_neo4j_worker_recovery.py.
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

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
MOJO = shutil.which("mojo")
URI = os.getenv("ARARAT_RECOVERY_TEST_URI")

# Logs its name and the exact text it received, then runs the body, which may use data and out.
AGENT = """\
import json, os, sys
args = sys.argv[1:]
def value(flag):
    return args[args.index(flag) + 1] if flag in args else None
raw = open(value("--json-in"), encoding="utf-8", newline="").read() if "--json-in" in args else None
with open({log!r}, "a", encoding="utf-8") as f:
    f.write(json.dumps([{name!r}, raw]) + "\\n")
data, out = json.loads(raw) if raw else None, value("--json-out")
{body}
"""
# A stand-in for docker and singularity: runs the image as a script with the mount undone.
CONTAINER_CLI = """\
import os, sys
args = sys.argv[1:]
with open({log!r}, "a", encoding="utf-8") as f:
    f.write(" ".join(args) + "\\n")
mount = args[args.index("--mount" if "--mount" in args else "--bind") + 1]
host = mount.split("source=")[1].split(",")[0] if "source=" in mount else mount.split(":")[0]
image = next(i for i, a in enumerate(args) if a.endswith(".py"))
os.execv(sys.executable, [sys.executable] + [a.replace("/ararat-data", host) for a in args[image:]])
"""


@unittest.skipUnless(MOJO, "requires Mojo")
class JsonDataTest(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.scratch = Path(directory.name)
        self.log = self.scratch / "log"
        self.exchange_files = self.scratch / "tmp"
        self.exchange_files.mkdir()
        self.env = dict(os.environ, TMPDIR=str(self.exchange_files))

    def agent(self, node_id, name, body, **fields):
        script = self.scratch / f"{name}.py"
        script.write_text(AGENT.format(log=str(self.log), name=name, body=body), encoding="utf-8")
        return {"id": node_id, "name": name, "platform": "local", "image": str(script), "json_io": True, **fields}

    def writer(self, node_id, name, text, **fields):
        return self.agent(node_id, name, f"open(out, 'w', encoding='utf-8', newline='').write({text!r})", **fields)

    def run_mojo(self, *arguments):
        process = subprocess.run(
            [MOJO, *map(str, arguments)], cwd=ROOT, env=self.env, capture_output=True, text=True, timeout=90,
        )
        return process.returncode, process.stdout + process.stderr

    def run_workflow(self, nodes, edges, *arguments):
        path = self.scratch / "workflow.yaml"  # JSON is YAML as well.
        path.write_text(json.dumps({"nodes": nodes, "edges": edges}), encoding="utf-8")
        return self.run_mojo("main.mojo", path, *arguments)

    def received(self, name=None):
        """The inputs in run order: [name, text], or only the texts of one service."""
        rows = [json.loads(line) for line in self.log.read_text(encoding="utf-8").splitlines()]
        return rows if name is None else [text for row_name, text in rows if row_name == name]


COUNTER = "json.dump({'count': (data or {'count': 0})['count'] + 1}, open(out, 'w'))"


class TestMemoryBackend(JsonDataTest):
    def test_inputs_follow_the_hypergraph(self):
        text = ' {"b": 1.50, "a": "caf\u00e9"}\r\n'  # Must arrive unchanged, down to spaces and line ends.
        nodes = [
            self.writer(0, "source", text, json_input={"start": 1}),
            self.writer(1, "single", '{"from": 1}'),
            self.agent(2, "plain", "assert not args", json_io=False),
            self.agent(3, "bad", "sys.exit(1)"),
            self.agent(4, "joined", COUNTER.replace("data or", "None or"), join_mode="ANY"),
            self.agent(5, "loop", COUNTER),
        ]
        edges = [
            {"id": 1, "label": "ONE", "source": 0, "destinations": [1, 2]},
            {"id": 2, "label": "WORKING", "sources": [0, 1], "destinations": [4]},
            {"id": 3, "label": "FAILING", "sources": [3], "destinations": [4]},
            {"id": 4, "label": "SELF", "source": 5, "destinations": [5]},
        ]
        _, output = self.run_workflow(nodes, edges, "--iterations", 3)
        self.assertEqual(self.received("source"), ['{"start": 1}'] * 3, output)
        self.assertEqual(self.received("single"), [text] * 3)
        self.assertEqual(self.received("plain"), [None] * 3)
        # Several producers: one entry each under the node ID, without the one that failed.
        self.assertEqual([json.loads(raw) for raw in self.received("joined")],
                         [{"0": json.loads(text), "1": {"from": 1}}] * 3)
        self.assertEqual(self.received("loop"), [None, '{"count": 1}', '{"count": 2}'])
        self.assertEqual(list(self.exchange_files.iterdir()), [], "exchange files were left behind")

    def test_unusable_output_fails_the_node(self):
        cases = {
            "nothing": ("pass", "wrote no file to --json-out"),
            "broken": ("open(out, 'w').write('{')", "is not valid JSON"),
            "nan": ("open(out, 'w').write('[NaN]')", "is not valid JSON"),
            "latin1": ("open(out, 'wb').write(b'\"\\xe9\"')", "is not valid JSON"),
            "large": ("open(out, 'w').write('1' * 1048577)", "is larger than 1048576 bytes"),
            "link": ("os.symlink('/etc/hostname', out)", "Could not read the --json-out file"),
            "pipe": ("os.mkfifo(out)", "is not a regular file"),
        }
        nodes = [self.agent(i, name, body) for i, (name, (body, _)) in enumerate(cases.items())]
        cases["fields"] = ("", "does not match json_fields; 'b' is boolean instead of number; 'c' is missing")
        nodes.append(self.writer(len(nodes), "fields", '{"a": 1, "b": true}',
                                 json_fields={"a": "number", "b": "number", "c": "string"}))
        nodes.append(self.agent(len(nodes), "after", COUNTER))
        edges = [{"id": 1, "label": "DATA", "source": 0, "destinations": [len(cases)]}]
        code, output = self.run_workflow(nodes, edges, "--iterations", 1)
        self.assertNotEqual(code, 0)
        for i, (name, (_, message)) in enumerate(cases.items()):
            with self.subTest(case=name):
                section = output.split(f"attempts failed for {nodes[i]['image']}: ")[1].splitlines()[0]
                self.assertIn(message, section)
                self.assertEqual(len(self.received(name)), 3)  # the usual three attempts
        self.assertEqual(self.received("after"), [])

    def test_each_attempt_starts_clean(self):
        # The first attempt spoils its input and leaves an output, the second writes nothing.
        body = (
            f"n = len(open({str(self.log)!r}).readlines())\n"
            "if n == 1:\n    open(value('--json-in'), 'w').write('0'); open(out, 'w').write('1'); sys.exit(1)\n"
            "if n == 3:\n    open(out, 'w').write('3')"
        )
        code, output = self.run_workflow([self.agent(0, "flaky", body, json_input={"x": 1})], [], "--iterations", 1)
        self.assertEqual(code, 0, output)
        self.assertEqual(self.received("flaky"), ['{"x": 1}'] * 3)

    def test_containers_get_the_files_mounted(self):
        calls = self.scratch / "calls"
        for name in ("docker", "singularity"):
            cli = self.scratch / name
            cli.write_text(f"#!{sys.executable}\n" + CONTAINER_CLI.format(log=str(calls)), encoding="utf-8")
            cli.chmod(0o755)
        self.env["PATH"] = f"{self.scratch}{os.pathsep}{self.env['PATH']}"
        nodes = [self.agent(0, "first", COUNTER, platform="docker"), self.agent(1, "second", COUNTER, platform="singularity")]
        code, output = self.run_workflow(
            nodes, [{"id": 1, "label": "DATA", "source": 0, "destinations": [1]}], "--iterations", 1)
        self.assertEqual(code, 0, output)
        self.assertEqual(self.received(), [["first", None], ["second", '{"count": 1}']])
        docker, singularity = calls.read_text(encoding="utf-8").splitlines()
        self.assertRegex(docker, r"^run --name=ararat-\w+ --rm --mount type=bind,source=\S+/data,target=/ararat-data \S+first.py "
                                 r"--json-out /ararat-data/out.json$")
        self.assertRegex(singularity, r"^run --bind \S+/data:/ararat-data \S+second.py "
                                      r"--json-in /ararat-data/in.json --json-out /ararat-data/out.json$")

    def test_hot_swap_keeps_the_data_and_a_new_workflow_drops_it(self):
        first, second = (self.agent(i, name, COUNTER)["image"] for i, name in enumerate("ab"))
        code, output = self.run_mojo("-I", ROOT, ROOT / "tests" / "json_data_probe.mojo", first, second)
        self.assertEqual(code, 0, output)
        self.assertEqual(self.received(), [
            ["a", None], ["b", '{"count": 1}'],
            ["b", '{"count": 1}'], ["a", '{"count": 2}'],
            ["b", None], ["a", '{"count": 1}'],
        ])

    def test_parser_rejects_settings_that_cannot_work(self):
        node = {"id": 0, "name": "N", "platform": "local", "image": "x.py"}
        for fields, message in (
            ({"json_io": "yes"}, "field 'json_io' must be true or false"),
            ({"json_io": True, "platform": ""}, "sets 'json_io' but has no platform and image to run"),
            ({"json_input": {"a": 1}}, "sets 'json_input' without 'json_io: true'"),
            ({"json_fields": {"a": "number"}}, "sets 'json_fields' without 'json_io: true'"),
            ({"json_io": True, "json_fields": {"a": "float"}}, "JSON field 'a' has unknown type 'float'"),
            ({"json_io": True, "json_input": [1]}, "field 'json_input' must be a mapping"),
        ):
            with self.subTest(fields=fields):
                code, output = self.run_workflow([{**node, **fields}], [])
                self.assertNotEqual(code, 0)
                self.assertIn(message, output)

    def test_parser_warns_when_only_one_end_exchanges_json(self):
        nodes = [{"id": 0, "name": "A"}, self.agent(1, "b", COUNTER), self.agent(2, "c", COUNTER)]
        edges = [{"id": 1, "label": "AB", "source": 0, "destinations": [1]},
                 {"id": 2, "label": "BC", "source": 1, "destinations": [2]}]
        _, output = self.run_workflow(nodes, edges, "--iterations", 1)
        self.assertIn("Node 1 sets 'json_io' but receives no data: node(s) 0 before it do not set it", output)
        self.assertIn("-> Data: Node 2 reads the JSON output of node(s) 1", output)

    def test_bundled_calibration_loop_settles(self):
        code, output = self.run_mojo("main.mojo", "workflows/carbon_aware_eo.yaml", "--iterations", 2)
        self.assertEqual(code, 0, output)
        self.assertEqual([word for word in ("ADJUSTING", "CALIBRATED") if output.count(f'"feedback_status": "{word}"') == 1],
                         ["ADJUSTING", "CALIBRATED"])
        self.assertLess(output.index("ADJUSTING"), output.index("CALIBRATED"))


@unittest.skipUnless(URI, "requires an empty, disposable Neo4j")
class TestNeo4jBackend(JsonDataTest):
    @classmethod
    def setUpClass(cls):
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

    def crate(self):
        from scripts.northbound_api import get_provenance_neo4j

        return {entity["@id"]: entity for entity in get_provenance_neo4j(self.driver)["@graph"]}

    def test_data_survives_a_resume_and_a_lost_worker_and_is_traced(self):
        from scripts import trace_data
        from scripts.northbound_api import get_json_output_neo4j

        nodes = [self.agent(0, "a", COUNTER), self.agent(1, "b", COUNTER, retry_on_worker_loss=True)]
        edges = [{"id": 1, "label": "AB", "source": 0, "destinations": [1]},
                 {"id": 2, "label": "BA", "source": 1, "destinations": [0]}]
        code, output = self.run_workflow(nodes, edges, "--backend", "neo4j", "--iterations", 1)
        self.assertEqual(code, 0, output)
        # Another worker claims b and disappears.
        env = {**self.env, "ARARAT_RECOVERY_TEST_USER": self.auth[0]}
        subprocess.run([MOJO, "-I", ".", "tests/worker_lease_probe.mojo", "claim", "20000", "lost"],
                       cwd=ROOT, env=env, check=True, capture_output=True, timeout=90)
        self.query("MATCH (n:ServiceNode {id: 1}) SET n.claim_expires_ms = 0")
        code, output = self.run_mojo("main.mojo", "--resume", "--iterations", 2)
        self.assertEqual(code, 0, output)
        self.assertEqual(self.received(), [["a", None], ["b", '{"count": 1}'], ["a", '{"count": 2}']])

        graph = self.crate()
        self.assertEqual(
            [([o["@id"] for o in e.get("object", [])], e.get("ararat:failureReason"))
             for key, e in graph.items() if key.startswith("#exec-")],
            [([], None), (["#json-0-0"], "worker_lost"), (["#json-0-0"], None), (["#json-2-1"], None)],
        )
        stored, _ = get_json_output_neo4j(self.driver, 0)
        self.assertEqual(stored, '{"count": 3}')
        self.assertEqual(graph["#json-3-0"]["sha256"], hashlib.sha256(stored.encode()).hexdigest())

        def trace(*arguments):
            printed = io.StringIO()
            with patch.dict(os.environ, self.env), contextlib.redirect_stdout(printed):
                return trace_data.main(["--node", "0", *arguments]), printed.getvalue()

        code, text = trace("--verify")
        self.assertEqual(code, 0, text)
        self.assertEqual([line.split(":")[0].strip() for line in text.splitlines()[:3]],
                         ["a (node 0, run 2)", "<- b (node 1, run 2)", "<- a (node 0, run 1)"])
        # The workflow was started without --place, so the records have no host, but the active policy.
        code, text = trace("--format", "json")
        self.assertEqual(code, 0, text)
        self.assertEqual([(e["host"], e["policy"]) for e in json.loads(text)["executions"]], [(None, "LATENCY_FIRST")] * 3)
        self.query("MATCH (n:ServiceNode {id: 0}) SET n.json_output = '{}'")
        code, text = trace("--verify")
        self.assertEqual(code, 1)
        self.assertIn("Node 0: stored output does NOT match", text)

    def test_hot_swap_delivers_a_finished_output_and_bad_json_is_reported(self):
        from scripts.northbound_api import apply_hotswap_neo4j

        nodes = [self.writer(0, "a", "[1]"), self.agent(1, "b", "pass"), self.agent(2, "c", COUNTER)]
        edges = [{"id": 1, "label": "CHAIN", "source": 1, "destinations": [2]},
                 {"id": 2, "label": "FIRST", "source": 0, "destinations": [1]}]
        code, output = self.run_workflow(nodes, edges, "--backend", "neo4j", "--iterations", 1)
        self.assertEqual(code, 0, output)
        apply_hotswap_neo4j(self.driver, [{"id": 3, "label": "DIRECT", "source": 0, "destinations": [1]},
                                          {"id": 4, "label": "NEXT", "source": 1, "destinations": [2]}])
        code, output = self.run_mojo("main.mojo", "--resume", "--iterations", 3)
        self.assertNotEqual(code, 0)
        self.assertEqual(self.received(), [["a", None]] + [["b", "[1]"]] * 3)
        self.assertIn("Node 1 (b) failed: The service wrote no file to --json-out", output)
        action = self.crate()["#exec-1-1"]
        self.assertEqual(action["ararat:failureReason"], "invalid_json")
        self.assertIn("did not write the expected JSON", action["error"])
        self.assertNotIn("result", action)


if __name__ == "__main__":
    unittest.main()
