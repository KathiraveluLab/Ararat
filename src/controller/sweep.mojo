"""Runs a workflow once for every combination of some parameter values and compares the results."""

from std.collections import Dict, List
from std.python import Python, PythonObject
from src.controller.runner import RunOptions, RunResult, run
from src.core.feedback import detect_feedback_edges
from src.core.hyperedge import Hyperedge
from src.core.workflow_node import WorkflowNode
from src.infra.parser import WorkflowParser


def max_combinations() -> Int:
    return 1000


struct SweepAxis(Copyable, Movable):
    """One parameter and the values to try."""

    var name: String
    var values: List[String]

    def __init__(out self, text: String) raises:
        """Read `name=value,value,...`. The parser checks the name and the types."""
        var builtins = Python.import_module("builtins")
        var parts = PythonObject(text).partition("=")
        self.name = String(parts[0])
        self.values = List[String]()
        # A value with a comma needs quotes, as in a CSV file.
        var row = builtins.next(Python.import_module("csv").reader(Python.list(parts[2])), Python.list())
        for i in range(len(row)):
            var value = String(row[i])
            if value in self.values:
                raise Error("[Configuration Error] --sweep names the value '" + value + "' of '" + self.name + "' twice.")
            self.values.append(value)
        if self.name == "" or len(self.values) == 0:
            raise Error("[Configuration Error] --sweep requires <parameter>=<value>,<value>,... but got '" + text + "'.")


struct ReportField(Copyable, Movable):
    """A field of a node's JSON output, written as `<node ID>.<field>`."""

    var node_id: Int
    var field: String

    def __init__(out self, node_id: Int, field: String):
        self.node_id = node_id
        self.field = field

    def __init__(out self, text: String) raises:
        var parts = PythonObject(text).partition(".")
        self.field = String(parts[2])
        self.node_id = 0
        try:
            self.node_id = Int(py=Python.import_module("builtins").int(parts[0]))
        except:
            self.field = ""
        if self.field == "":
            raise Error("[Configuration Error] --report requires <node ID>.<field>, but got '" + text + "'.")

    def name(self) -> String:
        return String(self.node_id) + "." + self.field


def combine(axes: List[SweepAxis]) raises -> List[Dict[String, String]]:
    """All combinations. The last parameter changes fastest."""
    var combinations = List[Dict[String, String]]()
    combinations.append(Dict[String, String]())
    for a in range(len(axes)):
        var longer = List[Dict[String, String]]()
        for c in range(len(combinations)):
            if axes[a].name in combinations[c]:
                raise Error("[Configuration Error] --sweep names the parameter '" + axes[a].name + "' twice.")
            for v in range(len(axes[a].values)):
                var settings = combinations[c].copy()
                settings[axes[a].name] = axes[a].values[v]
                longer.append(settings^)
        if len(longer) > max_combinations():
            raise Error("[Configuration Error] The sweep has more than " + String(max_combinations()) + " combinations.")
        combinations = longer^
    return combinations^


def _check_fields(fields: List[ReportField], nodes: List[WorkflowNode]) raises:
    for f in range(len(fields)):
        var found = False
        for k in range(len(nodes)):
            found = found or (nodes[k].id == fields[f].node_id and nodes[k].json_io)
        if not found:
            raise Error("[Configuration Error] --report " + fields[f].name() + ": no node with this ID sets 'json_io: true'.")


def _last_nodes(nodes: List[WorkflowNode], edges: List[Hyperedge]) raises -> List[WorkflowNode]:
    """The json_io nodes whose output no later node reads. Their results are what a run is about."""
    var feedback_ids = detect_feedback_edges(edges)
    var found = List[WorkflowNode]()
    for k in range(len(nodes)):
        var last = nodes[k].json_io
        for e in range(len(edges)):
            if edges[e].id not in feedback_ids and nodes[k].id in edges[e].source_ids:
                last = False
        if last:
            found.append(nodes[k].copy())
    return found^


def _short_fields(last_nodes: List[WorkflowNode], results: List[RunResult]) raises -> List[ReportField]:
    """
    The numbers, booleans and short strings that these nodes wrote in any run. If a node declares json_fields,
    those are the ones that matter.
    """
    var builtins = Python.import_module("builtins")
    var fields = List[ReportField]()
    for i in range(len(last_nodes)):
        var id = last_nodes[i].id
        var declared = String(last_nodes[i].json_fields)
        var wanted = Python.import_module("json").loads(declared if declared != "" else "{}")
        var seen = Python.dict()  # Keeps the order.
        for r in range(len(results)):
            if id not in results[r].outputs:
                continue
            var output = Python.import_module("json").loads(results[r].outputs[id])
            if not builtins.isinstance(output, builtins.dict):
                continue
            for name in output:
                if len(wanted) > 0 and name not in wanted:
                    continue
                var value = output[name]
                var short_text = Bool(builtins.isinstance(value, builtins.str)) and len(value) <= 32
                if short_text or Bool(builtins.isinstance(value, Python.tuple(builtins.int, builtins.float))):
                    seen[name] = True
        for name in seen:
            if String(name) != "agent":  # The bundled agents only say who they are with it.
                fields.append(ReportField(id, String(name)))
    return fields^


def _read_value(result: RunResult, field: ReportField) raises -> String:
    """The value as JSON, but strings without quotes. `-` if the run has none."""
    var builtins = Python.import_module("builtins")
    var json = Python.import_module("json")
    if field.node_id not in result.outputs:
        return "-"
    var output = json.loads(result.outputs[field.node_id])
    if not builtins.isinstance(output, builtins.dict) or PythonObject(field.field) not in output:
        return "-"
    var value = output[PythonObject(field.field)]
    return String(value) if builtins.isinstance(value, builtins.str) else String(json.dumps(value, ensure_ascii=False))


def _print_table(rows: List[List[String]]):
    var widths = List[Int](length=len(rows[0]), fill=0)
    for r in range(len(rows)):
        for c in range(len(rows[r])):
            widths[c] = max(widths[c], rows[r][c].count_codepoints())
    for r in range(len(rows)):
        var line = String("")
        for c in range(len(rows[r])):
            line += "  " + rows[r][c] + " " * (widths[c] - rows[r][c].count_codepoints())
        print(line.rstrip())
        if r == 0:
            var rule = String("")
            for c in range(len(widths)):
                rule += "  " + "-" * widths[c]
            print(rule)


def _write_csv(path: String, rows: List[List[String]]) raises:
    var file = Python.import_module("builtins").open(path, "w", encoding="utf-8", newline="")
    try:
        var writer = Python.import_module("csv").writer(file)
        for r in range(len(rows)):
            var cells = Python.list()
            for c in range(len(rows[r])):
                cells.append(rows[r][c])
            writer.writerow(cells)
    finally:
        file.close()


def run_sweep(
    yaml_path: String, options: RunOptions, axes: List[SweepAxis], report: List[ReportField], csv_path: String
) raises -> Bool:
    """
    Run every combination in turn and print one table. A combination in which a node fails does not stop the
    others. Returns False if there was one.
    """
    options.check(yaml_path)
    var combinations = combine(axes)
    var last_nodes = List[WorkflowNode]()
    var runs = List[RunOptions]()
    # Find every mistake before the first service starts, not after hours.
    for c in range(len(combinations)):
        var run_options = options.copy()
        for item in combinations[c].items():
            if item.key in options.settings:
                raise Error("[Configuration Error] '" + item.key + "' is given with --set and with --sweep.")
            run_options.settings[item.key] = item.value
        var parser = WorkflowParser(run_options.settings)
        var graph = parser.load_from_yaml(yaml_path)
        _check_fields(report, graph[0])
        last_nodes = _last_nodes(graph[0], graph[1])
        runs.append(run_options^)
    if csv_path != "":
        _write_csv(csv_path, List[List[String]]())  # Fails now if the file cannot be written.

    # In Neo4j, the sweep holds the database from its first run to its last.
    var member = String(Python.import_module("uuid").uuid4())
    var results = List[RunResult]()
    for c in range(len(runs)):
        runs[c].member = member
        runs[c].more_follow = c + 1 < len(runs)
        runs[c].replace = options.replace and c == 0
        var title = "[Sweep] Run " + String(c + 1) + " of " + String(len(runs)) + ":"
        for a in range(len(axes)):
            title += " " + axes[a].name + "=" + combinations[c][axes[a].name]
        print("\n" + title)
        results.append(run(yaml_path, runs[c]))

    var fields = report.copy()
    if len(fields) == 0:
        fields = _short_fields(last_nodes, results)
    var rows = List[List[String]]()
    var header = List[String]()
    for a in range(len(axes)):
        header.append(axes[a].name)
    for f in range(len(fields)):
        header.append(fields[f].name())
    header.append("reused")
    header.append("result")
    rows.append(header^)
    var succeeded = True
    for c in range(len(results)):
        var row = List[String]()
        for a in range(len(axes)):
            row.append(combinations[c][axes[a].name])
        for f in range(len(fields)):
            row.append(_read_value(results[c], fields[f]))
        row.append(String(results[c].reused()) + " of " + String(results[c].completed()))
        row.append("ok" if results[c].succeeded else "failed")
        succeeded = succeeded and results[c].succeeded
        rows.append(row^)
    print("\n[Sweep] " + String(len(results)) + " runs of " + yaml_path)
    _print_table(rows)
    if csv_path != "":
        _write_csv(csv_path, rows)
        print("[Sweep] Wrote " + csv_path)
    return succeeded
