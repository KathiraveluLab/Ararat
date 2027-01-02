from std.collections import Dict, List
from std.python import Python, PythonObject
from src.core.hyperedge import Hyperedge
from src.core.loop_goal import goal_problem
from src.core.service import DEFAULT_BANDWIDTH_MBPS, DEFAULT_CPU, DEFAULT_MEMORY_MB
from src.core.workflow_node import WorkflowNode
from src.core.reuse_policy import ReusePolicy
from src.core.run_policy import RunPolicy
from src.infra.json_exchange import json_type_names, max_json_bytes
from src.infra.parameters import Parameters


def _read_yaml(path: String) raises -> PythonObject:
    var yaml = Python.import_module("yaml")
    var builtins = Python.import_module("builtins")
    var os = Python.import_module("os")
    if not os.path.exists(path):
        raise Error("[Parser Error] Workflow file not found: " + path)

    var file = builtins.open(path, "r", encoding="utf-8")
    var document: PythonObject
    try:
        document = yaml.safe_load(file)
    except err:
        file.close()
        raise Error("[Parser Error] Invalid YAML in " + path + ": " + String(err))
    file.close()
    if not builtins.isinstance(document, builtins.dict):
        raise Error("[Parser Error] Invalid YAML structure in file: " + path + " (expected a mapping)")
    return document^


def _workflow_name(document: PythonObject, path: String) raises -> String:
    """Only used in messages, so it can be anything."""
    var name = document.get("workflow_name")
    if name is None or String(name) == "":
        return String(Python.import_module("os").path.basename(path))
    return String(name)


def _read_section(document: PythonObject, field: String, path: String, builtins: PythonObject) raises -> PythonObject:
    var value = document.get(field)
    if value is None:
        raise Error("[Parser Error] Missing required '" + field + "' section in workflow file: " + path)
    if not builtins.isinstance(value, builtins.list):
        raise Error("[Parser Error] '" + field + "' section must be a list in workflow file: " + path)
    return value^


def _require_mapping(value: PythonObject, context: String, builtins: PythonObject) raises:
    if not builtins.isinstance(value, builtins.dict):
        raise Error("[Parser Error] " + context + " must be a mapping")


def _require_field(entry: PythonObject, field: String, context: String) raises -> PythonObject:
    if field not in entry:
        raise Error("[Parser Error] " + context + " is missing required field '" + field + "'")
    return entry[field]


def _read_text(value: PythonObject, context: String, builtins: PythonObject) raises -> String:
    if not builtins.isinstance(value, builtins.str):
        raise Error("[Parser Error] " + context + " must be a string")
    return String(value)


def _read_id(value: PythonObject, context: String, builtins: PythonObject) raises -> Int:
    # Accept quoted integer IDs used by existing workflows, as well as YAML integers.
    if builtins.isinstance(value, builtins.bool) or not (
        builtins.isinstance(value, builtins.int) or builtins.isinstance(value, builtins.str)
    ):
        raise Error("[Parser Error] " + context + " must be a numeric integer")
    try:
        return Int(py=builtins.int(value))
    except:
        raise Error("[Parser Error] " + context + " must be a signed 64-bit integer")


def _read_unique_id(
    entry: PythonObject, context: String, kind: String, mut seen: List[Int], builtins: PythonObject
) raises -> Int:
    _require_mapping(entry, context, builtins)
    var id = _read_id(_require_field(entry, "id", context), context + " field 'id'", builtins)
    if id in seen:
        raise Error("[Parser Error] Duplicate " + kind + " ID found: " + String(id) + " (" + context + ")")
    seen.append(id)
    return id


def _read_endpoints(value: PythonObject, context: String, builtins: PythonObject) raises -> List[Int]:
    if not builtins.isinstance(value, builtins.list) or len(value) == 0:
        raise Error("[Parser Error] " + context + " must be a non-empty list of node IDs")
    var ids = List[Int]()
    for i in range(len(value)):
        var id = _read_id(value[i], context + "[" + String(i) + "]", builtins)
        if id in ids:
            raise Error("[Parser Error] " + context + " contains duplicate node ID: " + String(id))
        ids.append(id)
    return ids^


def _read_blocking(entry: PythonObject, context: String, builtins: PythonObject) raises -> Bool:
    if "is_blocking" not in entry:
        return True
    var value = entry["is_blocking"]
    if builtins.isinstance(value, builtins.bool):
        return Bool(value)
    if builtins.isinstance(value, builtins.int) and String(value) in ("0", "1"):
        return String(value) == "1"
    raise Error("[Parser Error] " + context + " field 'is_blocking' must be true/false or 1/0")


def _read_feedback(entry: PythonObject, context: String, builtins: PythonObject) raises -> Optional[Bool]:
    var value = entry.get("is_feedback")
    if value is None:
        return None
    if not builtins.isinstance(value, builtins.bool):
        raise Error("[Parser Error] " + context + " field 'is_feedback' must be true or false")
    return Bool(value)


def _read_goal(entry: PythonObject, context: String, builtins: PythonObject) raises -> String:
    """The optional goal that ends the loop of a feedback hyperedge as JSON text, or an empty string."""
    var value = entry.get("until")
    if value is None:
        return ""
    if builtins.isinstance(value, builtins.dict) and "node" in value:
        value = builtins.dict(value)
        value["node"] = _read_id(value["node"], context + " field 'until' key 'node'", builtins)
    var problem = goal_problem(value)
    if problem != "":
        raise Error("[Parser Error] " + context + ": " + problem)
    return String(Python.import_module("json").dumps(value, ensure_ascii=False))


def _read_max_rounds(entry: PythonObject, context: String, builtins: PythonObject) raises -> Int:
    var value = entry.get("max_rounds")
    if value is None:
        return 0
    if builtins.isinstance(value, builtins.bool) or not builtins.isinstance(value, builtins.int) or Bool(value < 1):
        raise Error("[Parser Error] " + context + " field 'max_rounds' must be an integer of at least 1")
    return _read_id(value, context + " field 'max_rounds'", builtins)


def _read_amount(
    entry: PythonObject, field: String, default: Float64, context: String, builtins: PythonObject
) raises -> Float64:
    """An optional amount of a host resource that the node needs."""
    if field not in entry:
        return default
    var value = entry[field]
    var is_number = builtins.isinstance(value, builtins.int) or builtins.isinstance(value, builtins.float)
    if is_number and not builtins.isinstance(value, builtins.bool):
        try:
            var amount = Float64(py=builtins.float(value))  # Raises for an integer too large for a float.
            if amount >= 0.0 and Bool(Python.import_module("math").isfinite(amount)):
                return amount
        except:
            pass
    raise Error("[Parser Error] " + context + " field '" + field + "' must be a non-negative, finite number")


def _read_json_input(value: PythonObject, context: String, builtins: PythonObject) raises -> String:
    """The optional starting input of a json_io node as JSON text, or an empty string."""
    if value is None:
        return ""
    if not builtins.isinstance(value, builtins.dict):
        raise Error("[Parser Error] " + context + " field 'json_input' must be a mapping")
    var text: PythonObject
    var size: Int
    try:
        text = Python.import_module("json").dumps(value, allow_nan=False, ensure_ascii=False)
        size = len(text.encode("utf-8"))
    except error:
        raise Error("[Parser Error] " + context + " field 'json_input' cannot be written as JSON: " + String(error))
    if size > max_json_bytes():
        raise Error("[Parser Error] " + context + " field 'json_input' is larger than " + String(max_json_bytes()) + " bytes")
    return String(text)


def _read_json_fields(entry: PythonObject, context: String, builtins: PythonObject) raises -> String:
    """The optional fields a json_io node promises to write, as a JSON object of name -> type."""
    var value = entry.get("json_fields")
    if value is None:
        return ""
    if not builtins.isinstance(value, builtins.dict) or len(value) == 0:
        raise Error("[Parser Error] " + context + " field 'json_fields' must map field names to types")
    for name in value:
        _ = _read_text(name, context + " field 'json_fields' key " + String(name), builtins)
        var kind = _read_text(value[name], context + " type of JSON field '" + String(name) + "'", builtins)
        if kind not in json_type_names():
            raise Error("[Parser Error] " + context + " JSON field '" + String(name) + "' has unknown type '" + kind + "'")
    return String(Python.import_module("json").dumps(value, ensure_ascii=False))


def _read_arguments(
    entry: PythonObject, context: String, parameters: Parameters, names: PythonObject, builtins: PythonObject
) raises -> String:
    """The optional arguments of a service as a JSON list of strings, or an empty string."""
    var value = entry.get("arguments")
    if value is None:
        return ""
    if not builtins.isinstance(value, builtins.list) or len(value) == 0:
        raise Error("[Parser Error] " + context + " field 'arguments' must be a non-empty list")
    var arguments = builtins.list()
    var simple = Python.tuple(builtins.str, builtins.int, builtins.float)
    for i in range(len(value)):
        if not builtins.isinstance(value[i], simple):
            raise Error("[Parser Error] " + context + " field 'arguments' may only hold strings, numbers and booleans")
        var text = parameters.as_text(parameters.fill_in(value[i], context + " field 'arguments'", names))
        if text.startswith("--json-in") or text.startswith("--json-out"):
            raise Error("[Parser Error] " + context + " field 'arguments' cannot set '" + text + "', which Ararat adds itself for 'json_io: true'")
        arguments.append(text)
    return String(Python.import_module("json").dumps(arguments, ensure_ascii=False))


def _read_reuse(entry: PythonObject, context: String, json_io: Bool, builtins: PythonObject) raises -> ReusePolicy:
    """`reuse: true`, or `reuse: {files: [...]}` with the files that the service reads besides its input."""
    var value = entry.get("reuse")
    if value is None:
        return ReusePolicy()
    var policy = ReusePolicy(True)
    if builtins.isinstance(value, builtins.bool):
        policy.enabled = Bool(value)
    elif builtins.isinstance(value, builtins.dict) and builtins.list(value) == Python.list("files"):
        var files = value["files"]
        if not builtins.isinstance(files, builtins.list) or len(files) == 0:
            raise Error("[Parser Error] " + context + " field 'reuse' key 'files' must be a non-empty list of paths")
        for i in range(len(files)):
            _ = _read_text(files[i], context + " field 'reuse' key 'files'", builtins)
        policy.files = String(Python.import_module("json").dumps(files, ensure_ascii=False))
    else:
        raise Error("[Parser Error] " + context + " field 'reuse' must be true, false or {files: [...]}")
    if policy.enabled and not json_io:
        raise Error("[Parser Error] " + context + " sets 'reuse' without 'json_io: true', so it has no result that could be reused")
    return policy^


def _read_seconds(entry: PythonObject, field: String, context: String, builtins: PythonObject) raises -> Int:
    """An optional duration as milliseconds, or 0 if it is not set."""
    var value = entry.get(field)
    if value is None:
        return 0
    if not builtins.isinstance(value, builtins.bool) and builtins.isinstance(
        value, Python.tuple(builtins.int, builtins.float)
    ):
        # Mojo would call int.__ge__ directly, which leaves the comparison with a float undecided.
        var compare = Python.import_module("operator")
        if Bool(py=compare.ge(value, 0.001)) and Bool(py=compare.le(value, 2_592_000)):
            return Int(py=builtins.round(value * 1000))
    raise Error(
        "[Parser Error] " + context + " field '" + field + "' must be a number of seconds from 0.001 to 2592000 (30 days)"
    )


def _read_run_policy(
    entry: PythonObject, context: String, builtins: PythonObject, defaults: RunPolicy = RunPolicy()
) raises -> RunPolicy:
    """The limits of a node. One that it leaves out comes from the defaults, and null lifts the default."""
    var policy = defaults.copy()
    if "timeout_seconds" in entry:
        policy.timeout_ms = _read_seconds(entry, "timeout_seconds", context, builtins)
    if "retry_delay_seconds" in entry:
        policy.retry_delay_ms = _read_seconds(entry, "retry_delay_seconds", context, builtins)
    if "max_attempts" in entry:
        var attempts = entry["max_attempts"]
        if attempts is None:
            policy.max_attempts = RunPolicy().max_attempts
        elif (
            builtins.isinstance(attempts, builtins.bool)
            or not builtins.isinstance(attempts, builtins.int)
            or not Bool(attempts >= 1)
            or not Bool(attempts <= 1000)
        ):
            raise Error("[Parser Error] " + context + " field 'max_attempts' must be an integer from 1 to 1000")
        else:
            policy.max_attempts = Int(py=attempts)
    if policy.max_attempts == 1 and policy.retry_delay_ms > 0:
        if entry.get("retry_delay_seconds") is not None:
            raise Error("[Parser Error] " + context + " sets 'retry_delay_seconds', but 'max_attempts: 1' allows no retry")
        policy.retry_delay_ms = 0  # The delay is a default that this node has no use for.
    return policy^


def _read_service_defaults(document: PythonObject, builtins: PythonObject) raises -> RunPolicy:
    """The limits that apply to every service of the workflow unless its node sets its own."""
    var defaults = document.get("service_defaults")
    if defaults is None:
        return RunPolicy()
    _require_mapping(defaults, "Field 'service_defaults'", builtins)
    for key in defaults:
        if String(key) not in ("timeout_seconds", "max_attempts", "retry_delay_seconds"):
            raise Error("[Parser Error] Field 'service_defaults' has an unknown key '" + String(key) + "'")
    return _read_run_policy(defaults, "Field 'service_defaults'", builtins)


def _check_edge_references(edges: List[Hyperedge], node_ids: List[Int]) raises:
    for i in range(len(edges)):
        var edge = edges[i].copy()
        var context = "[Parser Error] Hyperedge '" + edge.label + "' (ID " + String(edge.id) + ")"
        if len(edge.source_ids) == 0:
            raise Error(context + " has empty sources")
        if len(edge.destination_ids) == 0:
            raise Error(context + " has empty destinations")
        for j in range(len(edge.source_ids)):
            var id = edge.source_ids[j]
            if id not in node_ids:
                raise Error(context + " references unknown source node ID: " + String(id))
        for j in range(len(edge.destination_ids)):
            var id = edge.destination_ids[j]
            if id not in node_ids:
                raise Error(context + " references unknown destination node ID: " + String(id))


def _report_data_flow(nodes: List[WorkflowNode], edges: List[Hyperedge]):
    """
    Print which nodes pass JSON to each other. Both ends of a hyperedge need json_io, and nothing fails
    when only one has it, so warn about a node that asks for data but has no source that writes any.
    """
    var position = Dict[Int, Int]()
    for i in range(len(nodes)):
        position[nodes[i].id] = i
    for i in range(len(nodes)):
        if not nodes[i].json_io:
            continue
        var writers = String("")
        var silent = String("")
        for e in range(len(edges)):
            if nodes[i].id not in edges[e].destination_ids:
                continue
            for j in range(len(edges[e].source_ids)):
                var source = String(edges[e].source_ids[j])
                if nodes[position.get(edges[e].source_ids[j], i)].json_io:
                    writers += (", " if writers != "" else "") + source
                else:
                    silent += (", " if silent != "" else "") + source
        if writers != "":
            print("   -> Data: Node " + String(nodes[i].id) + " reads the JSON output of node(s) " + writers)
        elif silent != "":
            print(
                "   [Parser Warning] Node " + String(nodes[i].id) + " sets 'json_io' but receives no data: node(s) "
                + silent + " before it do not set it"
            )


struct WorkflowParser:
    """Loads and validates YAML workflow definitions."""

    var settings: Dict[String, String]  # Values that replace those of the file's parameters.
    var workflow_name: String  # Of the file that was loaded last, or the name of the file if it has none.

    def __init__(out self):
        self.settings = Dict[String, String]()
        self.workflow_name = ""

    def __init__(out self, settings: Dict[String, String]):
        self.settings = settings.copy()
        self.workflow_name = ""

    def _validate_image_name(self, image: String) raises:
        """
        Validates image name to ensure no malicious shell injection characters exist.
        """
        var forbidden = List[String]()
        forbidden.append(";")
        forbidden.append("&")
        forbidden.append("|")
        forbidden.append("`")
        forbidden.append("$")
        forbidden.append("(")
        forbidden.append(")")
        forbidden.append("<")
        forbidden.append(">")
        forbidden.append("\n")
        forbidden.append("\r")
        for i in range(len(forbidden)):
            if forbidden[i] in image:
                raise Error("[Parser Error] Malicious character '" + forbidden[i] + "' detected in image name: " + image)

    def _parse_nodes(self, document: PythonObject, path: String, builtins: PythonObject) raises -> List[WorkflowNode]:
        var entries = _read_section(document, "nodes", path, builtins)
        var nodes = List[WorkflowNode]()
        var seen_ids = List[Int]()
        var defaults = _read_service_defaults(document, builtins)
        var parameters = Parameters(document, self.settings)
        for i in range(len(entries)):
            var entry = entries[i]
            var context = "Node at index " + String(i)
            var id = _read_unique_id(entry, context, "Node", seen_ids, builtins)
            var name = _read_text(_require_field(entry, "name", context), context + " field 'name'", builtins)
            var platform = _read_text(entry.get("platform", ""), context + " field 'platform'", builtins)
            var image = _read_text(entry.get("image", ""), context + " field 'image'", builtins)
            var join_mode = _read_text(entry.get("join_mode", "ALL"), context + " field 'join_mode'", builtins).upper()
            var replay = entry.get("retry_on_worker_loss", False)
            if not builtins.isinstance(replay, builtins.bool):
                raise Error("[Parser Error] " + context + " field 'retry_on_worker_loss' must be true or false")
            var json_io = entry.get("json_io", False)
            if not builtins.isinstance(json_io, builtins.bool):
                raise Error("[Parser Error] " + context + " field 'json_io' must be true or false")
            if Bool(json_io) and (platform == "" or image == ""):
                raise Error("[Parser Error] " + context + " sets 'json_io' but has no platform and image to run")
            var names = builtins.set()
            var starting_input = entry.get("json_input")
            if len(parameters.values) > 0:  # Otherwise `${` is ordinary text, as it always was.
                starting_input = parameters.fill_in(starting_input, context + " field 'json_input'", names)
            var json_input = _read_json_input(starting_input, context, builtins)
            var arguments = _read_arguments(entry, context, parameters, names, builtins)
            var reuse = _read_reuse(entry, context, Bool(json_io), builtins)
            var json_fields = _read_json_fields(entry, context, builtins)
            var run_policy = _read_run_policy(entry, context, builtins, defaults)
            for setting in Python.list("timeout_seconds", "max_attempts", "retry_delay_seconds", "arguments"):
                if entry.get(setting) is not None and (platform == "" or image == ""):
                    raise Error("[Parser Error] " + context + " sets '" + String(setting) + "' but has no platform and image to run")
            if (json_input != "" or json_fields != "") and not Bool(json_io):
                var setting = String("json_input") if json_input != "" else String("json_fields")
                raise Error("[Parser Error] " + context + " sets '" + setting + "' without 'json_io: true'")

            var cpu = _read_amount(entry, "cpu", DEFAULT_CPU, context, builtins)
            var memory = _read_amount(entry, "memory", DEFAULT_MEMORY_MB, context, builtins)
            var bandwidth = _read_amount(entry, "bandwidth", DEFAULT_BANDWIDTH_MBPS, context, builtins)

            if join_mode != "ALL" and join_mode != "ANY":
                raise Error("[Parser Error] Unsupported join_mode '" + join_mode + "' for node ID " + String(id))
            if platform not in ("", "local", "docker", "singularity", "apptainer"):
                raise Error("[Parser Error] Unsupported platform '" + platform + "' for node ID " + String(id))

            self._validate_image_name(image)
            print("   -> Node " + String(id) + ": " + name + " [" + platform + "] " + image)
            nodes.append(WorkflowNode(
                id, name, platform, image, join_mode, Bool(replay), Bool(json_io), json_input, json_fields, run_policy,
                cpu, memory, bandwidth, arguments, parameters.describe(names), reuse,
            ))
        parameters.check_used()
        return nodes^

    def _parse_edges(self, document: PythonObject, path: String, builtins: PythonObject) raises -> List[Hyperedge]:
        var entries = _read_section(document, "edges", path, builtins)
        var edges = List[Hyperedge]()
        var seen_ids = List[Int]()
        for i in range(len(entries)):
            var entry = entries[i]
            var context = "Hyperedge at index " + String(i)
            var id = _read_unique_id(entry, context, "Hyperedge", seen_ids, builtins)
            var label = _read_text(_require_field(entry, "label", context), context + " field 'label'", builtins)
            var sources = List[Int]()
            var source_list = entry.get("sources")
            if source_list is not None:
                sources = _read_endpoints(source_list, context + " field 'sources'", builtins)
            else:
                var source = entry.get("source")
                if source is None:
                    raise Error("[Parser Error] " + context + " must provide 'source' or 'sources'")
                sources.append(_read_id(source, context + " field 'source'", builtins))

            var destination_list = _require_field(entry, "destinations", context)
            var destinations = _read_endpoints(destination_list, context + " field 'destinations'", builtins)
            var blocking = _read_blocking(entry, context, builtins)
            var feedback = _read_feedback(entry, context, builtins)
            print("   -> Hyperedge [" + label + "]: " + String(len(sources)) + " source(s) -> " + String(len(destinations)) + " destination(s)")
            edges.append(Hyperedge(
                id, label, sources, destinations, blocking, feedback,
                _read_goal(entry, context, builtins), _read_max_rounds(entry, context, builtins),
            ))
        return edges^

    def _parse_policy(self, document: PythonObject, builtins: PythonObject) raises -> String:
        var value = document.get("placement_policy")
        if value is None:
            return "LATENCY_FIRST"
        var policy = _read_text(value, "Field 'placement_policy'", builtins)
        if policy not in ("LATENCY_FIRST", "ENERGY_AWARE", "CARBON_AWARE", "COST_AWARE", "BALANCED_GREEN"):
            raise Error("[Parser Error] Unsupported placement_policy: " + policy)
        return policy^

    def load_nodes_from_yaml(mut self, yaml_path: String) raises -> List[WorkflowNode]:
        """Load node definitions, including their launch configuration."""
        print("[Parser] Loading nodes from: " + yaml_path)
        return self._parse_nodes(_read_yaml(yaml_path), yaml_path, Python.import_module("builtins"))

    def load_edges_from_yaml(mut self, yaml_path: String) raises -> List[Hyperedge]:
        """Load edges, optionally checking references against IDs declared in the same document."""
        print("[Parser] Loading edges from: " + yaml_path)
        var document = _read_yaml(yaml_path)
        var builtins = Python.import_module("builtins")
        var edges = self._parse_edges(document, yaml_path, builtins)
        if "nodes" in document:
            var entries = _read_section(document, "nodes", yaml_path, builtins)
            var node_ids = List[Int]()
            for i in range(len(entries)):
                _ = _read_unique_id(entries[i], "Node at index " + String(i), "Node", node_ids, builtins)
            _check_edge_references(edges, node_ids)
        return edges^

    def validate_edge_references(self, nodes: List[WorkflowNode], edges: List[Hyperedge]) raises:
        """Check that each endpoint of a programmatically created edge references a declared node."""
        var ids = List[Int]()
        for i in range(len(nodes)):
            ids.append(nodes[i].id)
        _check_edge_references(edges, ids)

    def load_policy_from_yaml(mut self, yaml_path: String) raises -> String:
        """Load the optional placement policy, defaulting to LATENCY_FIRST."""
        return self._parse_policy(_read_yaml(yaml_path), Python.import_module("builtins"))

    def load_from_yaml(mut self, yaml_path: String) raises -> Tuple[List[WorkflowNode], List[Hyperedge]]:
        """Load a complete workflow and cross-check graph references."""
        print("[Parser] Loading workflow from: " + yaml_path)
        var document = _read_yaml(yaml_path)
        var builtins = Python.import_module("builtins")
        var nodes = self._parse_nodes(document, yaml_path, builtins)
        var edges = self._parse_edges(document, yaml_path, builtins)
        self.validate_edge_references(nodes, edges)
        _report_data_flow(nodes, edges)
        return (nodes^, edges^)

    def load_with_policy_from_yaml(mut self, yaml_path: String) raises -> Tuple[List[WorkflowNode], List[Hyperedge], String]:
        """Load the graph and placement policy from a single document."""
        print("[Parser] Loading workflow from: " + yaml_path)
        var document = _read_yaml(yaml_path)
        var builtins = Python.import_module("builtins")
        var nodes = self._parse_nodes(document, yaml_path, builtins)
        var edges = self._parse_edges(document, yaml_path, builtins)
        self.validate_edge_references(nodes, edges)
        _report_data_flow(nodes, edges)
        var policy = self._parse_policy(document, builtins)
        self.workflow_name = _workflow_name(document, yaml_path)
        return (nodes^, edges^, policy^)
