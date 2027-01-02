#!/usr/bin/env python3
"""
Packs a recorded run into one file that others can check and compare with their own run.

    NEO4J_PASSWORD=... python3 scripts/run_bundle.py pack workflows/carbon_aware_eo.yaml --output run.zip
    python3 scripts/run_bundle.py verify run.zip
    python3 scripts/run_bundle.py compare run.zip their-run.zip

A bundle is an RO-Crate: ro-crate-metadata.json describes every execution, and the workflow file, the
services it ran and the JSON outputs lie next to it under the paths the crate gives them.
"""

import argparse
import ast
import copy
import hashlib
import json
import math
import os
import platform
import posixpath
import shlex
import subprocess
import sys
import zipfile
from importlib import metadata
from pathlib import Path

import yaml

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))
from scripts.northbound_api import ARARAT_ENGINE, get_provenance_neo4j  # noqa: E402

METADATA = "ro-crate-metadata.json"
NODES_QUERY = (
    "MATCH (n:ServiceNode) RETURN n.id AS id, n.name AS name, n.platform AS platform, n.image AS image"
)
EDGES_QUERY = (
    "MATCH (s:ServiceNode)-[:OUTFLOW]->(e:Hyperedge)-[:INFLOW]->(d:ServiceNode) "
    "RETURN e.id AS id, collect(DISTINCT s.id) AS sources, collect(DISTINCT d.id) AS destinations"
)
OUTPUTS_QUERY = (
    "MATCH (n:ServiceNode) WHERE n.json_output IS NOT NULL AND n.json_execution_id IS NOT NULL "
    "RETURN n.id AS node_id, n.json_execution_id AS execution_id, n.json_output AS output ORDER BY n.id"
)
MAX_CHANGES = 10  # How many changed values of one JSON output are listed.


class BundleError(Exception):
    """The bundle cannot be written or read."""


def as_list(value):
    if value is None:
        return []
    return value if isinstance(value, list) else [value]


def ref_ids(value):
    return [ref["@id"] for ref in as_list(value)]


def by_id(crate):
    return {entity["@id"]: entity for entity in crate["@graph"]}


def sha256(data):
    return hashlib.sha256(data).hexdigest()


# Packing

def load_definition(raw, name):
    try:
        definition = yaml.safe_load(raw)
    except yaml.YAMLError as error:
        raise BundleError(f"{name} is not valid YAML: {error}") from error
    if not isinstance(definition, dict) or not isinstance(definition.get("nodes"), list):
        raise BundleError(f"{name} is not a workflow file with nodes.")
    try:
        describe_nodes(definition["nodes"])
        describe_edges(definition.get("edges"))
    except (KeyError, TypeError, ValueError, AttributeError) as error:
        raise BundleError(f"{name} has a node or hyperedge that is not complete.") from error
    return definition


def describe_nodes(nodes):
    return {int(node["id"]): [str(node.get(field) or "") for field in ("name", "platform", "image")] for node in nodes}


def describe_edges(edges):
    """Edge ID -> its endpoints, for the YAML form (source or sources) and the one read from Neo4j."""
    return {
        int(edge["id"]): (
            sorted(int(i) for i in edge.get("sources") or [edge["source"]]),
            sorted(int(i) for i in edge["destinations"]),
        )
        for edge in edges or []
    }


def check_definition(definition, nodes, edges, name):
    """The file must describe the nodes that ran. Hyperedges may have been hot-swapped since, which is only noted."""
    stored, declared = describe_nodes(nodes), describe_nodes(definition["nodes"])
    for node_id in sorted(stored.keys() | declared.keys()):
        if stored.get(node_id) != declared.get(node_id):
            raise BundleError(f"{name} is not the workflow in Neo4j: node {node_id} differs.")
    if describe_edges(definition.get("edges")) != describe_edges(edges):
        return [f"The hyperedges in Neo4j are not those of {name}. They were probably hot-swapped during the run."]
    return []


def read_inside(root, path):
    """The bundle path and content of a file below root, or None for one that is elsewhere or missing."""
    root = Path(root).resolve()
    file = (root / path).resolve()
    # Asking for the path as given also ends the search in a folder that links to itself: the system follows few links.
    if not file.is_relative_to(root) or not (root / path).is_file():
        return None
    return file.relative_to(root).as_posix(), file.read_bytes()


def imported_modules(source):
    """
    The modules a Python file imports, also inside functions, as (level, name). The level is the number of dots
    before the name, so it is 0 for an absolute import. Empty if the file is not Python.
    """
    try:
        tree = ast.parse(source)
    except (SyntaxError, ValueError):
        return set()
    names = set()
    for item in ast.walk(tree):
        if isinstance(item, ast.Import):
            names.update((0, alias.name) for alias in item.names)
        elif isinstance(item, ast.ImportFrom):
            prefix = f"{item.module}." if item.module else ""
            names.update((item.level, prefix + alias.name) for alias in item.names)
    # Importing a.b also runs a/__init__.py.
    return {(level, name.rsplit(".", cut)[0]) for level, name in names for cut in range(name.count(".") + 1)}


def collect_script(root, script):
    """
    A service's script and the modules below root that it imports: bundle path -> content. Modules are
    looked for next to the importing file and in each folder above it, where services usually point sys.path.
    The dots of a relative import name one folder, counted from where Python found the importing file. If that
    is a link, it is not the folder of the file itself.
    """
    files = {}
    seen = set()
    found = read_inside(root, script)
    waiting = [(Path(found[0]), found)] if found else []
    while waiting:
        place, (name, source) = waiting.pop()
        if place in seen:
            continue
        seen.add(place)
        files[name] = source
        if not name.endswith(".py"):
            continue
        for level, module in imported_modules(source):
            relative = module.replace(".", "/")
            choices = [f"{relative}.py", f"{relative}/__init__.py"]
            folders = Path(name).parents
            if level:
                choices.reverse()  # Python prefers the package.
                folders = place.parents[level - 1:level]  # Empty if the dots lead out of root.
            for match in (folder / choice for folder in folders for choice in choices):
                found = read_inside(root, match)
                if found:
                    waiting.append((match, found))
                    break
    return files


def collect_sources(root, definition, include):
    """
    The files of all local services and those asked for: bundle path -> content. Also returns
    the paths that each image needs, and notes on what is missing.
    """
    files = {}
    needed = {}
    notes = []
    for node in definition["nodes"]:
        image = str(node.get("image") or "")
        if not image:
            continue
        if node.get("platform") != "local":
            notes.append(f"Node {node['id']} runs the image {image}, which is named in the bundle but not part of it.")
            continue
        script = collect_script(root, image)
        if not script:
            notes.append(f"Node {node['id']} runs {image}, which is not a file below {root}. It is not part of the bundle.")
        files.update(script)
        needed[image] = sorted(script)
        reuse = node.get("reuse")
        for path in reuse["files"] if isinstance(reuse, dict) else ():
            found = read_inside(root, path)
            if found is None:
                notes.append(f"Node {node['id']} reads {path}, which is not a file below {root}. It is not part of the bundle.")
            else:
                files[found[0]] = found[1]
    for path in include:
        found = read_inside(root, path)
        if found is None:
            raise BundleError(f"--include {path} is not a file below {root}.")
        files[found[0]] = found[1]
    return files, needed, notes


def parameters_of(execution):
    """The workflow parameters an execution used: name -> value as JSON text."""
    return dict(text.split("=", 1) for text in as_list(execution.get("ararat:parameters")))


def replaced_parameters(crate, definition):
    """The options that set parameters to something else than the workflow file does. Without them a new run differs."""
    declared = {name: json.dumps(value, ensure_ascii=False) for name, value in (definition.get("parameters") or {}).items()}
    options = {}
    for _, execution in executions_of(crate):
        for name, value in parameters_of(execution).items():
            if declared.get(name) != value:
                value = json.loads(value)
                text = value if isinstance(value, str) else json.dumps(value)
                options[name] = "--set " + shlex.quote(f"{name}={text}")
    return [options[name] for name in sorted(options)]


def git_commit(root):
    """The commit that is checked out in root, or None outside of a Git repository."""
    def git(*arguments):
        return subprocess.run(["git", "-C", str(root), *arguments], capture_output=True, text=True, check=True).stdout.strip()

    try:
        commit = git("rev-parse", "HEAD")
        return commit + (" with local changes" if git("status", "--porcelain", "--untracked-files=no") else "")
    except (OSError, subprocess.CalledProcessError):
        return None


def collect_software(sources):
    """Name -> version of what the local services run on: Python, the system, and the installed packages they import."""
    software = {"Python": platform.python_version(), platform.system(): f"{platform.release()} {platform.machine()}"}
    installed = metadata.packages_distributions()
    for name, data in sources.items():
        for level, module in imported_modules(data) if name.endswith(".py") else ():
            if level > 0:
                continue  # Part of the service, whatever its name is.
            for package in installed.get(module.split(".")[0], ()):
                software[package] = metadata.version(package)
    return software


def describe_software(crate, software, commit):
    """Returns the crate with the versions as requirements of its workflow."""
    crate = copy.deepcopy(crate)  # It shares the entity of the engine with all other crates.
    graph = by_id(crate)
    entities = [
        {"@id": f"#software-{name}", "@type": "SoftwareApplication", "name": name, "softwareVersion": version}
        for name, version in sorted(software.items())
    ]
    crate["@graph"] += entities
    graph[graph["./"]["mainEntity"]["@id"]]["softwareRequirements"] = [{"@id": entity["@id"]} for entity in entities]
    if commit:
        graph[ARARAT_ENGINE["@id"]]["softwareVersion"] = commit
    return crate


def rename_entities(value, names):
    """Replaces the @id of entities and of all references to them."""
    if isinstance(value, dict):
        return {k: names.get(v, v) if k == "@id" else rename_entities(v, names) for k, v in value.items()}
    if isinstance(value, list):
        return [rename_entities(item, names) for item in value]
    return value


def result_number(crate, execution_id):
    """How many results the node had written with this execution, counted from 1."""
    for node_id, number, execution in numbered_results(crate):
        if execution.get("identifier") == execution_id:
            return node_id, number, execution
    return None


def collect_outputs(crate, rows):
    """The stored JSON outputs: bundle path -> content, and the crate's ID of each -> bundle path."""
    files = {}
    names = {}
    for row in rows:
        found = result_number(crate, row["execution_id"])
        data = row["output"].encode("utf-8")
        if found is None:
            raise BundleError(f"Node {row['node_id']} finished again while the run was read. Stop the workers or try again.")
        node_id, number, execution = found
        output_id = ref_ids(execution["result"])[-1]
        if by_id(crate)[output_id]["sha256"] != sha256(data):
            raise BundleError(f"The stored output of node {node_id} does not match its execution record.")
        path = f"outputs/node-{node_id}-result-{number}.json"
        files[path] = data
        names[output_id] = path
    return files, names


def build_bundle(crate, workflow, sources, needed, outputs, output_names):
    """
    Turns the crate of a run into one whose files are attached.
    workflow is the bundle path and content of the YAML file, needed the paths each image consists of. Returns bundle path -> content.
    """
    path, raw = workflow
    for clash in (sources.keys() | {path}) & (outputs.keys() | {METADATA}):
        raise BundleError(f"{clash} is a name the bundle needs for itself.")
    crate = rename_entities({k: v for k, v in crate.items() if k != "ararat:exportLatencyMs"}, {
        **output_names, by_id(crate)["./"]["mainEntity"]["@id"]: path,
    })
    graph = by_id(crate)
    files = {**sources, **outputs, path: raw}
    for name in outputs:
        graph[name]["@type"] = "File"
    graph[path].update(encodingFormat="application/yaml", contentSize=len(raw), sha256=sha256(raw))
    for name, data in sorted(sources.items()):
        crate["@graph"].append({
            "@id": name, "@type": ["File", "SoftwareSourceCode"], "name": posixpath.basename(name),
            "sha256": sha256(data), "contentSize": len(data),
        })
    for tool in crate["@graph"]:
        if tool["@id"].startswith("#node-") and tool.get("ararat:platform") == "local" and needed.get(tool["ararat:image"]):
            tool["hasPart"] = [{"@id": name} for name in needed[tool["ararat:image"]]]
    graph["./"]["hasPart"] = [{"@id": name} for name in sorted(files)]
    return {METADATA: json.dumps(crate, indent=2, ensure_ascii=False).encode("utf-8"), **files}


def write_bundle(output, files):
    """Writes next to the target first, so that a failure leaves no half-written bundle."""
    output = Path(output)
    draft = output.with_name(output.name + ".part")
    try:
        with zipfile.ZipFile(draft, "w", zipfile.ZIP_DEFLATED) as archive:
            for name, data in files.items():
                archive.writestr(name, data)
        os.replace(draft, output)
    finally:
        draft.unlink(missing_ok=True)


def pack(driver, workflow_path, output, root=".", include=()):
    """Writes the bundle of the run recorded in Neo4j. Returns what the user should know about it."""
    raw = Path(workflow_path).read_bytes()
    definition = load_definition(raw, workflow_path)
    with driver.session() as session:
        nodes, edges = ([dict(row) for row in session.run(query)] for query in (NODES_QUERY, EDGES_QUERY))
    notes = check_definition(definition, nodes, edges, workflow_path)
    name = str(definition.get("workflow_name") or Path(workflow_path).name)
    crate = get_provenance_neo4j(driver, workflow_name=name, workflow_sha256=sha256(raw))
    if not numbered_results(crate):
        raise BundleError("Neo4j holds no completed execution, so there is no run to pack.")
    with driver.session() as session:
        rows = [dict(row) for row in session.run(OUTPUTS_QUERY)]
    replaced = replaced_parameters(crate, definition)
    if replaced:
        notes.append(f"The run did not use all parameters of {workflow_path}. To repeat it, add {' '.join(replaced)}")
    sources, needed, missing = collect_sources(root, definition, include)
    outputs, output_names = collect_outputs(crate, rows)
    inside = read_inside(root, workflow_path)
    workflow = (inside[0] if inside else Path(workflow_path).name, raw)
    sources.pop(workflow[0], None)
    crate = describe_software(crate, collect_software(sources), git_commit(root))
    write_bundle(output, build_bundle(crate, workflow, sources, needed, outputs, output_names))
    return notes + missing


# Reading

def executions_of(crate):
    """Node ID and action of every execution, oldest first."""
    return [
        (int(entity["instrument"]["@id"].removeprefix("#node-")), entity)
        for entity in crate["@graph"] if entity["@id"].startswith("#exec-")
    ]


def numbered_results(crate):
    """
    Node ID, number and action of every completed execution, oldest first. A failed attempt gets no number:
    a node that was replayed after its worker was lost still wrote its first result.
    """
    counts = {}
    found = []
    for node_id, execution in executions_of(crate):
        if execution["actionStatus"].endswith("CompletedActionStatus"):
            counts[node_id] = counts.get(node_id, 0) + 1
            found.append((node_id, counts[node_id], execution))
    return found


def parse_crate(raw, name):
    try:
        crate = json.loads(raw)
        by_id(crate)["./"]["mainEntity"]
        executions_of(crate)
    except (ValueError, KeyError, TypeError, AttributeError) as error:
        raise BundleError(f"{name} does not describe an Ararat run.") from error
    return crate


def check_archive(archive, name):
    """Returns the crate, how many files it describes, and every way in which the archive differs from it."""
    entries = [entry for entry in archive.infolist() if not entry.is_dir()]
    names = [entry.filename for entry in entries]
    if METADATA not in names:
        raise BundleError(f"{name} has no {METADATA}, so it is not a run bundle.")
    problems = [f"{entry} is in the archive more than once" for entry in sorted(set(names)) if names.count(entry) > 1]
    crate = parse_crate(archive.read(METADATA), name)
    described = {
        entity["@id"]: entity for entity in crate["@graph"]
        if "File" in as_list(entity.get("@type")) and not entity["@id"].startswith("#")
    }
    sizes = {entry.filename: entry.file_size for entry in entries}
    for path, entity in described.items():
        if path not in sizes:
            problems.append(f"{path} is missing")
        # The size comes first, so that a file which was blown up is not read.
        elif sizes[path] != entity.get("contentSize") or hash_member(archive, path) != entity.get("sha256"):
            problems.append(f"{path} was changed")
    problems += [f"{path} is not described in {METADATA}" for path in sorted(sizes.keys() - described.keys() - {METADATA})]
    return crate, len(described), problems


def hash_member(archive, path):
    with archive.open(path) as member:
        return hashlib.file_digest(member, "sha256").hexdigest()


def open_archive(path):
    try:
        return zipfile.ZipFile(path)
    except zipfile.BadZipFile as error:
        raise BundleError(f"{path} is not a ZIP file.") from error


def verify(path):
    """Returns how many files the bundle describes and a line for each one that does not match."""
    with open_archive(path) as archive:
        try:
            _, count, problems = check_archive(archive, path)
        except zipfile.BadZipFile as error:  # A damaged member is noticed while it is read.
            raise BundleError(f"{path} is damaged: {error}") from error
    return count, problems


class Run:
    """The results of one run, from a bundle or from a crate that GET /provenance returned."""

    def __init__(self, path):
        self.name = str(path)
        self.files = {}
        if zipfile.is_zipfile(path):
            count, problems = verify(path)
            if problems:
                raise BundleError(f"{path} is not intact: {'; '.join(problems)}.")
            with zipfile.ZipFile(path) as archive:
                self.crate = parse_crate(archive.read(METADATA), path)
                self.files = {name: archive.read(name) for name in archive.namelist() if name != METADATA}
        else:
            self.crate = parse_crate(Path(path).read_bytes(), path)
        entities = by_id(self.crate)
        main = entities["./"]["mainEntity"]["@id"]
        self.workflow_sha256 = entities[main].get("sha256")
        self.software = {
            entities[name]["name"]: entities[name]["softwareVersion"]
            for name in ref_ids(entities[main].get("softwareRequirements"))
        }
        if "softwareVersion" in entities.get(ARARAT_ENGINE["@id"], {}):
            self.software["Ararat"] = entities[ARARAT_ENGINE["@id"]]["softwareVersion"]
        self.nodes = {}
        if main in self.files:
            definition = load_definition(self.files[main], main)
            self.nodes = {int(node["id"]): node for node in definition["nodes"]}
        self.outputs = {name for name in self.files if name.startswith("outputs/") and name in entities}
        self.sources = {name: data for name, data in self.files.items() if name not in self.outputs and name != main}

        self.results = {}  # (node ID, number) -> what the execution read and wrote, oldest first
        writers = {}
        for node_id, number, execution in numbered_results(self.crate):
            output_id = ref_ids(execution["result"])[-1]
            writers[output_id] = (node_id, number)
            tool = entities[execution["instrument"]["@id"]]
            self.results[node_id, number] = {
                "name": tool["name"], "scripts": ref_ids(tool.get("hasPart")),
                "output": output_id, "sha256": entities[output_id]["sha256"],
                "used": ref_ids(execution.get("object")), "parameters": parameters_of(execution),
            }
        for result in self.results.values():
            result["used"] = sorted(writers[output_id] for output_id in result["used"] if output_id in writers)
        # Why the last execution of a node failed, for nodes that ended that way.
        self.failures = {}
        for node_id, execution in executions_of(self.crate):
            self.failures.pop(node_id, None)
            if execution["actionStatus"].endswith("FailedActionStatus"):
                self.failures[node_id] = execution.get("ararat:failureReason") or "unknown reason"


    def records(self):
        """The executions as scripts/trace_data.py reads them from Neo4j, oldest first."""
        entities = by_id(self.crate)
        actions = executions_of(self.crate)
        writers = {output_id: action["identifier"] for _, action in actions for output_id in ref_ids(action.get("result"))}
        records = []
        for node_id, action in actions:
            results = [entities[output_id] for output_id in ref_ids(action.get("result"))]
            output = results[1] if len(results) > 1 else {}  # The first one is the printed text.
            records.append({
                "id": action["identifier"], "node_id": node_id, "node_name": entities[action["instrument"]["@id"]]["name"],
                "status": "COMPLETED" if results else "FAILED", "worker_id": entities[action["agent"]["@id"]]["name"],
                "timestamp_utc": action["endTime"], "json_sha256": output.get("sha256"), "json_bytes": output.get("contentSize"),
                "failure_reason": action.get("ararat:failureReason"), "reused_from": action.get("ararat:reusedFrom"),
                "host": entities[action["location"]["@id"]]["name"] if "location" in action else None,
                "policy": action.get("ararat:policy"),
                "used": [writers[output_id] for output_id in ref_ids(action.get("object"))],
            })
        return records


# Comparing

def label(run, key):
    return f"{run.results[key]['name']} (node {key[0]}, result {key[1]})"


def is_number(value):
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def is_close(first, second, tolerance):
    """Whether two numbers differ by no more than the tolerance, relative to the larger one or, near zero, absolutely."""
    try:
        return math.isclose(first, second, rel_tol=tolerance, abs_tol=tolerance)
    except OverflowError:  # An integer too large for a float.
        return first == second


def json_changes(first, second, path="", tolerance=0.0):
    """Yields a line for every value that differs, such as `scores[2]: 0.5 -> 0.6`."""
    if isinstance(first, dict) and isinstance(second, dict):
        for key in [*first, *(key for key in second if key not in first)]:
            where = f"{path}.{key}" if path else str(key)
            if key not in second:
                yield f"{where}: {shorten(first[key])} -> missing"
            elif key not in first:
                yield f"{where}: missing -> {shorten(second[key])}"
            else:
                yield from json_changes(first[key], second[key], where, tolerance)
    elif isinstance(first, list) and isinstance(second, list) and len(first) == len(second):
        for index, pair in enumerate(zip(first, second)):
            yield from json_changes(*pair, f"{path}[{index}]", tolerance)
    elif tolerance and is_number(first) and is_number(second) and is_close(first, second, tolerance):
        return
    elif json.dumps(first) != json.dumps(second):  # Tells 1 from true and 1.0, which == does not.
        yield f"{path or 'value'}: {shorten(first)} -> {shorten(second)}"


def shorten(value):
    text = json.dumps(value, ensure_ascii=False)
    return text if len(text) <= 60 else text[:57] + "..."


def list_changes(a, b, key, tolerance=0.0):
    """The values that differ in one output, or None if a bundle does not hold it."""
    data = [run.files.get(run.results[key]["output"]) for run in (a, b)]
    if None in data:
        return None
    lines = list(json_changes(json.loads(data[0]), json.loads(data[1]), tolerance=tolerance))
    if len(lines) > MAX_CHANGES:
        lines[MAX_CHANGES:] = [f"and {len(lines) - MAX_CHANGES} more"]
    return lines


def changed_settings(a, b, node_id):
    first, second = a.nodes.get(node_id, {}), b.nodes.get(node_id, {})
    return sorted(k for k in first.keys() | second.keys() if first.get(k) != second.get(k)) if first and second else []


def explain(a, b, key, differing):
    """Why this result differs: (cause, sentence). The cause is `upstream` if one of its inputs already differed."""
    first, second = a.results[key], b.results[key]
    if any(used in differing for used in first["used"] if used in second["used"]):
        return "upstream", ""
    if first["used"] != second["used"]:
        def names(run, keys):
            return ", ".join(label(run, used) for used in keys) or "no other service"
        return "inputs", f"It read from {names(a, first['used'])} and from {names(b, second['used'])}."
    old, new = first["parameters"], second["parameters"]
    changed = [f"{name} ({old[name]} and {new[name]})" for name in sorted(old.keys() & new.keys()) if old[name] != new[name]]
    if changed:
        return "settings", f"The runs used different values of {', '.join(changed)}."
    settings = changed_settings(a, b, key[0])
    if settings:
        return "settings", f"The workflow files set {', '.join(settings)} of this node differently."
    changed = [name for name in first["scripts"] if name in b.sources and a.sources[name] != b.sources[name]]
    if changed:
        return "service", f"The two bundles hold different versions of {', '.join(changed)}."
    reads = "It read the same input in both runs" if first["used"] else "It reads no output of another service"
    if a.software != b.software:
        return "output", f"{reads}, so the difference comes from the service itself or from the other software versions."
    return "output", f"{reads}, so the service itself gives varying results."


def compare(a, b, tolerance=0.0):
    """
    Matches the results of two runs by node and number. A cause is a result that differs although
    everything it read was the same. What differs after reading one of those may only be a consequence.
    With a tolerance, an output counts as the same if its numbers are that close and all else is equal.
    """
    common = [key for key in a.results if key in b.results]
    differing = {key for key in common if a.results[key]["sha256"] != b.results[key]["sha256"]}
    changes = {key: list_changes(a, b, key, tolerance) for key in differing}
    close = {key for key in differing if tolerance and changes[key] == []}
    differing -= close
    causes = []
    consequences = []
    for key in common:
        if key not in differing:
            continue
        cause, sentence = explain(a, b, key, differing)
        if cause == "upstream":
            consequences.append(label(a, key))
        else:
            causes.append({
                "node_id": key[0], "result": key[1], "label": label(a, key), "cause": cause, "explanation": sentence,
                "sha256": [run.results[key]["sha256"] for run in (a, b)], "changes": changes[key],
            })
    counts = []
    for node_id in sorted({key[0] for key in a.results.keys() | b.results.keys()} | a.failures.keys() | b.failures.keys()):
        numbers = [sum(key[0] == node_id for key in run.results) for run in (a, b)]
        failures = [run.failures.get(node_id) for run in (a, b)]
        if numbers[0] != numbers[1] or failures[0] != failures[1]:
            counts.append({"node_id": node_id, "results": numbers, "failures": failures})
    changed_files = sorted(
        name for name in a.sources.keys() | b.sources.keys() if a.sources.get(name) != b.sources.get(name)
    ) if a.files and b.files else []
    return {
        "runs": [a.name, b.name],
        "same": not differing and not counts,
        "same_workflow": a.workflow_sha256 == b.workflow_sha256,
        "changed_files": changed_files,
        "software": {
            name: [a.software.get(name), b.software.get(name)] for name in sorted(a.software.keys() | b.software.keys())
            if a.software.get(name) != b.software.get(name)
        } if a.software and b.software else {},
        "matching": len(common) - len(differing),
        "within_tolerance": len(close),
        "digest_only": sum(changes[key] is None for key in differing) if tolerance else 0,
        "causes": causes,
        "consequences": consequences,
        "counts": counts,
    }


def format_report(report):
    a, b = report["runs"]
    lines = [f"A: {a}", f"B: {b}", ""]
    lines.append("Workflow file: " + ("the same" if report["same_workflow"] else "different"))
    lines += [f"Different or missing in one bundle: {name}" for name in report["changed_files"]]
    lines += [f"{name}: {first or 'not used'} in A, {second or 'not used'} in B" for name, (first, second) in report["software"].items()]
    close = f", {report['within_tolerance']} of them within the tolerance" if report["within_tolerance"] else ""
    lines.append(f"{report['matching']} result(s) are the same in both runs{close}.")
    if report["digest_only"]:
        lines.append(f"The tolerance does not apply to {report['digest_only']} other result(s), which are only known by their digest.")
    if report["same"]:
        return "\n".join([*lines, "", "The runs gave the same results."])
    for index, cause in enumerate(report["causes"]):
        heading = "First difference" if index == 0 else "Also differs on its own"
        lines += ["", f"{heading}: {cause['label']}", f"   {cause['explanation']}"]
        if cause["changes"] is None:
            lines.append(f"   sha256 {cause['sha256'][0][:12]} -> {cause['sha256'][1][:12]}")
        else:
            lines += [f"   {change}" for change in cause["changes"] or ["the same values, written differently"]]
    if report["consequences"]:
        names = report["consequences"]
        shown = ", ".join(names[:5]) + (f" and {len(names) - 5} more" if len(names) > 5 else "")
        lines += ["", f"{len(names)} result(s) differ after reading one that already differed: {shown}"]
    if report["counts"]:
        lines.append("")
    for count in report["counts"]:
        sides = [
            f"{number} result(s) in {side}" + (f", then it failed ({failure})" if failure else "")
            for side, number, failure in zip("AB", count["results"], count["failures"])
        ]
        lines.append(f"Node {count['node_id']} has {' and '.join(sides)}.")
    return "\n".join(lines)


# Command line

def connect():
    password = os.getenv("NEO4J_PASSWORD", "")
    if not password:
        raise BundleError("NEO4J_PASSWORD must be set.")
    from neo4j import GraphDatabase

    uri = os.getenv("NEO4J_URI", "bolt://localhost:7687")
    return GraphDatabase.driver(uri, auth=(os.getenv("NEO4J_USER", "neo4j"), password))


def run_pack(args):
    if os.path.exists(args.output) and not args.force:
        raise BundleError(f"{args.output} already exists. Use --force to replace it.")
    with connect() as driver:
        notes = pack(driver, args.workflow, args.output, args.root, args.include)
    count, _ = verify(args.output)
    for note in notes:
        print("Note: " + note)
    with open(args.output, "rb") as file:
        digest = hashlib.file_digest(file, "sha256").hexdigest()
    print(f"Packed the run with {count} files into {args.output}\nsha256 {digest}")
    return 0


def run_verify(args):
    count, problems = verify(args.bundle)
    print("\n".join(problems) or f"All {count} files match {METADATA}.")
    return 1 if problems else 0


def run_compare(args):
    report = compare(Run(args.first), Run(args.second), args.tolerance)
    print(json.dumps(report, indent=2) if args.format == "json" else format_report(report))
    return 0 if report["same"] else 1


def tolerance_value(text):
    value = float(text)
    if not 0 <= value < 1:
        raise argparse.ArgumentTypeError("must be at least 0 and below 1")
    return value


def main(argv=None):
    parser = argparse.ArgumentParser(description="Pack, check and compare recorded Ararat runs")
    commands = parser.add_subparsers(dest="command", required=True)
    command = commands.add_parser("pack", help="write the run recorded in Neo4j to one file")
    command.add_argument("workflow", help="the YAML file the run was started with")
    command.add_argument("--output", required=True, help="path of the bundle, such as run.zip")
    command.add_argument("--root", default=".", help="directory the workers ran in (default: the current one)")
    command.add_argument("--include", action="append", default=[], metavar="PATH",
                         help="another file to pack, such as data a service reads (repeatable)")
    command.add_argument("--force", action="store_true", help="replace an existing bundle")
    command.set_defaults(run=run_pack)
    command = commands.add_parser("verify", help="check that no file of a bundle was changed; exits with 1 if one was")
    command.add_argument("bundle")
    command.set_defaults(run=run_verify)
    command = commands.add_parser("compare", help="find where two runs diverge; exits with 1 if they do")
    command.add_argument("first", help=f"a bundle, or a {METADATA} saved from GET /provenance")
    command.add_argument("second")
    command.add_argument("--format", choices=("text", "json"), default="text")
    command.add_argument("--tolerance", type=tolerance_value, default=0.0, metavar="X",
                         help="accept numbers that differ by no more than this, such as 1e-9 (relative, near zero absolute)")
    command.set_defaults(run=run_compare)
    args = parser.parse_args(argv)
    try:
        return args.run(args)
    except (BundleError, OSError) as error:
        print(error, file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
