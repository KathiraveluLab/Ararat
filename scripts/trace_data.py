#!/usr/bin/env python3
"""
Shows which executions a node's JSON output was computed from, using the records in Neo4j.

    NEO4J_PASSWORD=... python3 scripts/trace_data.py --node 4            # the newest execution of node 4
    NEO4J_PASSWORD=... python3 scripts/trace_data.py --node 4 --verify   # also check the stored outputs
    NEO4J_PASSWORD=... python3 scripts/trace_data.py --node 4 --format dot | dot -Tsvg > lineage.svg
    python3 scripts/trace_data.py --node 4 --bundle run.zip                # from a file, without Neo4j

Each execution is drawn once. A loop shows up as a chain that goes back round by round, which --depth cuts.
"""

import argparse
import hashlib
import json
import os
import sys

RECORDS_QUERY = (
    "MATCH (r:ExecutionRecord) WHERE r.execution_id IS NOT NULL "
    "RETURN r.execution_id AS id, r.node_id AS node_id, r.node_name AS node_name, r.status AS status, "
    "r.worker_id AS worker_id, r.timestamp_utc AS timestamp_utc, r.json_sha256 AS json_sha256, "
    "r.json_bytes AS json_bytes, r.failure_reason AS failure_reason, r[$reused_from] AS reused_from, "
    "r[$host] AS host, r.policy AS policy, "
    "[(r)-[:USED]->(used:ExecutionRecord) | used.execution_id] AS used "
    "ORDER BY r.timestamp_utc, r.node_id"
)
OUTPUTS_QUERY = (
    "MATCH (n:ServiceNode) WHERE n.json_output IS NOT NULL "
    "RETURN n.id AS node_id, n.json_execution_id AS execution_id, n.json_output AS output ORDER BY n.id"
)


class TraceError(Exception):
    """The question cannot be answered from the records."""


class Lineage:
    """The execution records of a workflow and the JSON outputs they read from each other."""

    def __init__(self, records):
        self.records = {record["id"]: record for record in records}
        self.rounds = {}
        counts = {}
        for record in records:  # oldest first
            counts[record["node_id"]] = counts.get(record["node_id"], 0) + 1
            self.rounds[record["id"]] = counts[record["node_id"]]

    def execution_of(self, node_id, number=None):
        """The execution of a node with this number, counted from 1, or its newest one."""
        found = [record for record in self.records.values() if record["node_id"] == node_id]
        if not found:
            raise TraceError(f"Node {node_id} has no recorded execution.")
        if number is None:
            return found[-1]["id"]
        if not 1 <= number <= len(found):
            raise TraceError(f"Node {node_id} has {len(found)} recorded execution(s), so there is no number {number}.")
        return found[number - 1]["id"]

    def inputs_of(self, execution_id):
        used = [i for i in self.records[execution_id]["used"] if i in self.records]
        return sorted(used, key=lambda i: (self.records[i]["node_id"], self.rounds[i]))

    def walk(self, start, depth):
        """
        Yields (execution, level, state) from the start back to its inputs. The state is 'seen' for an
        execution that was already shown and 'cut' for one whose inputs lie beyond the depth.
        Uses a stack instead of recursion, because a loop can run for thousands of rounds.
        """
        seen = set()
        stack = [(start, 0)]
        while stack:
            execution_id, level = stack.pop()
            inputs = self.inputs_of(execution_id)
            if execution_id in seen and inputs:
                yield execution_id, level, "seen"
                continue
            if inputs and level >= depth:
                yield execution_id, level, "cut"
                continue
            seen.add(execution_id)
            yield execution_id, level, ""
            stack.extend((i, level + 1) for i in reversed(inputs))

    def label(self, execution_id):
        record = self.records[execution_id]
        return f"{record['node_name']} (node {record['node_id']}, run {self.rounds[execution_id]})"

    def detail(self, execution_id):
        """
        What the execution left behind: the size and digest of its JSON, or why it has none.
        Also where it was placed and by which policy, if the workflow was started with --place.
        """
        record = self.records[execution_id]
        host = f", on {record['host']} by {record['policy']}" if record.get("host") else ""
        if record["status"] != "COMPLETED":
            return f"failed: {record['failure_reason'] or 'unknown reason'}{host}"
        if not record["json_sha256"]:
            return f"no JSON output{host}"
        text = f"{record['json_bytes']} bytes, sha256 {record['json_sha256'][:12]}"
        return text + host + (f", reused from execution {record['reused_from']}" if record.get("reused_from") else "")


def format_text(lineage, start, depth):
    lines = []
    for execution_id, level, state in lineage.walk(start, depth):
        prefix = "   " * (level - 1) + "<- " if level else ""
        line = f"{prefix}{lineage.label(execution_id)}: {lineage.detail(execution_id)}"
        if state == "seen":
            line += " [inputs shown above]"
        elif state == "cut":
            line += f" [older inputs left out, raise --depth above {depth}]"
        lines.append(line)
    return "\n".join(lines)


def format_json(lineage, start, depth):
    executions = {}
    for execution_id, _, state in lineage.walk(start, depth):
        if execution_id in executions and state != "":
            continue
        record = lineage.records[execution_id]
        executions[execution_id] = {
            "execution": execution_id,
            "node_id": record["node_id"],
            "node_name": record["node_name"],
            "run": lineage.rounds[execution_id],
            "status": record["status"],
            "worker_id": record["worker_id"],
            "timestamp_utc": record["timestamp_utc"],
            "json_sha256": record["json_sha256"],
            "json_bytes": record["json_bytes"],
            "reused_from": record.get("reused_from") or None,
            "host": record.get("host"),
            "policy": record["policy"] if record.get("host") else None,
            "used": lineage.inputs_of(execution_id),
            "inputs_left_out": state == "cut",
        }
    return json.dumps({"start": start, "executions": list(executions.values())}, indent=2)


def format_dot(lineage, start, depth):
    """A Graphviz graph with an arrow from each execution to those that read its output."""
    def quote(text):
        return '"' + text.replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n") + '"'

    lines = ["digraph lineage {", "  rankdir=LR;", "  node [shape=box];"]
    drawn = set()
    for execution_id, _, state in lineage.walk(start, depth):
        if execution_id not in drawn:
            drawn.add(execution_id)
            text = f"{lineage.label(execution_id)}\n{lineage.detail(execution_id)}"
            lines.append(f"  {quote(execution_id)} [label={quote(text)}];")
        if state == "":
            lines += [f"  {quote(used)} -> {quote(execution_id)};" for used in lineage.inputs_of(execution_id)]
    return "\n".join(lines + ["}"])


def verify_outputs(lineage, outputs):
    """
    Compares each stored output with the digest in the record of the execution that wrote it.
    Neo4j keeps only the newest output of a node, so older executions cannot be checked.
    Returns (lines to print, whether every output matches).
    """
    lines = []
    matches = True
    for row in outputs:
        record = lineage.records.get(row["execution_id"])
        if record is None:
            verdict = "has no execution record"
        elif hashlib.sha256(row["output"].encode("utf-8")).hexdigest() != record["json_sha256"]:
            verdict = "does NOT match its execution record"
        else:
            lines.append(f"Node {row['node_id']}: stored output matches {lineage.label(record['id'])}")
            continue
        matches = False
        lines.append(f"Node {row['node_id']}: stored output {verdict}")
    return lines or ["No JSON outputs are stored."], matches


def positive_int(text):
    value = int(text)
    if value < 1:
        raise argparse.ArgumentTypeError("must be at least 1")
    return value


def read_bundle(path):
    """The records of a bundle that scripts/run_bundle.py packed. Reading it already checks its outputs."""
    sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))
    from scripts.run_bundle import BundleError, Run

    try:
        return Run(path).records()
    except (BundleError, KeyError, OSError) as error:
        reason = "It does not say which execution wrote what." if isinstance(error, KeyError) else error
        raise TraceError(f"Cannot read {path}: {reason}") from error


def read_neo4j(password, with_outputs):
    """The records in Neo4j and, if asked for, the stored outputs."""
    from neo4j import GraphDatabase

    uri = os.getenv("NEO4J_URI", "bolt://localhost:7687")
    with GraphDatabase.driver(uri, auth=(os.getenv("NEO4J_USER", "neo4j"), password)) as driver:
        with driver.session() as session:
            # One transaction, so a node that finishes in between cannot make a valid output look changed.
            with session.begin_transaction() as tx:
                outputs = [dict(row) for row in tx.run(OUTPUTS_QUERY)] if with_outputs else []
                return [dict(row) for row in tx.run(RECORDS_QUERY, reused_from="reused_from", host="host")], outputs


def main(argv=None):
    parser = argparse.ArgumentParser(description="Trace which executions a node's JSON output came from")
    parser.add_argument("--node", type=int, required=True, help="ID of the node to start from")
    parser.add_argument("--run", type=positive_int, help="Which execution of the node, counted from 1 (default: newest)")
    parser.add_argument("--depth", type=positive_int, default=12, help="How many steps to go back (default: 12)")
    parser.add_argument("--format", choices=("text", "json", "dot"), default="text")
    parser.add_argument("--verify", action="store_true",
                        help="Check the stored outputs against their records and exit with 1 if one differs")
    parser.add_argument("--bundle", metavar="FILE", help="Read a run packed by scripts/run_bundle.py instead of Neo4j")
    args = parser.parse_args(argv)
    if args.bundle and args.verify:
        parser.error("--verify checks the outputs in Neo4j. Use scripts/run_bundle.py verify for a bundle.")
    password = os.getenv("NEO4J_PASSWORD", "")
    if not password and not args.bundle:
        parser.error("NEO4J_PASSWORD must be set.")

    try:
        records, outputs = (read_bundle(args.bundle), []) if args.bundle else read_neo4j(password, args.verify)
        lineage = Lineage(records)
        start = lineage.execution_of(args.node, args.run)
    except TraceError as error:
        print(error, file=sys.stderr)
        return 2
    formatter = {"text": format_text, "json": format_json, "dot": format_dot}[args.format]
    print(formatter(lineage, start, args.depth))
    if not args.verify:
        return 0
    lines, matches = verify_outputs(lineage, outputs)
    # Keep stdout valid JSON or DOT.
    print("\n".join(lines), file=sys.stdout if args.format == "text" else sys.stderr)
    return 0 if matches else 1


if __name__ == "__main__":
    sys.exit(main())
