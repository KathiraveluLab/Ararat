import json
import queue
import shutil
import subprocess
import tempfile
import threading
import unittest
from pathlib import Path

try:
    import yaml
except ImportError:
    yaml = None


ROOT = Path(__file__).resolve().parents[1]
MOJO = shutil.which("mojo")
MIN_ID = -(2 ** 63)
MAX_ID = 2 ** 63 - 1


def workflow():
    return {
        "nodes": [{"id": 0, "name": "Producer"}, {"id": 1, "name": "Consumer"}],
        "edges": [{"id": 7, "label": "DATA", "source": 0, "destinations": [1]}],
    }


@unittest.skipUnless(yaml and MOJO, "requires Mojo and PyYAML")
class TestWorkflowYAML(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        directory = tempfile.TemporaryDirectory()
        cls.addClassCleanup(directory.cleanup)
        cls.path = Path(directory.name) / "workflow.yaml"
        cls.probe = subprocess.Popen(
            [
                MOJO, "-I", str(ROOT),
                str(ROOT / "tests" / "fixtures" / "inspect_workflow_yaml.mojo"),
            ],
            cwd=ROOT, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT, text=True,
        )
        cls.addClassCleanup(cls.stop_probe)
        cls.output = queue.Queue()
        cls.reader = threading.Thread(target=cls.read_output, daemon=True)
        cls.reader.start()

    @classmethod
    def read_output(cls):
        for line in cls.probe.stdout:
            cls.output.put(line)
        cls.output.put(None)

    @classmethod
    def stop_probe(cls):
        cls.probe.stdin.close()
        try:
            cls.probe.wait(timeout=5)
        except subprocess.TimeoutExpired:
            cls.probe.kill()
            cls.probe.wait()
        cls.reader.join(timeout=5)
        cls.probe.stdout.close()

    def run_probe(self, mode, path):
        command = json.dumps([mode, str(path)])
        self.probe.stdin.write(command + "\n")
        self.probe.stdin.flush()
        lines = []
        while True:
            try:
                line = self.output.get(timeout=60)
            except queue.Empty:
                self.fail("Mojo parser did not reply:\n" + "".join(lines))
            if line is None:
                self.fail("Mojo parser exited before replying:\n" + "".join(lines))
            if line.startswith("RESULT|"):
                status = int(line.split("|")[1])
                return subprocess.CompletedProcess(command, status, "".join(lines), "")
            lines.append(line)

    def load(self, definition, mode="workflow"):
        self.path.write_text(yaml.safe_dump(definition), encoding="utf-8")
        return self.run_probe(mode, self.path)

    def assert_rejected(self, result, message):
        output = result.stdout + result.stderr
        self.assertNotEqual(result.returncode, 0, msg=output)
        self.assertIn("[Parser Error]", output)
        self.assertIn(message, output)

    def assert_loaded(self, result, *expected):
        self.assertEqual(result.returncode, 0, msg=result.stdout + result.stderr)
        for line in expected:
            self.assertIn(line, result.stdout.splitlines())

    def test_invalid_document_shapes_are_reported_by_every_loader(self):
        for mode in ("nodes", "edges", "policy", "workflow"):
            for content in ("", "null", "42", "- nodes\n- edges\n"):
                with self.subTest(mode=mode, content=content):
                    self.path.write_text(content, encoding="utf-8")
                    self.assert_rejected(
                        self.run_probe(mode, self.path), "expected a mapping",
                    )

    def test_malformed_yaml_reports_the_file_and_error(self):
        self.path.write_text("nodes: [\nedges: []\n", encoding="utf-8")
        result = self.run_probe("workflow", self.path)
        self.assert_rejected(result, f"Invalid YAML in {self.path}")
        self.assertIn("line", result.stdout + result.stderr)

    def test_missing_file_reports_its_path(self):
        missing = self.path.with_name("missing.yaml")
        self.assert_rejected(self.run_probe("edges", missing), f"Workflow file not found: {missing}")

    def test_required_sections_must_be_lists(self):
        for section in ("nodes", "edges"):
            for value in (None, {}, "invalid"):
                with self.subTest(section=section, value=value):
                    definition = workflow()
                    definition[section] = value
                    message = (
                        f"Missing required '{section}' section" if value is None
                        else f"'{section}' section must be a list"
                    )
                    self.assert_rejected(self.load(definition), message)

    def test_non_mapping_items_have_indexed_errors(self):
        for section, kind in (("nodes", "Node"), ("edges", "Hyperedge")):
            for entry in (None, 1, ["id", "name"], "id"):
                with self.subTest(section=section, entry=entry):
                    definition = workflow()
                    definition[section].append(entry)
                    index = len(definition[section]) - 1
                    self.assert_rejected(self.load(definition), f"{kind} at index {index} must be a mapping")

    def test_required_fields_have_individual_errors(self):
        for section, index, kind, fields in (
            ("nodes", 1, "Node", ("id", "name")),
            ("edges", 0, "Hyperedge", ("id", "label", "destinations")),
        ):
            for field in fields:
                with self.subTest(section=section, field=field):
                    definition = workflow()
                    del definition[section][index][field]
                    self.assert_rejected(
                        self.load(definition), f"{kind} at index {index} is missing required field '{field}'",
                    )

    def test_text_fields_do_not_coerce_non_strings(self):
        for section, fields in (
            ("nodes", ("name", "platform", "image", "join_mode")),
            ("edges", ("label",)),
        ):
            for field in fields:
                for value in (None, True, 4, ["invalid"]):
                    with self.subTest(section=section, field=field, value=value):
                        definition = workflow()
                        definition[section][0][field] = value
                        self.assert_rejected(self.load(definition), f"field '{field}' must be a string")

    def test_id_fields_reject_non_integer_values(self):
        for value in (True, 1.0, "1.0", None, {"id": 1}):
            for section in ("nodes", "edges"):
                with self.subTest(section=section, value=value):
                    definition = workflow()
                    definition[section][0]["id"] = value
                    self.assert_rejected(self.load(definition), "field 'id' must be")

    def test_out_of_range_ids_cannot_wrap_to_a_different_node(self):
        for invalid, wrapped in ((MAX_ID + 1, MIN_ID), (MIN_ID - 1, MAX_ID)):
            for value in (invalid, str(invalid)):
                with self.subTest(value=value):
                    definition = workflow()
                    definition["nodes"][0]["id"] = wrapped
                    definition["edges"][0]["source"] = value
                    self.assert_rejected(self.load(definition), "field 'source' must be a signed 64-bit integer")
                    definition["edges"][0]["source"] = wrapped
                    definition["edges"][0]["destinations"] = [value]
                    self.assert_rejected(self.load(definition), "field 'destinations'[0] must be a signed 64-bit integer")
                    definition["edges"][0]["destinations"] = [1]
                    for section in ("nodes", "edges"):
                        with self.subTest(section=section):
                            definition[section][0]["id"] = value
                            self.assert_rejected(self.load(definition), "field 'id' must be a signed 64-bit integer")
                            definition[section][0]["id"] = wrapped if section == "nodes" else 7

    def test_duplicate_ids_are_checked_after_normalizing_quoted_ids(self):
        definition = workflow()
        definition["nodes"].append({"id": "0", "name": "Duplicate"})
        self.assert_rejected(self.load(definition), "Duplicate Node ID found: 0")

        definition = workflow()
        definition["edges"].append(dict(definition["edges"][0], id="7"))
        self.assert_rejected(self.load(definition), "Duplicate Hyperedge ID found: 7")

    def test_source_and_destination_lists_are_validated(self):
        for field in ("sources", "destinations"):
            for value in ([], {"id": 0}, "0"):
                with self.subTest(field=field, value=value):
                    definition = workflow()
                    definition["edges"][0][field] = value
                    self.assert_rejected(self.load(definition), f"field '{field}' must be a non-empty list of node IDs")
            for value in ([0, False], [0, "0"], [0, MAX_ID + 1]):
                with self.subTest(field=field, value=value):
                    definition = workflow()
                    definition["edges"][0][field] = value
                    expected = f"field '{field}' contains duplicate node ID" if value[1] == "0" else f"field '{field}'[1] must be"
                    self.assert_rejected(self.load(definition), expected)

    def test_source_is_required_and_cannot_be_boolean(self):
        definition = workflow()
        definition["edges"][0]["source"] = None
        self.assert_rejected(self.load(definition), "must provide 'source' or 'sources'")
        definition["edges"][0]["source"] = False
        self.assert_rejected(self.load(definition), "field 'source' must be a numeric integer")

    def test_edge_only_files_allow_endpoints_from_the_running_graph(self):
        edge = {"id": 7, "label": "DATA", "sources": [10, 20], "destinations": [30]}
        self.assert_loaded(self.load({"edges": [edge]}, "edges"), "EDGE|7|DATA|10,20|30|True|auto")
        self.assert_rejected(self.load({"edges": [edge]}), "Missing required 'nodes' section")

    def test_edge_loader_checks_declared_node_ids_in_partial_documents(self):
        edge = workflow()["edges"][0]
        definition = {"nodes": [{"id": "0"}, {"id": 1}], "edges": [edge]}
        self.assert_loaded(self.load(definition, "edges"), "EDGE|7|DATA|0|1|True|auto")
        self.assert_rejected(self.load(definition), "missing required field 'name'")

        for nodes, message in (
            ({}, "'nodes' section must be a list"),
            ([{"id": 0}, {}], "Node at index 1 is missing required field 'id'"),
            ([{"id": 0}, {"id": "0"}], "Duplicate Node ID found: 0"),
            ([{"id": 1}], "references unknown source node ID: 0"),
            ([{"id": 0}], "references unknown destination node ID: 1"),
        ):
            with self.subTest(nodes=nodes):
                definition["nodes"] = nodes
                self.assert_rejected(self.load(definition, "edges"), message)

    def test_service_limits_are_validated(self):
        seconds = "must be a number of seconds from 0.001 to 2592000 (30 days)"
        attempts = "must be an integer from 1 to 1000"
        service = {"platform": "local", "image": "service.py"}
        for field, values, message in (
            ("timeout_seconds", (0, -1, "5", True, [1], 2592001, float("inf"), float("nan"), 0.0001), seconds),
            ("retry_delay_seconds", (0, -1, "5", False, 2592001), seconds),
            ("max_attempts", (0, -1, 1.5, "3", True, 1001, 10 ** 30), attempts),
        ):
            for value in values:
                with self.subTest(field=field, value=value):
                    data = workflow()
                    data["nodes"][1].update(service, **{field: value})
                    self.assert_rejected(self.load(data), f"Node at index 1 field '{field}' {message}")
            with self.subTest(field=field, missing="image"):
                data = workflow()
                data["nodes"][1][field] = 2
                self.assert_rejected(self.load(data), f"sets '{field}' but has no platform and image to run")
        data = workflow()
        data["nodes"][1].update(service, max_attempts=1, retry_delay_seconds=5)
        self.assert_rejected(self.load(data), "sets 'retry_delay_seconds', but 'max_attempts: 1' allows no retry")

    def test_service_defaults_apply_unless_a_node_sets_its_own(self):
        service = {"platform": "local", "image": "service.py"}
        data = workflow()
        data["service_defaults"] = {"timeout_seconds": 60, "max_attempts": 5, "retry_delay_seconds": 2.5}
        data["nodes"] = [
            {"id": 0, "name": "Plain", **service},
            {"id": 1, "name": "Slow", **service, "timeout_seconds": 600},
            {"id": 2, "name": "Once", **service, "max_attempts": 1},
            {"id": 3, "name": "Lifted", **service, "timeout_seconds": None, "max_attempts": None, "retry_delay_seconds": None},
        ]
        self.assert_loaded(
            self.load(data), "LIMITS|0|60000|5|2500", "LIMITS|1|600000|5|2500", "LIMITS|2|60000|1|0", "LIMITS|3|0|3|0",
        )
        data["service_defaults"] = None
        self.assert_loaded(self.load(data), "LIMITS|0|0|3|0")

    def test_service_defaults_are_validated(self):
        for defaults, message in (
            ([5], "Field 'service_defaults' must be a mapping"),
            ({"timeout": 5}, "Field 'service_defaults' has an unknown key 'timeout'"),
            ({"timeout_seconds": 0}, "Field 'service_defaults' field 'timeout_seconds' must be a number of seconds"),
            ({"max_attempts": 1, "retry_delay_seconds": 5}, "'max_attempts: 1' allows no retry"),
        ):
            with self.subTest(defaults=defaults):
                self.assert_rejected(self.load({**workflow(), "service_defaults": defaults}), message)
        # The default allows one attempt, so a node cannot ask for a delay before the second.
        data = {**workflow(), "service_defaults": {"max_attempts": 1}}
        data["nodes"][0].update(platform="local", image="service.py", retry_delay_seconds=5)
        self.assert_rejected(self.load(data), "Node at index 0 sets 'retry_delay_seconds', but 'max_attempts: 1'")

    def test_feedback_preserves_boolean_and_automatic_modes(self):
        for value, expected in ((None, "auto"), (True, "True"), (False, "False")):
            with self.subTest(value=value):
                definition = workflow()
                definition["edges"][0]["is_feedback"] = value
                self.assert_loaded(self.load(definition), f"EDGE|7|DATA|0|1|True|{expected}")
        for value in (0, "false", []):
            with self.subTest(value=value):
                definition = workflow()
                definition["edges"][0]["is_feedback"] = value
                self.assert_rejected(self.load(definition), "field 'is_feedback' must be true or false")

    def test_supported_values_and_legacy_quoted_ids_keep_their_meaning(self):
        definition = {
            "nodes": [
                {"id": str(MIN_ID), "name": "Producer", "join_mode": "any"},
                {"id": 1, "name": "Consumer", "platform": "local", "image": "helper.py"},
                {"id": MAX_ID, "name": "Archive", "platform": "apptainer"},
            ],
            "edges": [{
                "id": "7", "label": "GROUP", "sources": [str(MIN_ID), 1],
                "destinations": [str(MAX_ID)], "is_blocking": False,
            }],
            "placement_policy": "CARBON_AWARE",
        }
        self.assert_loaded(
            self.load(definition),
            f"NODE|{MIN_ID}|Producer|||ANY", "NODE|1|Consumer|local|helper.py|ALL",
            f"NODE|{MAX_ID}|Archive|apptainer||ALL", f"EDGE|7|GROUP|{MIN_ID},1|{MAX_ID}|False|auto",
            "POLICY|CARBON_AWARE",
        )

    def test_resource_needs_are_read_and_default_when_omitted(self):
        definition = workflow()
        definition["nodes"][0].update(cpu=2.5, memory=512, bandwidth=0)
        self.assert_loaded(self.load(definition), "NEEDS|0|2.5|512.0|0.0", "NEEDS|1|15.0|128.0|100.0")
        for field in ("cpu", "memory", "bandwidth"):
            for value in (-1, True, "4", None, [1], float("nan"), float("inf"), 10 ** 400):
                with self.subTest(field=field, value=str(value)[:10]):
                    definition = workflow()
                    definition["nodes"][1][field] = value
                    self.assert_rejected(
                        self.load(definition), f"Node at index 1 field '{field}' must be a non-negative, finite number",
                    )

    def test_policy_loader_accepts_only_supported_names_and_preserves_defaults(self):
        for mode in ("policy", "workflow"):
            self.assert_loaded(self.load(workflow(), mode), "POLICY|LATENCY_FIRST")
            for value, message in (
                (False, "Field 'placement_policy' must be a string"),
                ("UNKNOWN", "Unsupported placement_policy: UNKNOWN"),
            ):
                with self.subTest(mode=mode, value=value):
                    definition = workflow()
                    definition["placement_policy"] = value
                    self.assert_rejected(self.load(definition, mode), message)

    def test_shipped_workflows_load_as_full_graphs_and_edge_updates(self):
        for path in sorted((ROOT / "workflows").glob("[!.]*.yaml")):
            for mode in ("workflow", "edges"):
                with self.subTest(path=path.name, mode=mode):
                    result = self.run_probe(mode, path)
                    self.assertEqual(result.returncode, 0, msg=result.stdout + result.stderr)
                    self.assertIn("EDGE|", result.stdout)


if __name__ == "__main__":
    unittest.main()
