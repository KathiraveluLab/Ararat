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

    def test_active_run_keeps_recorded_node_end_time(self):
        crate = build_rocrate_provenance(
            NODES, EDGES, RECORDS[:1], {"policy": "LATENCY_FIRST"}, run_is_active=True,
        )
        graph = by_id(crate)
        for action in ("#run", "#organize"):
            self.assertEqual(graph[action]["actionStatus"], "http://schema.org/ActiveActionStatus")
            self.assertNotIn("endTime", graph[action])
        self.assertEqual(graph["#exec-0-0"]["actionStatus"], "http://schema.org/CompletedActionStatus")
        self.assertEqual(graph["#exec-0-0"]["endTime"], RECORDS[0]["timestamp_utc"])

    def test_live_export_keeps_run_active_between_task_claims(self):
        nodes = [dict(NODES[0], status="COMPLETED"), dict(NODES[1], status="PENDING")]
        driver = MagicMock()
        session = driver.session.return_value.__enter__.return_value
        workflow = FakeResult([{"nodes": nodes, "edges": EDGES[:1], "policy": None, "run_is_active": True}])
        session.run.side_effect = [workflow, RECORDS[:1]]

        graph = by_id(get_provenance_neo4j(driver))

        self.assertEqual(graph["#run"]["actionStatus"], "http://schema.org/ActiveActionStatus")
        self.assertNotIn("endTime", graph["#run"])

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
        self.assertEqual([a["ararat:policy"] for a in self.executions()],
                         ["LATENCY_FIRST", "LATENCY_FIRST", "CARBON_AWARE"])

    def test_host_is_the_location_of_the_execution(self):
        # schema.org: the location of an Action is a Place. Provenance Run Crate 0.5 has no term of its own for it.
        weights = [0.5, 0.01, 0.0, 10.0, 0.0]
        records = [
            dict(RECORDS[0], host="Paris"),
            dict(RECORDS[1], host="Frankfurt am Main", policy_weights=weights),
            dict(RECORDS[2], host="Paris", policy_weights=weights),
            dict(RECORDS[0], host=None, policy_weights=None),
        ]
        crate = crate_with_runs(records)
        graph = by_id(crate)
        execs = [graph[f"#exec-{i}-{record['node_id']}"] for i, record in enumerate(records)]
        places = [graph[action["location"]["@id"]] for action in execs[:3]]
        self.assertEqual([place["name"] for place in places], ["Paris", "Frankfurt am Main", "Paris"])
        self.assertEqual({place["@type"] for place in places}, {"Place"})
        self.assertEqual(sum(e["@type"] == "Place" for e in crate["@graph"]), 2)
        self.assertNotIn(" ", places[1]["@id"])
        self.assertEqual(execs[1]["ararat:policyWeights"],
                         ["lambda_w=0.5", "mu_w=0.01", "eta_w=0.0", "carbon_w=10.0", "kappa_w=0.0"])
        # A node that was not placed says so by having no location. Records of older versions look the same.
        self.assertNotIn("location", execs[3])
        self.assertNotIn("ararat:policyWeights", execs[3])
        self.assertEqual(self.of_type("Place"), [])

    def test_execution_carries_plain_properties_and_its_record_id(self):
        # RO-Crate is flattened JSON-LD: an object without an @id must not be nested in an entity.
        action = by_id(crate_with_runs([dict(RECORDS[0], execution_id="e1")]))["#exec-0-0"]
        self.assertEqual((action["ararat:nodeId"], action["identifier"]), (0, "e1"))
        for value in action.values():
            if isinstance(value, dict):
                self.assertEqual(list(value), ["@id"])
        self.assertIn("https://w3id.org/ro/terms/workflow-run/context", self.crate["@context"])  # Defines sha256.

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

    def test_failed_execution_has_a_reason_and_no_output(self):
        known = dict(_record(NODES[1], "FAILED", "2026-12-01T10:00:04+00:00"), failure_reason="worker_lost")
        other = dict(_record(NODES[1], "FAILED", "2026-12-01T10:00:05+00:00"), failure_reason="out_of_memory")
        # Records written before the reason was stored, with the digest of an empty output.
        older = dict(_record(NODES[1], "FAILED", "2026-12-01T10:00:06+00:00"),
                     output_sha256="e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855", output_bytes=0)
        graph = by_id(crate_with_runs(RECORDS + [known, other, older]))

        self.assertEqual(graph["#exec-3-1"]["ararat:failureReason"], "worker_lost")
        self.assertIn("lost its claim", graph["#exec-3-1"]["error"])
        self.assertEqual(graph["#exec-4-1"]["error"], "out_of_memory")
        self.assertNotIn("error", graph["#exec-5-1"])
        for idx in (3, 4, 5):
            self.assertNotIn("result", graph[f"#exec-{idx}-1"])
            self.assertNotIn(f"#output-{idx}-1", graph)
        for idx, record in enumerate(RECORDS):
            action = graph[f"#exec-{idx}-{record['node_id']}"]
            self.assertIn(action["result"]["@id"], graph)
            self.assertNotIn("error", action)


class FakeResult(list):
    def single(self):
        return self[0] if self else None


class FakeDriver:
    """Stands in for the Neo4j driver and its session, holding only service nodes."""

    def __init__(self, nodes):
        self.nodes = nodes

    def session(self):
        return self

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def run(self, query, **parameters):
        if " AS nodes" not in query:
            return FakeResult()
        # Like Neo4j, return only the fields the query asks for.
        nodes = [{k: v for k, v in n.items() if f"{k}: " in query.split(" AS edges ")[-1]} for n in self.nodes]
        return FakeResult([{"nodes": nodes, "edges": [], "policy": None, "run_is_active": False}])


class TestWorkflowDigest(unittest.TestCase):
    """The workflow's sha256 identifies its definition, not how far a run has got."""

    def digest(self, nodes):
        crate = build_rocrate_provenance(nodes, EDGES, [], {"policy": "LATENCY_FIRST"})
        return by_id(crate)["#workflow-ararat"]["sha256"]

    def test_digest_ignores_node_status(self):
        pending = [dict(n, status="PENDING") for n in NODES]
        completed = [dict(n, status="COMPLETED") for n in NODES]
        self.assertEqual(self.digest(pending), self.digest(completed))

    def test_live_digest_covers_join_mode(self):
        # Goes through the live export, so it also checks that the query reads join_mode.
        digests = []
        for join_mode in ("ALL", "ANY"):
            crate = get_provenance_neo4j(FakeDriver([dict(n, join_mode=join_mode) for n in NODES]))
            self.assertEqual(by_id(crate)["#workflow-ararat"]["ararat:nodeCount"], len(NODES))
            digests.append(by_id(crate)["#workflow-ararat"]["sha256"])
        self.assertNotEqual(*digests)


if __name__ == "__main__":
    unittest.main()
