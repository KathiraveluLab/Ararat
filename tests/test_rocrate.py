#!/usr/bin/env python3
"""
Checks the RO-Crate built for GET /provenance and scripts/export_rocrate.py against the
requirements of RO-Crate 1.1 (https://w3id.org/ro/crate/1.1).
"""

import glob
import os
import sys
import unittest

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from scripts.northbound_api import build_rocrate_provenance  # noqa: E402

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


if __name__ == "__main__":
    unittest.main()
