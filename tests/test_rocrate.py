#!/usr/bin/env python3
"""
Checks the RO-Crate built for GET /provenance and scripts/export_rocrate.py against the
requirements of RO-Crate 1.1 (https://w3id.org/ro/crate/1.1).
"""

import os
import sys
import unittest

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from scripts.northbound_api import build_rocrate_provenance  # noqa: E402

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


if __name__ == "__main__":
    unittest.main()
