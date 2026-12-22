#!/usr/bin/env python3
"""
Checks the RO-Crate built for GET /provenance and scripts/export_rocrate.py against the
requirements of RO-Crate 1.1 (https://w3id.org/ro/crate/1.1).
"""

import glob
import os
import sys
import unittest
from unittest.mock import MagicMock

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from scripts.northbound_api import build_rocrate_provenance, get_provenance_neo4j  # noqa: E402

try:
    import yaml  # noqa: F401
    HAS_YAML = True
except ImportError:
    HAS_YAML = False

RO_CRATE_1_1 = "https://w3id.org/ro/crate/1.1"
PROCESS_RUN = "https://w3id.org/ro/wfrun/process/0.5"
WORKFLOW_RUN = "https://w3id.org/ro/wfrun/workflow/0.5"
PROVENANCE_RUN = "https://w3id.org/ro/wfrun/provenance/0.5"
WORKFLOW_RO_CRATE = "https://w3id.org/workflowhub/workflow-ro-crate/1.0"

NODES = [
    {"id": 0, "name": "Sensor", "platform": "local", "image": "scripts/multisource_agents/sensor.py"},
    {"id": 1, "name": "Fusion", "platform": "local", "image": "scripts/multisource_agents/fusion_alert.py"},
    {"id": 2, "name": "Logger", "platform": "docker", "image": "example/logger:latest"},
]
EDGES = [
    {"id": 1, "label": "READINGS", "sources": [0], "destinations": [1]},
    {"id": 2, "label": "FEEDBACK", "sources": [1], "destinations": [0]},
]


def _record(node, status, ts, worker="worker-0", policy="LATENCY_FIRST"):
    return {
        "node_id": node["id"], "node_name": node["name"], "worker_id": worker, "status": status,
        "timestamp_utc": ts, "output_sha256": "ab" * 32, "output_bytes": 42,
        "platform": node["platform"], "image": node["image"], "policy": policy,
    }


# Node 0 runs twice (the feedback loop), node 1 once, node 2 never.
RECORDS = [
    _record(NODES[0], "COMPLETED", "2026-12-01T10:00:01+00:00"),
    _record(NODES[1], "COMPLETED", "2026-12-01T10:00:02+00:00", worker="worker-1"),
    _record(NODES[0], "COMPLETED", "2026-12-01T10:00:03+00:00", policy="CARBON_AWARE"),
]


def crate_with_runs(records=RECORDS):
    return build_rocrate_provenance(NODES, EDGES, records, {"policy": "LATENCY_FIRST"}, workflow_name="Fusion")


def crate_without_runs():
    return build_rocrate_provenance(NODES, EDGES, [], {"policy": "LATENCY_FIRST"}, workflow_name="Fusion")


def by_id(crate):
    return {e["@id"]: e for e in crate["@graph"]}


def ref_ids(value):
    """Returns the @id values of a reference or a list of references."""
    refs = value if isinstance(value, list) else [value]
    return [r["@id"] for r in refs]


def types(entity):
    t = entity.get("@type", [])
    return t if isinstance(t, list) else [t]


def references(value):
    """Yields every {"@id": ...} reference nested in an entity's property values."""
    if isinstance(value, dict):
        if set(value) == {"@id"}:
            yield value["@id"]
        else:
            for v in value.values():
                yield from references(v)
    elif isinstance(value, list):
        for v in value:
            yield from references(v)


def export_crates():
    """Offline crates for every workflow in workflows/, as scripts/export_rocrate.py builds them."""
    from scripts.export_rocrate import export_from_yaml

    paths = sorted(glob.glob(os.path.join(os.path.dirname(__file__), "..", "workflows", "*.yaml")))
    return {os.path.basename(p): export_from_yaml(p) for p in paths}


class TestRootDataEntity(unittest.TestCase):
    def test_root_has_required_properties(self):
        # RO-Crate 1.1: the Root Data Entity MUST have name, description, datePublished and license.
        for crate in (crate_with_runs(), crate_without_runs()):
            root = by_id(crate)["./"]
            for prop in ("name", "description", "datePublished", "license"):
                with self.subTest(prop=prop, runs=bool(root.get("mentions"))):
                    self.assertTrue(root.get(prop), f"root is missing '{prop}'")

    def test_license_is_a_contextual_entity(self):
        # The license SHOULD link to a contextual entity with a name.
        graph = by_id(crate_with_runs())
        license_entity = graph[graph["./"]["license"]["@id"]]
        self.assertEqual(license_entity["@type"], "CreativeWork")
        self.assertTrue(license_entity["name"])

    def test_description_says_what_the_crate_holds(self):
        self.assertIn("3 node executions", by_id(crate_with_runs())["./"]["description"])
        self.assertIn("3 nodes and 2 hyperedges", by_id(crate_without_runs())["./"]["description"])


class TestProfilesAndReferences(unittest.TestCase):
    def assert_references_resolve(self, crate):
        graph = by_id(crate)
        for entity in crate["@graph"]:
            for key, value in entity.items():
                if entity["@id"] == "ro-crate-metadata.json" and key == "conformsTo":
                    continue  # the specifications the metadata file follows, not entities of the crate
                for ref in references(value):
                    with self.subTest(entity=entity["@id"], property=key):
                        self.assertTrue(ref in graph, f"{entity['@id']} -> {key} -> {ref} is not in the crate")

    def test_every_reference_resolves(self):
        for crate in (crate_with_runs(), crate_without_runs()):
            self.assert_references_resolve(crate)

    def test_run_profiles_only_when_there_are_runs(self):
        root = by_id(crate_with_runs())["./"]
        self.assertEqual(set(ref_ids(root["conformsTo"])),
                         {PROCESS_RUN, WORKFLOW_RUN, PROVENANCE_RUN, WORKFLOW_RO_CRATE})
        # Without an execution record there is no run to describe, only the workflow.
        root = by_id(crate_without_runs())["./"]
        self.assertEqual(ref_ids(root["conformsTo"]), [WORKFLOW_RO_CRATE])

    def test_profiles_are_creative_works(self):
        graph = by_id(crate_with_runs())
        for profile in ref_ids(graph["./"]["conformsTo"]):
            with self.subTest(profile=profile):
                self.assertEqual(graph[profile]["@type"], "CreativeWork")
                self.assertTrue(graph[profile]["name"])
                self.assertTrue(graph[profile]["version"])

    def test_metadata_descriptor(self):
        for crate in (crate_with_runs(), crate_without_runs()):
            desc = by_id(crate)["ro-crate-metadata.json"]
            self.assertEqual(desc["about"], {"@id": "./"})
            self.assertEqual(ref_ids(desc["conformsTo"]), [RO_CRATE_1_1, WORKFLOW_RO_CRATE])

    def test_main_workflow(self):
        # Workflow RO-Crate 1.0: the mainEntity is a File, SoftwareSourceCode and ComputationalWorkflow
        # whose programmingLanguage is a ComputerLanguage entity.
        for crate in (crate_with_runs(), crate_without_runs()):
            graph = by_id(crate)
            workflow = graph[graph["./"]["mainEntity"]["@id"]]
            self.assertTrue({"File", "SoftwareSourceCode", "ComputationalWorkflow"} <= set(types(workflow)))
            language = graph[workflow["programmingLanguage"]["@id"]]
            self.assertEqual(language["@type"], "ComputerLanguage")
            self.assertTrue(language["name"])

    def test_crate_without_runs_has_no_actions(self):
        graph = by_id(crate_without_runs())
        self.assertEqual(graph["./"]["mentions"], [])
        self.assertFalse([e for e in graph.values() if any(t.endswith("Action") for t in types(e))])

    @unittest.skipUnless(HAS_YAML, "pyyaml not installed in host Python")
    def test_offline_exports(self):
        crates = export_crates()
        self.assertGreater(len(crates), 0)
        for name, crate in crates.items():
            with self.subTest(workflow=name):
                root = by_id(crate)["./"]
                self.assertEqual(ref_ids(root["conformsTo"]), [WORKFLOW_RO_CRATE])
                self.assertTrue(root["description"] and root["license"])
                self.assert_references_resolve(crate)


class TestRunProvenance(unittest.TestCase):
    """Provenance Run Crate 0.5 (https://w3id.org/ro/wfrun/provenance/0.5) for crates with runs."""

    def setUp(self):
        self.crate = crate_with_runs()
        self.graph = by_id(self.crate)
        self.workflow = self.graph["#workflow-ararat"]

    def of_type(self, type_name):
        return [e for e in self.crate["@graph"] if type_name in types(e)]

    def executions(self):
        """The CreateActions of single nodes, in record order."""
        execs = [a for a in self.of_type("CreateAction") if a["instrument"]["@id"] != "#workflow-ararat"]
        self.assertEqual(len(execs), len(RECORDS))
        return execs

    def test_one_action_for_the_whole_run(self):
        # Workflow Run Crate: a CreateAction MUST have the main workflow as instrument.
        runs = [a for a in self.of_type("CreateAction") if a["instrument"]["@id"] == "#workflow-ararat"]
        self.assertEqual(len(runs), 1)
        self.assertEqual(runs[0]["actionStatus"], "http://schema.org/CompletedActionStatus")
        self.assertEqual(runs[0]["endTime"], "2026-12-01T10:00:03+00:00")
        self.assertIn(runs[0]["@id"], ref_ids(self.graph["./"]["mentions"]))

    def test_each_execution_is_an_action_of_its_node(self):
        # Process Run Crate: the action's instrument is the tool that ran, not the whole workflow.
        execs = self.executions()
        self.assertEqual([a["instrument"]["@id"] for a in execs], ["#node-0", "#node-1", "#node-0"])
        self.assertEqual(self.graph["#node-0"]["@type"], "SoftwareApplication")
        self.assertEqual(self.graph["#node-1"]["name"], "Fusion")
        self.assertEqual(self.graph["#node-0"]["ararat:image"], "scripts/multisource_agents/sensor.py")
        self.assertEqual(execs[1]["agent"], {"@id": "#agent-worker-1"})
        mentioned = ref_ids(self.graph["./"]["mentions"])
        for action in execs:
            self.assertIn(action["@id"], mentioned)

    def test_record_time_is_the_end_of_the_execution(self):
        # The orchestrator writes timestamp_utc after the node finishes, so it is not a start time.
        for action, record in zip(self.executions(), RECORDS):
            self.assertEqual(action["endTime"], record["timestamp_utc"])
            self.assertNotIn("startTime", action)

    def test_policy_stays_with_each_execution(self):
        self.assertEqual([a["prov:used"]["policy"] for a in self.executions()],
                         ["LATENCY_FIRST", "LATENCY_FIRST", "CARBON_AWARE"])

    def test_outputs_are_entities(self):
        for action in self.executions():
            output = self.graph[action["result"]["@id"]]
            self.assertEqual(output["@type"], "CreativeWork")
            self.assertEqual((output["sha256"], output["contentSize"]), ("ab" * 32, 42))
            self.assertEqual(output["encodingFormat"], "application/json")

    def test_workflow_lists_the_executed_tools_and_their_steps(self):
        # Provenance Run Crate: tools in hasPart MUST be the instrument of an action, so a node
        # that never ran (node 2 here) is not listed. A workflow with steps MUST be a HowTo.
        self.assertEqual(ref_ids(self.workflow["hasPart"]), ["#node-0", "#node-1"])
        self.assertIn("HowTo", types(self.workflow))
        steps = [self.graph[s] for s in ref_ids(self.workflow["step"])]
        self.assertEqual([s["@type"] for s in steps], ["HowToStep", "HowToStep"])
        self.assertEqual([s["workExample"]["@id"] for s in steps], ["#node-0", "#node-1"])
        self.assertEqual([s["position"] for s in steps], [0, 1])
        self.assertEqual(self.workflow["ararat:nodeCount"], 3)

    def test_control_action_per_execution(self):
        controls = self.of_type("ControlAction")
        execs = self.executions()
        self.assertEqual([c["object"]["@id"] for c in controls], [a["@id"] for a in execs])
        self.assertEqual([c["instrument"]["@id"] for c in controls], ["#step-0", "#step-1", "#step-0"])

    def test_organize_action_ties_engine_steps_and_run(self):
        organize = self.of_type("OrganizeAction")
        self.assertEqual(len(organize), 1)
        engine = self.graph[organize[0]["instrument"]["@id"]]
        self.assertEqual(engine["@type"], "SoftwareApplication")
        self.assertEqual(ref_ids(organize[0]["object"]), [c["@id"] for c in self.of_type("ControlAction")])
        run = self.graph[organize[0]["result"]["@id"]]
        self.assertEqual(run["instrument"], {"@id": "#workflow-ararat"})

    def test_running_node_keeps_aggregate_run_active(self):
        nodes = [dict(NODES[0], status="COMPLETED"), dict(NODES[1], status="RUNNING")]
        crate = build_rocrate_provenance(
            nodes, EDGES[:1], [RECORDS[0]], {"policy": "LATENCY_FIRST"}, workflow_name="Fusion"
        )
        graph = by_id(crate)
        active = "http://schema.org/ActiveActionStatus"
        completed = "http://schema.org/CompletedActionStatus"

        self.assertEqual(graph["#run"]["actionStatus"], active)
        self.assertNotIn("endTime", graph["#run"])
        self.assertEqual(graph["#organize"]["actionStatus"], active)
        self.assertNotIn("endTime", graph["#organize"])
        # The finished node action still describes its own completion.
        self.assertEqual(graph["#exec-0-0"]["actionStatus"], completed)
        self.assertIn("endTime", graph["#exec-0-0"])

    def test_running_node_takes_precedence_over_prior_failure(self):
        nodes = [dict(NODES[0], status="FAILED"), dict(NODES[1], status="RUNNING")]
        failed_record = _record(NODES[0], "FAILED", "2026-12-01T10:00:01+00:00")
        crate = build_rocrate_provenance(
            nodes, EDGES[:1], [failed_record], {"policy": "LATENCY_FIRST"}, workflow_name="Fusion"
        )
        graph = by_id(crate)

        self.assertEqual(graph["#run"]["actionStatus"], "http://schema.org/ActiveActionStatus")
        self.assertNotIn("endTime", graph["#run"])
        self.assertEqual(graph["#organize"]["actionStatus"], "http://schema.org/ActiveActionStatus")
        self.assertNotIn("endTime", graph["#organize"])
        self.assertEqual(graph["#exec-0-0"]["actionStatus"], "http://schema.org/FailedActionStatus")
        self.assertIn("endTime", graph["#exec-0-0"])

    def test_ready_pending_node_keeps_aggregate_run_active(self):
        nodes = [dict(NODES[0], status="COMPLETED"), dict(NODES[1], status="PENDING")]
        crate = build_rocrate_provenance(
            nodes, EDGES[:1], [RECORDS[0]], {"policy": "LATENCY_FIRST"}, workflow_name="Fusion"
        )
        graph = by_id(crate)
        active = "http://schema.org/ActiveActionStatus"

        self.assertEqual(graph["#run"]["actionStatus"], active)
        self.assertNotIn("endTime", graph["#run"])
        self.assertEqual(graph["#organize"]["actionStatus"], active)
        self.assertNotIn("endTime", graph["#organize"])

    def test_blocked_pending_node_does_not_keep_failed_run_active(self):
        nodes = [dict(NODES[0], status="FAILED"), dict(NODES[1], status="PENDING")]
        failed_record = _record(NODES[0], "FAILED", "2026-12-01T10:00:01+00:00")
        crate = build_rocrate_provenance(
            nodes, EDGES[:1], [failed_record], {"policy": "LATENCY_FIRST"}, workflow_name="Fusion"
        )
        graph = by_id(crate)

        self.assertEqual(graph["#run"]["actionStatus"], "http://schema.org/FailedActionStatus")
        self.assertEqual(graph["#run"]["endTime"], "2026-12-01T10:00:01+00:00")
        self.assertEqual(graph["#organize"]["actionStatus"], "http://schema.org/FailedActionStatus")
        self.assertEqual(graph["#organize"]["endTime"], "2026-12-01T10:00:01+00:00")

    def test_any_join_pending_node_with_active_branch_keeps_run_active(self):
        nodes = [
            dict(NODES[0], status="FAILED"),
            dict(NODES[1], status="COMPLETED"),
            dict(NODES[2], status="PENDING", join_mode="ANY"),
        ]
        edges = [
            {"id": 1, "label": "E1", "status": "IDLE", "sources": [0], "destinations": [2]},
            {"id": 2, "label": "E2", "status": "ACTIVE", "sources": [1], "destinations": [2]},
        ]
        records = [
            _record(NODES[0], "FAILED", "2026-12-01T10:00:01+00:00"),
            _record(NODES[1], "COMPLETED", "2026-12-01T10:00:02+00:00"),
        ]
        crate = build_rocrate_provenance(nodes, edges, records, {"policy": "LATENCY_FIRST"}, workflow_name="Fusion")
        graph = by_id(crate)

        self.assertEqual(graph["#run"]["actionStatus"], "http://schema.org/ActiveActionStatus")
        self.assertNotIn("endTime", graph["#run"])
        self.assertEqual(graph["#organize"]["actionStatus"], "http://schema.org/ActiveActionStatus")
        self.assertNotIn("endTime", graph["#organize"])

    def test_get_provenance_neo4j_uses_live_running_node_status(self):
        nodes = [dict(NODES[0], status="COMPLETED"), dict(NODES[1], status="RUNNING")]
        policy_result = MagicMock()
        policy_result.single.return_value = {"policy": "LATENCY_FIRST"}

        driver = MagicMock()
        session = driver.session.return_value.__enter__.return_value
        session.run.side_effect = [nodes, EDGES[:1], [RECORDS[0]], policy_result]

        crate = get_provenance_neo4j(driver)
        graph = by_id(crate)

        self.assertEqual(graph["#run"]["actionStatus"], "http://schema.org/ActiveActionStatus")
        self.assertNotIn("endTime", graph["#run"])
        self.assertEqual(graph["#organize"]["actionStatus"], "http://schema.org/ActiveActionStatus")
        self.assertNotIn("endTime", graph["#organize"])

    def test_failed_execution_fails_the_run(self):
        records = RECORDS + [_record(NODES[1], "FAILED", "2026-12-01T10:00:04+00:00")]
        crate = crate_with_runs(records)
        failed = "http://schema.org/FailedActionStatus"
        statuses = {e["@id"]: e.get("actionStatus") for e in crate["@graph"]}
        self.assertEqual(statuses["#exec-3-1"], failed)
        self.assertEqual(statuses["#control-3-1"], failed)
        self.assertEqual(statuses["#run"], failed)
        self.assertEqual(statuses["#organize"], failed)
        self.assertEqual(statuses["#exec-0-0"], "http://schema.org/CompletedActionStatus")


if __name__ == "__main__":
    unittest.main()
