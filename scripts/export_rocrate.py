#!/usr/bin/env python3
"""
Exports an RO-Crate JSON-LD descriptor, either live from Neo4j (a Provenance Run Crate
of the recorded runs) or offline from a YAML workflow definition (a Workflow RO-Crate,
since no run has happened).
"""

import argparse
import hashlib
import json
import os
import sys

import yaml

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))
from scripts.northbound_api import build_rocrate_provenance, get_provenance_neo4j  # noqa: E402


def export_from_yaml(yaml_path):
    with open(yaml_path, "rb") as fb:
        raw = fb.read()
    wf_sha = hashlib.sha256(raw).hexdigest()
    data = yaml.safe_load(raw.decode("utf-8"))
    nodes = data.get("nodes", [])
    edges = data.get("edges", [])
    wf_name = data.get("workflow_name", os.path.basename(yaml_path))
    policy_info = {"policy": data.get("placement_policy", "LATENCY_FIRST")}
    return build_rocrate_provenance(
        nodes=nodes,
        edges=edges,
        records=[],
        policy_info=policy_info,
        workflow_name=wf_name,
        workflow_sha256=wf_sha,
    )


def main():
    parser = argparse.ArgumentParser(description="Export Ararat Workflow Run RO-Crate JSON-LD")
    parser.add_argument("--yaml", default="workflows/neuromodulation.yaml", help="Path to YAML workflow file")
    parser.add_argument("--neo4j", action="store_true", help="Export live provenance from Neo4j instead of YAML")
    parser.add_argument("--output", default="ro-crate-metadata.json", help="Output JSON-LD path")
    args = parser.parse_args()

    if args.neo4j:
        from neo4j import GraphDatabase
        uri = os.getenv("NEO4J_URI", "bolt://localhost:7687")
        user = os.getenv("NEO4J_USER", "neo4j")
        password = os.getenv("NEO4J_PASSWORD", "")
        if not password:
            raise RuntimeError("NEO4J_PASSWORD must be set for --neo4j export.")
        driver = GraphDatabase.driver(uri, auth=(user, password))
        crate = get_provenance_neo4j(driver)
        driver.close()
    else:
        crate = export_from_yaml(args.yaml)

    with open(args.output, "w", encoding="utf-8") as f:
        json.dump(crate, f, indent=2)
    print(f"[RO-Crate Export] Wrote FAIR provenance bundle to {args.output}")


if __name__ == "__main__":
    main()
