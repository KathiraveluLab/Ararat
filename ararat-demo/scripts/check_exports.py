"""
Reads the files in exports/ like Ararat does and compares them with the canvas.
Run "npm test" first, then: python scripts/check_exports.py ../ararat-reference
The last argument is an up-to-date clone of Ararat, whose own checks are used too.
"""
import json
import sys
from pathlib import Path

import yaml

ENDPOINTS = ("source", "sources", "destinations")


def endpoints(edge):
    sources = edge["sources"] if "sources" in edge else [edge["source"]]
    return [(edge["id"], "source", id) for id in sources] + [
        (edge["id"], "destination", id) for id in edge["destinations"]
    ]


def without_endpoints(workflow):
    """Everything an edit must not change: all fields except the connections."""
    edges = [{key: value for key, value in edge.items() if key not in ENDPOINTS} for edge in workflow["edges"]]
    return {**workflow, "edges": edges}


def main():
    root = Path(__file__).parent.parent
    sys.path.insert(0, str(Path(sys.argv[1]) / "scripts"))
    from northbound_api import check_loop_goals, detect_feedback_edges, validate_hotswap_payload

    files = sorted((root / "exports").glob("*.yaml"))
    for file in files:
        info = json.loads(file.with_suffix(".json").read_text(encoding="utf-8"))
        original = yaml.safe_load((root / "workflows" / info["original"]).read_text(encoding="utf-8"))
        exported = yaml.safe_load(file.read_text(encoding="utf-8"))

        drawn = {(int(edge), side, int(node)) for edge, side, node in info["lines"]}
        saved = [endpoint for edge in exported["edges"] for endpoint in endpoints(edge)]
        assert len(saved) == len(drawn) and set(saved) == drawn, f"{file.name}: differs from the canvas"
        assert without_endpoints(exported) == without_endpoints(original), f"{file.name}: another field changed"

        node_ids = [node["id"] for node in exported["nodes"]]
        ok, error = validate_hotswap_payload({"edges": exported["edges"]}, node_ids)
        assert ok, f"{file.name}: {error}"
        loop_edges = detect_feedback_edges(exported["edges"])  # raises if a loop could not start
        json_fields = {node["id"]: node.get("json_fields") or {} for node in exported["nodes"]}
        check_loop_goals(exported["edges"], loop_edges, json_fields)  # raises if a loop could not end
    assert files, "exports/ is empty, run npm test first"
    print(f"{len(files)} exported files match the canvas and pass Ararat's checks")


if __name__ == "__main__":
    main()
