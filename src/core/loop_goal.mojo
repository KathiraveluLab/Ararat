from std.collections import Dict, List
from std.python import Python, PythonObject
from src.core.hyperedge import Hyperedge


# A feedback hyperedge can say when its loop is done:
#
#     until: {field: relative_error, at_most: 0.01}   # checked after every round
#     max_rounds: 20                                  # ends the loop in any case
#
# `settles_within: 0.5` is met once the field changed by no more than that since the round before.
# Hyperedge.until holds the mapping as JSON text. scripts/northbound_api.py applies the same rules.


def _json_kind(value: PythonObject) raises -> String:
    """The json_fields type of a value that a goal can compare, or an empty string."""
    var builtins = Python.import_module("builtins")
    if builtins.isinstance(value, builtins.bool):  # Before number, because a Python bool is also an int.
        return "boolean"
    if builtins.isinstance(value, builtins.str):
        return "string"
    if builtins.isinstance(value, Python.tuple(builtins.int, builtins.float)):
        try:
            if Bool(Python.import_module("math").isfinite(value)):
                return "number"
        except:
            pass  # An integer too large for a float.
    return ""


def _compares(left: PythonObject, operation: String, right: PythonObject) raises -> Bool:
    """
    Compare as Python does. `left <= right` would call int.__le__ directly, which leaves the comparison
    of a whole number with a decimal undecided, and Bool() of that ends the program.
    """
    var operator = Python.import_module("operator")
    if operation == "<=":
        return Bool(py=operator.le(left, right))
    return Bool(py=operator.eq(left, right))


def goal_problem(goal: PythonObject) raises -> String:
    """What is wrong with an `until` mapping by itself, or an empty string."""
    var builtins = Python.import_module("builtins")
    if not builtins.isinstance(goal, builtins.dict):
        return "'until' must be a mapping such as {field: error, at_most: 0.01}"
    for key in goal:
        if String(key) not in ("node", "field", "at_least", "at_most", "equals", "settles_within"):
            return "'until' has an unknown key '" + String(key) + "'"
    var field = goal.get("field")
    if not builtins.isinstance(field, builtins.str) or String(field) == "":
        return "'until' must name the output field to check in 'field'"
    if "node" in goal and (
        builtins.isinstance(goal["node"], builtins.bool) or not builtins.isinstance(goal["node"], builtins.int)
    ):
        return "'until' must give 'node' as an integer node ID"
    var has_limit = "at_least" in goal or "at_most" in goal or "settles_within" in goal
    if has_limit == ("equals" in goal):
        return "'until' needs either 'equals' or at least one of 'at_least', 'at_most' and 'settles_within'"
    if "equals" in goal:
        return "" if _json_kind(goal["equals"]) != "" else "'until' must give 'equals' as a number, string or boolean"
    for key in Python.list("at_least", "at_most", "settles_within"):
        if key in goal and _json_kind(goal[key]) != "number":
            return "'until' must give '" + String(key) + "' as a number"
    if "at_least" in goal and "at_most" in goal and not _compares(goal["at_least"], "<=", goal["at_most"]):
        return "'until' can never be met: 'at_least' is above 'at_most'"
    if "settles_within" in goal and not _compares(PythonObject(0), "<=", goal["settles_within"]):
        return "'until' can never be met: 'settles_within' is below 0"
    return ""


def check_loop_goals(edges: List[Hyperedge], feedback_ids: List[Int], json_fields: Dict[Int, String]) raises:
    """
    Check the goals of a whole graph, so that a goal which can never be read is rejected when the
    workflow is loaded and not after hours of rounds. json_fields maps every node ID to what the
    node declares. A declared field is checked in every output, so it is there when a round ends.
    """
    var json = Python.import_module("json")
    for i in range(len(edges)):
        if edges[i].until == "" and edges[i].max_rounds == 0:
            continue
        var context = "Hyperedge '" + edges[i].label + "' (ID " + String(edges[i].id) + ")"
        if edges[i].max_rounds < 0:
            raise Error(context + ": 'max_rounds' must be at least 1")
        if edges[i].id not in feedback_ids:
            raise Error(
                context + " sets 'until' or 'max_rounds' but does not close a loop. Set them on the feedback hyperedge."
            )
        if edges[i].until == "":
            continue
        var goal = json.loads(edges[i].until)
        var problem = goal_problem(goal)
        if problem != "":
            raise Error(context + ": " + problem)
        if "node" not in goal and len(edges[i].source_ids) > 1:
            raise Error(context + " has several sources, so 'until' must say which one to check in 'node'")
        var node = goal_node(edges[i])
        if not edges[i].has_source(node):
            raise Error(context + ": 'until' checks node " + String(node) + ", which is not a source of this hyperedge")
        var field = String(goal["field"])
        var declared = json_fields.get(node, "")
        var kind = String("")
        if declared != "":
            kind = String(json.loads(declared).get(field, ""))
        if kind == "":
            raise Error(context + ": 'until' checks '" + field + "', which node " + String(node) + " does not declare in 'json_fields'")
        var expected = _json_kind(goal["equals"]) if "equals" in goal else String("number")
        if kind != expected:
            raise Error(context + ": 'until' compares '" + field + "' with a " + expected + ", but its type is " + kind)


def goal_node(edge: Hyperedge) raises -> Int:
    """The source whose output decides whether the loop is done."""
    var goal = Python.import_module("json").loads(edge.until)
    return Int(py=goal["node"]) if "node" in goal else edge.source_id


def goal_met(until: String, output: String, previous: String = "") raises -> Bool:
    """Whether the output reaches the goal. `previous` is the field of the round before as JSON text, if there was one."""
    var json = Python.import_module("json")
    var goal = json.loads(until)
    var value = json.loads(output)[goal["field"]]
    if "equals" in goal:
        return _json_kind(value) == _json_kind(goal["equals"]) and _compares(value, "==", goal["equals"])
    if "settles_within" in goal:
        if previous == "" or not _compares(_change(value, previous), "<=", goal["settles_within"]):
            return False
    return ("at_least" not in goal or _compares(goal["at_least"], "<=", value)) and (
        "at_most" not in goal or _compares(value, "<=", goal["at_most"])
    )


def _change(value: PythonObject, previous: String) raises -> PythonObject:
    """How far a number moved since the round before. Not a number, which meets no goal, if that cannot be told."""
    var builtins = Python.import_module("builtins")
    try:
        var before = Python.import_module("json").loads(previous)
        return builtins.abs(builtins.float(Python.import_module("operator").sub(value, before)))
    except:
        return builtins.float("nan")  # An integer too large for a float.


def checked_value(until: String, output: String) raises -> String:
    """The field that the goal checks, as JSON text."""
    var json = Python.import_module("json")
    return String(json.dumps(json.loads(output)[json.loads(until)["field"]], ensure_ascii=False))


def describe_value(until: String, output: String, previous: String = "") raises -> String:
    """The checked field as the service wrote it, for example `error = 0.004`, and its change if the goal is about that."""
    var builtins = Python.import_module("builtins")
    var goal = Python.import_module("json").loads(until)
    var value = checked_value(until, output)
    var text = String(goal["field"]) + " = " + String(builtins.str(value)[:80])
    if "settles_within" in goal and previous != "":
        var number = Python.import_module("json").loads(value)
        text += ", which changed by " + String(builtins.format(_change(number, previous), ".3g"))
    return text


struct LoopProgress(Copyable, Movable):
    """How far the loop of one feedback hyperedge has come."""

    var rounds: Int  # Rounds that all sources of the hyperedge have completed.
    var ended: String  # Why the loop does not start another round, or "" while it goes on.
    var last_value: String  # The checked field of the last round as JSON text, or "" before the first.

    def __init__(out self, rounds: Int = 0, ended: String = "", last_value: String = ""):
        self.rounds = rounds
        self.ended = ended
        self.last_value = last_value

    def finish_round(mut self, until: String, max_rounds: Int, output: String) raises:
        """Count a round and decide whether it was the last. `output` is only read if there is a goal."""
        self.rounds += 1
        self.ended = ""
        var previous = self.last_value
        if until != "":
            self.last_value = checked_value(until, output)
        if until != "" and goal_met(until, output, previous):
            self.ended = "reached its goal with " + describe_value(until, output, previous)
        elif max_rounds > 0 and self.rounds >= max_rounds:
            self.ended = "stopped at the limit of " + String(max_rounds)
            if until != "":
                self.ended += " without reaching its goal (" + describe_value(until, output, previous) + ")"

    def describe(self, label: String) -> String:
        return "Loop " + label + ": " + String(self.rounds) + " round(s), " + (
            self.ended if self.ended != "" else "not done yet"
        )
