"""A program that embeds the orchestrator. It reads one command per line and answers each with OK or ERROR."""

from std import sys
from std.python import Python
from src.controller.neo4j_orchestrator import Neo4jOrchestrator
from src.infra.parser import WorkflowParser


def _do(mut neo: Neo4jOrchestrator, command: String, value: String) raises -> String:
    if command == "load" or command == "replace":
        neo.initialize_workflow_from_yaml(value, replace=command == "replace")
    elif command == "join":
        return String(neo.join_workflow())
    elif command == "pass":
        return String(neo.run_orchestration_loop(value))
    elif command == "report":
        return String(neo.report_failed_nodes())
    elif command == "claim":
        var session = neo.driver.session()
        try:
            var record = neo.claim_next_ready_node(session, value)
            return String("none") if record is None else String(record["name"])
        finally:
            session.close()
    elif command == "swap":
        neo.hot_swap_from_yaml(value)
    elif command == "policy":
        neo.set_active_policy(value)
    elif command == "place":
        var parser = WorkflowParser()
        neo.place_workflow_on_topology(parser.load_nodes_from_yaml(value))
    elif command == "prune":
        var session = neo.driver.session()
        try:
            neo.prune_downstream(session, atol(value))
        finally:
            session.close()
    elif command == "close":
        neo.close()
    else:
        raise Error("Unknown command " + command)
    return "done"


def main() raises:
    var env = Python.import_module("os").environ
    var read = Python.import_module("sys").stdin.readline
    var emit = Python.import_module("builtins").print
    var neo = Neo4jOrchestrator(
        String(env["NEO4J_URI"]), String(env["NEO4J_USER"]), String(env["NEO4J_PASSWORD"]), atol(sys.argv()[1])
    )
    emit("ANSWER OK ready", flush=True)
    while True:
        var line = String(read()).strip()
        if line.byte_length() == 0:
            return
        var parts = Python.import_module("builtins").str(String(line)).partition(" ")
        try:
            emit("ANSWER OK", _do(neo, String(parts[0]), String(parts[2])), flush=True)
        except error:
            emit("ANSWER ERROR", String(error), flush=True)
