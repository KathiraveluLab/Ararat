"""Local parser-only checks for exported files. No service is launched.

Without an argument, generate the files through the TypeScript session. With a
directory, check the files that the browser tests downloaded into it.
"""

from copy import deepcopy
import json
import os
from pathlib import Path
import struct
import subprocess
import sys
import tempfile

import yaml

ROOT = Path(__file__).resolve().parents[1]
FIXTURES = ROOT / "tests" / "fixtures"
ARARAT = Path(os.environ.get("ARARAT_REPO", ROOT.parent / "Ararat")).resolve()
BASELINE = "818ce26f73e6c39e2f47ad7ff29b499b800b48ca"
VARIANTS = ("reference", "crlf", "unicode", "unicode_crlf", "bom", "no_final_lf")
EDITS = {
    "add": (0, "sources", [0, 1, 2]),
    "remove": (0, "destinations", [4]),
    "replace": (1, "sources", [2, 1]),
}


def typed(value):
    if type(value) is dict:
        return ("map", [(typed(k), typed(v)) for k, v in value.items()])
    if type(value) is list:
        return ("list", [typed(v) for v in value])
    if type(value) is float:
        return ("float", struct.pack(">d", value))
    return (type(value).__name__, value)


def check_exports(directory, browser=False):
    expected = {}
    for name in (*VARIANTS, "optional") if browser else (*VARIANTS, "settings", "optional"):
        source = (FIXTURES / f"{name}.yaml").read_bytes()
        original = yaml.safe_load(source)
        expected[f"{name}.noop"] = original
        if name in VARIANTS:
            expected[f"{name}.reverted"] = original
            for operation, (index, side, members) in EDITS.items():
                changed = deepcopy(original)
                changed["edges"][index][side] = members
                expected[f"{name}.{operation}"] = changed
    if browser:
        canvas = deepcopy(expected["reference.noop"])
        canvas["edges"][0].update(sources=[0, 1, 2], destinations=[4, 5, 3])
        expected["reference.canvas"] = canvas
        return compare(directory, expected)
    ids = yaml.safe_load((FIXTURES / "ids.yaml").read_bytes())
    ids["edges"][1] = {
        ("sources" if key == "source" else key): ([value] if key == "source" else value)
        for key, value in ids["edges"][1].items()
    }
    ids["edges"][0]["sources"].append("007")
    expected["ids.add"] = ids
    return compare(directory, expected)


def compare(directory, expected):
    for name, tree in expected.items():
        output = (directory / f"{name}.yaml").read_bytes()
        if name.endswith((".noop", ".reverted")):
            assert output == (FIXTURES / f"{name.split('.')[0]}.yaml").read_bytes(), name
        assert typed(yaml.safe_load(output)) == typed(tree), name
    print(f"PyYAML {yaml.__version__} matched {len(expected)} complete typed documents")
    return expected


def check_parser(directory, expected, exports):
    requests = [exports / f"{name}.yaml" for name in expected]
    reference = (FIXTURES / "reference.yaml").read_text()
    invalid = {
        "invalid-id": (reference.replace("id: 0", "id: true", 1), "must be a numeric integer"),
        "duplicate": (reference.replace("- 1\n    destinations", "- 0\n    destinations"), "duplicate node ID"),
        "label": ((FIXTURES / "rejected-label.yaml").read_text(), "field 'label' must be a string"),
    }
    for name, (source, _) in invalid.items():
        path = directory / f"{name}.yaml"
        path.write_text(source)
        requests.append(path)
    payload = "".join(json.dumps(["workflow", str(path)]) + "\n" for path in requests)
    fixture = ARARAT / "tests/fixtures/inspect_workflow_yaml.mojo"
    result = subprocess.run(
        ["mojo", "-I", str(ARARAT), str(fixture)], input=payload,
        cwd=directory, text=True, stdout=subprocess.PIPE, check=True, timeout=180,
    )
    responses = []
    lines = []
    for line in result.stdout.splitlines():
        if line.startswith("RESULT|"):
            responses.append((line, lines))
            lines = []
        else:
            lines.append(line)
    assert len(responses) == len(requests), result.stdout[-1200:]
    for (name, tree), (status, lines) in zip(expected.items(), responses):
        assert status == "RESULT|0", (name, lines)
        records = [line for line in lines if line.startswith(("NODE|", "EDGE|", "POLICY|"))]
        assert records == projection(tree), name
    for (name, (_, reason)), (status, lines) in zip(invalid.items(), responses[len(expected):]):
        assert status == "RESULT|1" and reason in "\n".join(lines), (name, lines)
    print(f"Ararat {BASELINE[:7]} accepted {len(expected)} exports and rejected {len(invalid)} controls")


def projection(tree):
    records = []
    for node in tree["nodes"]:
        records.append("|".join([
            "NODE", str(int(node["id"])), node["name"], node.get("platform", ""),
            node.get("image", ""), node.get("join_mode", "ALL").upper(),
        ]))
    for edge in tree["edges"]:
        sources = edge.get("sources") or [edge["source"]]
        feedback = edge.get("is_feedback")
        records.append("|".join([
            "EDGE", str(int(edge["id"])), edge["label"],
            ",".join(str(int(s)) for s in sources),
            ",".join(str(int(d)) for d in edge["destinations"]),
            str(bool(edge.get("is_blocking", True))), "auto" if feedback is None else str(feedback),
        ]))
    records.append("POLICY|" + (tree.get("placement_policy") or "LATENCY_FIRST"))
    return records


if __name__ == "__main__":
    commit = subprocess.check_output(["git", "-C", str(ARARAT), "rev-parse", "HEAD"], text=True).strip()
    if commit != BASELINE:
        raise SystemExit(f"Expected Ararat {BASELINE}, got {commit}")
    reference = (ARARAT / "workflows/multisource_fusion.yaml").read_bytes()
    assert reference == (ROOT / "public/workflows/multisource_fusion.yaml").read_bytes()
    assert reference == (FIXTURES / "reference.yaml").read_bytes()
    with tempfile.TemporaryDirectory() as temp:
        directory = Path(temp)
        if len(sys.argv) > 1:
            exports = Path(sys.argv[1]).resolve()
            expected = check_exports(exports, browser=True)
        else:
            exports = directory
            subprocess.run(["node", "tests/emit-exports.mjs", temp], cwd=ROOT, check=True, timeout=60)
            expected = check_exports(exports)
        check_parser(directory, expected, exports)
