#!/usr/bin/env python3
"""
Lightweight Northbound HTTP Control Interface for Ararat.
Exposes REST endpoints backed by Neo4j to inspect live DHG topologies
and commit atomic zero-downtime hyperedge hot-swaps at runtime.

Usage:
    NEO4J_PASSWORD=araratbench python3 scripts/northbound_api.py --port 8080
"""

import argparse
import datetime
import hashlib
import hmac
import json
import math
import os
import re
import sys
import threading
import time
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import cast


@dataclass(frozen=True)
class NorthboundLimits:
    workers: int = 16
    request_timeout: float = 15.0
    max_body_bytes: int = 1024 * 1024

    def __post_init__(self):
        if type(self.workers) is not int or self.workers < 1:
            raise ValueError("--workers must be a positive integer.")
        if type(self.request_timeout) not in (int, float) or not 0 < self.request_timeout < threading.TIMEOUT_MAX:
            raise ValueError("--request-timeout must be a positive, finite socket timeout in seconds.")
        if type(self.max_body_bytes) is not int or not 1 <= self.max_body_bytes <= sys.maxsize:
            raise ValueError("--max-body-bytes must be a positive integer supported by the platform.")


DEFAULT_LIMITS = NorthboundLimits()


class NorthboundServer(ThreadingHTTPServer):
    """Run independent requests concurrently, up to the configured connection limit."""

    # ThreadingMixIn.server_close() drains non-daemon workers before the driver closes.
    daemon_threads = False
    _busy_body = b'{"error": "Northbound API is busy. Retry later."}'
    _busy_reply = (
        b"HTTP/1.0 503 Service Unavailable\r\n"
        b"Content-Type: application/json\r\n"
        b"Content-Length: " + str(len(_busy_body)).encode("ascii") + b"\r\n"
        b"Connection: close\r\n\r\n" + _busy_body
    )

    def __init__(self, address, driver, api_token=None, *, limits=DEFAULT_LIMITS):
        self._limits = limits
        self._workers = threading.BoundedSemaphore(limits.workers)
        handler = make_handler(driver, api_token, max_body_bytes=limits.max_body_bytes)
        super().__init__(address, handler)

    def get_request(self):
        request, address = super().get_request()
        try:
            request.settimeout(self._limits.request_timeout)
        except OSError:
            request.close()
            raise
        return request, address

    def process_request(self, request, client_address):
        if not self._workers.acquire(blocking=False):
            # A busy response must never leave the accept loop waiting on a client.
            try:
                request.setblocking(False)
                request.sendall(self._busy_reply)
            except OSError:
                pass
            finally:
                self.shutdown_request(request)
            return
        try:
            super().process_request(request, client_address)
        except BaseException:
            self._workers.release()
            raise

    def process_request_thread(self, request, client_address):
        try:
            super().process_request_thread(request, client_address)
        finally:
            self._workers.release()


def check_bearer_auth(headers, api_token):
    """
    Verifies optional Bearer token authentication using constant-time hmac.compare_digest.
    When api_token is None or empty, authentication is disabled for local loopback dev runs.
    """
    if not api_token:
        return True
    auth = headers.get("Authorization", "")
    if not auth.startswith("Bearer "):
        return False
    # Strip ASCII whitespace only: str.strip() also removes \xa0 and \x85, which can end a UTF-8 token.
    provided = auth[len("Bearer "):].strip(" \t\r\n")
    # hmac.compare_digest raises TypeError on str values with non-ASCII characters, so compare bytes.
    # http.server decodes header bytes as latin-1, so encoding back gives the bytes the client sent.
    try:
        sent = provided.encode("latin-1")
    except UnicodeEncodeError:
        sent = provided.encode("utf-8", "surrogateescape")
    # Clients send a non-ASCII token as UTF-8 (curl) or as latin-1 (Python's http.client).
    expected = [api_token.encode("utf-8", "surrogateescape")]
    try:
        expected.append(api_token.encode("latin-1"))
    except UnicodeEncodeError:
        pass
    matches = [hmac.compare_digest(sent, candidate) for candidate in expected]
    return any(matches)


VALID_POLICIES = (
    "LATENCY_FIRST",
    "ENERGY_AWARE",
    "CARBON_AWARE",
    "COST_AWARE",
    "BALANCED_GREEN",
)


def validate_policy_payload(payload):
    """
    Validates a Northbound POST /policy JSON payload.
    Returns (True, None) on success or (False, error_message) on failure.
    """
    if not isinstance(payload, dict) or "policy" not in payload:
        return False, "Payload must be a JSON object containing a 'policy' string."
    policy = payload["policy"]
    if not isinstance(policy, str) or policy not in VALID_POLICIES:
        return False, f"Unsupported policy '{policy}'. Expected one of {VALID_POLICIES}."
    for w_key in ("lambda_w", "mu_w", "eta_w", "carbon_w", "kappa_w"):
        if w_key in payload:
            val = payload[w_key]
            if isinstance(val, bool) or not isinstance(val, (int, float)) or val < 0:
                return False, f"Weight '{w_key}' must be a non-negative number."
            try:
                finite = math.isfinite(val)
            except OverflowError:  # an int too large to convert to float
                finite = False
            if not finite:
                return False, f"Weight '{w_key}' must be a finite number."
    return True, None


def get_policy_neo4j(driver):
    """
    Retrieves the active placement policy from Neo4j, defaulting to LATENCY_FIRST.
    """
    t0 = time.perf_counter_ns()
    with driver.session() as session:
        rec = session.run(
            "MATCH (p:ControlPolicy {id: 'active'}) "
            "RETURN p.policy AS policy, p.lambda_w AS lambda_w, p.mu_w AS mu_w, "
            "p.eta_w AS eta_w, p.carbon_w AS carbon_w, p.kappa_w AS kappa_w"
        ).single()
    latency_ms = round((time.perf_counter_ns() - t0) / 1e6, 3)
    if rec is None:
        return {
            "policy": "LATENCY_FIRST",
            "lambda_w": 0.5,
            "mu_w": 0.01,
            "eta_w": 0.0,
            "carbon_w": 0.0,
            "kappa_w": 0.0,
            "latency_ms": latency_ms,
        }
    out = dict(rec)
    out["latency_ms"] = latency_ms
    return out


def set_policy_neo4j(driver, policy, weights=None):
    """
    Persists the active placement policy in Neo4j in a single atomic transaction.
    """
    w = weights or {}
    defaults = {
        "LATENCY_FIRST": (0.5, 0.01, 0.0, 0.0, 0.0),
        "ENERGY_AWARE": (0.5, 0.01, 3.0, 0.0, 0.0),
        "CARBON_AWARE": (0.5, 0.01, 0.0, 10.0, 0.0),
        "COST_AWARE": (0.5, 0.01, 0.0, 0.0, 350.0),
        "BALANCED_GREEN": (0.5, 0.01, 2.5, 5.0, 120.0),
    }[policy]
    params = {
        "policy": policy,
        "lambda_w": float(w.get("lambda_w", defaults[0])),
        "mu_w": float(w.get("mu_w", defaults[1])),
        "eta_w": float(w.get("eta_w", defaults[2])),
        "carbon_w": float(w.get("carbon_w", defaults[3])),
        "kappa_w": float(w.get("kappa_w", defaults[4])),
    }
    t0 = time.perf_counter_ns()
    with driver.session() as session:
        session.run(
            "MERGE (p:ControlPolicy {id: 'active'}) "
            "SET p.policy = $policy, p.lambda_w = $lambda_w, p.mu_w = $mu_w, "
            "p.eta_w = $eta_w, p.carbon_w = $carbon_w, p.kappa_w = $kappa_w",
            **params,
        ).consume()
    latency_ms = round((time.perf_counter_ns() - t0) / 1e6, 3)
    params["latency_ms"] = latency_ms
    params["status"] = "updated"
    return params


INT64_MIN, INT64_MAX = -(2 ** 63), 2 ** 63 - 1


def _json_kind(value):
    """The json_fields type of a value that a loop goal can compare, or None."""
    if isinstance(value, bool):  # Before number, because a Python bool is also an int.
        return "boolean"
    if isinstance(value, str):
        return "string"
    if isinstance(value, (int, float)):
        try:
            return "number" if math.isfinite(value) else None
        except OverflowError:
            pass  # An integer too large for a float.
    return None


def goal_problem(goal):
    """
    What is wrong with an `until` object by itself, or None.
    Must stay consistent with goal_problem in src/core/loop_goal.mojo.
    """
    if not isinstance(goal, dict):
        return "'until' must be a mapping such as {field: error, at_most: 0.01}"
    for key in goal:
        if key not in ("node", "field", "at_least", "at_most", "equals", "settles_within"):
            return f"'until' has an unknown key '{key}'"
    if not isinstance(goal.get("field"), str) or not goal["field"]:
        return "'until' must name the output field to check in 'field'"
    if "node" in goal and type(goal["node"]) is not int:
        return "'until' must give 'node' as an integer node ID"
    if bool(goal.keys() & {"at_least", "at_most", "settles_within"}) == ("equals" in goal):
        return "'until' needs either 'equals' or at least one of 'at_least', 'at_most' and 'settles_within'"
    if "equals" in goal:
        return None if _json_kind(goal["equals"]) else "'until' must give 'equals' as a number, string or boolean"
    for key in ("at_least", "at_most", "settles_within"):
        if key in goal and _json_kind(goal[key]) != "number":
            return f"'until' must give '{key}' as a number"
    if "at_least" in goal and "at_most" in goal and goal["at_least"] > goal["at_most"]:
        return "'until' can never be met: 'at_least' is above 'at_most'"
    if goal.get("settles_within", 0) < 0:
        return "'until' can never be met: 'settles_within' is below 0"
    return None


def check_loop_goals(edges, feedback_ids, json_fields):
    """
    Raises ValueError for a goal that could never be checked. `json_fields` maps each node ID to the
    fields the node declares. Must stay consistent with check_loop_goals in src/core/loop_goal.mojo.
    """
    for edge in edges:
        goal = edge.get("until")
        if goal is None and edge.get("max_rounds") is None:
            continue
        context = f"Hyperedge '{edge['label']}' (ID {edge['id']})"
        if edge["id"] not in feedback_ids:
            raise ValueError(
                f"{context} sets 'until' or 'max_rounds' but does not close a loop. Set them on the feedback hyperedge."
            )
        if goal is None:
            continue
        sources = _edge_sources(edge)
        if "node" not in goal and len(sources) > 1:
            raise ValueError(f"{context} has several sources, so 'until' must say which one to check in 'node'")
        node, field = goal.get("node", sources[0]), goal["field"]
        if node not in sources:
            raise ValueError(f"{context}: 'until' checks node {node}, which is not a source of this hyperedge")
        kind = json_fields.get(node, {}).get(field)
        if kind is None:
            raise ValueError(f"{context}: 'until' checks '{field}', which node {node} does not declare in 'json_fields'")
        expected = _json_kind(goal["equals"]) if "equals" in goal else "number"
        if kind != expected:
            raise ValueError(f"{context}: 'until' compares '{field}' with a {expected}, but its type is {kind}")


def validate_hotswap_payload(payload, valid_node_ids=None):
    """
    Validates a Northbound POST /hotswap JSON payload.
    Returns (True, None) on success or (False, error_message) on failure.
    """
    if not isinstance(payload, dict) or "edges" not in payload:
        return False, "Payload must be a JSON object containing an 'edges' list."
    edges = payload["edges"]
    if not isinstance(edges, list):
        return False, "'edges' must be a list."
    valid_set = set(valid_node_ids) if valid_node_ids is not None else None
    seen_ids = set()
    for idx, edge in enumerate(edges):
        if not isinstance(edge, dict):
            return False, f"Edge at index {idx} must be an object."
        for req in ("id", "label", "destinations"):
            if req not in edge:
                return False, f"Edge at index {idx} is missing required field '{req}'."
        if not isinstance(edge["label"], str):
            return False, f"Edge at index {idx} field 'label' must be a string."
        has_sources = "sources" in edge and edge["sources"] is not None
        has_source = "source" in edge and edge["source"] is not None
        if not has_sources and not has_source:
            return False, f"Edge at index {idx} must provide integer 'source' or non-empty list 'sources'."
        if not isinstance(edge["id"], int) or isinstance(edge["id"], bool):
            return False, f"Edge at index {idx} must have integer 'id'."
        # Neo4j stores 64-bit integers; the driver raises OverflowError on anything larger.
        if not INT64_MIN <= edge["id"] <= INT64_MAX:
            return False, f"Edge at index {idx} field 'id' must be a signed 64-bit integer."
        if has_sources:
            srcs = edge["sources"]
            if not isinstance(srcs, list) or len(srcs) == 0 or not all(isinstance(s, int) and not isinstance(s, bool) for s in srcs):
                return False, f"Edge at index {idx} must have a non-empty list of integer 'sources'."
        else:
            if not isinstance(edge["source"], int) or isinstance(edge["source"], bool):
                return False, f"Edge at index {idx} must have integer 'source'."
            srcs = [edge["source"]]
        if edge["id"] in seen_ids:
            return False, f"Duplicate hyperedge id: {edge['id']}."
        seen_ids.add(edge["id"])
        if edge.get("is_feedback") is not None and not isinstance(edge["is_feedback"], bool):
            return False, f"Edge at index {idx} must have boolean 'is_feedback' when provided."
        if "is_blocking" in edge:
            blk = edge["is_blocking"]
            # bool() would turn any other value, even "false", into a blocking or non-blocking edge.
            if not (isinstance(blk, bool) or (type(blk) is int and blk in (0, 1))):
                return False, f"Edge at index {idx} must have 'is_blocking' set to true/false or 1/0 when provided."
        if edge.get("until") is not None:
            problem = goal_problem(edge["until"])
            if problem:
                return False, f"Edge at index {idx}: {problem}."
        rounds = edge.get("max_rounds")
        if rounds is not None and (type(rounds) is not int or not 1 <= rounds <= INT64_MAX):
            return False, f"Edge at index {idx} must have 'max_rounds' set to an integer of at least 1 when provided."
        dests = edge["destinations"]
        if not isinstance(dests, list) or len(dests) == 0 or not all(isinstance(d, int) and not isinstance(d, bool) for d in dests):
            return False, f"Edge at index {idx} must have a non-empty list of integer 'destinations'."
        # The YAML loader rejects repeated endpoints too; here they would create duplicate relationships.
        for field, ids in (("sources", srcs), ("destinations", dests)):
            seen_nodes = set()
            for node_id in ids:
                if node_id in seen_nodes:
                    return False, f"Edge at index {idx} field '{field}' contains duplicate node ID: {node_id}."
                seen_nodes.add(node_id)
        if valid_set is not None:
            for s in srcs:
                if s not in valid_set:
                    return False, f"Edge at index {idx} references unknown source node ID: {s}."
            for d in dests:
                if d not in valid_set:
                    return False, f"Edge at index {idx} references unknown destination node ID: {d}."
    return True, None


def _edge_sources(edge):
    return edge["sources"] if edge.get("sources") is not None else [edge["source"]]


def _check_true_flags(edges):
    """
    Raises ValueError if an edge marked is_feedback=True is not part of a loop, i.e. none of its
    destinations leads back to one of its sources.
    """
    neighbours = {}
    for e in edges:
        for s in _edge_sources(e):
            neighbours.setdefault(s, []).extend(e["destinations"])
    for e in edges:
        if e.get("is_feedback") is not True:
            continue
        reached = set(e["destinations"])
        to_visit = list(reached)
        while to_visit:
            for nxt in neighbours.get(to_visit.pop(), []):
                if nxt not in reached:
                    reached.add(nxt)
                    to_visit.append(nxt)
        if reached.isdisjoint(_edge_sources(e)):
            raise ValueError(f"Hyperedge {e['id']} has 'is_feedback' set to true but is not part of a loop.")


def _find_back_edges(edges, feedback):
    """
    Runs one DFS over the workflow, ignoring the edges already in 'feedback'.
    Returns (back_edges, replacements): the unflagged edges that close a loop, and the edges to
    use instead when a loop closes on an edge marked is_feedback=False.
    Uses a stack instead of recursion so long workflows do not hit the recursion limit.
    """
    WHITE, GREY, BLACK = 0, 1, 2  # unvisited, on current path, done
    neighbours = {}
    in_degree = {}
    for e in edges:
        sources = _edge_sources(e)
        for n in sources + e["destinations"]:
            neighbours.setdefault(n, [])
            in_degree.setdefault(n, 0)
        if e["id"] in feedback:
            continue
        for s in sources:
            for d in e["destinations"]:
                neighbours[s].append((d, e))
                in_degree[d] += 1

    state = {n: WHITE for n in neighbours}
    back_edges = set()
    replacements = set()

    def replace_false_edge(loop):
        """Picks the nearest unflagged edge, walking back along the loop."""
        if any(e["id"] in replacements for e in loop):
            return
        for e in reversed(loop):
            if e.get("is_feedback") is None:
                replacements.add(e["id"])
                return
        raise ValueError("A loop has 'is_feedback' set to false on every edge, so it can never start.")

    entries = sorted(n for n in in_degree if in_degree[n] == 0)
    for start in entries + sorted(state):
        if state[start] != WHITE:
            continue
        state[start] = GREY
        path = [start]  # nodes on the current path
        path_edges = []  # path_edges[k] leads from path[k] to path[k + 1]
        arrows = [iter(neighbours[start])]  # arrows still to check for each node on the path
        while path:
            nxt, e = next(arrows[-1], (None, None))
            if e is None:  # every arrow of this node is checked
                state[path.pop()] = BLACK
                arrows.pop()
                if path_edges:
                    path_edges.pop()
            elif state[nxt] == GREY:
                if e.get("is_feedback") is None:
                    back_edges.add(e["id"])
                else:
                    replace_false_edge(path_edges[path.index(nxt):])
            elif state[nxt] == WHITE:
                state[nxt] = GREY
                path.append(nxt)
                path_edges.append(e)
                arrows.append(iter(neighbours[nxt]))
    return back_edges, replacements


def detect_feedback_edges(edges):
    """
    Returns the ids of the hyperedges that close a loop.
    An explicit 'is_feedback' value is respected; otherwise back-edges are found with DFS,
    starting from nodes with no incoming edges, then from the lowest unvisited node id.
    Raises ValueError if an edge marked true is not in a loop, or a loop has only false edges.
    Must stay consistent with detect_feedback_edges in src/core/feedback.mojo.
    """
    _check_true_flags(edges)
    feedback = {e["id"] for e in edges if e.get("is_feedback") is True}
    while True:
        back_edges, replacements = _find_back_edges(edges, feedback)
        if not replacements:
            return feedback | back_edges
        feedback |= replacements


def find_blocked_nodes(nodes, edges, feedback_ids):
    """
    Returns the ids of the waiting nodes that can no longer run because of a failed node.
    `nodes` maps each node ID to its status, join_mode and ready flag. An ALL node is blocked once one
    of its hyperedges is dead, an ANY node once all of them are. A hyperedge is dead if one of its
    sources failed or is blocked. Feedback hyperedges never hold a node back.
    Must stay consistent with find_blockers in src/controller/run_summary.mojo.
    """
    outgoing = {}
    alive_in = {}
    for edge in edges:
        if edge["id"] in feedback_ids:
            continue
        for source in _edge_sources(edge):
            outgoing.setdefault(source, []).append(edge)
        for destination in edge["destinations"]:
            alive_in[destination] = alive_in.get(destination, 0) + 1

    blocked = set()
    dead = set()
    to_visit = [node_id for node_id, node in nodes.items() if node["status"] == "FAILED"]
    while to_visit:
        for edge in outgoing.get(to_visit.pop(), []):
            if edge["id"] in dead:
                continue
            dead.add(edge["id"])
            for destination in edge["destinations"]:
                alive_in[destination] -= 1
                node = nodes[destination]
                if destination in blocked or node["ready"] or node["status"] != "PENDING":
                    continue
                if node["join_mode"] != "ANY" or alive_in[destination] == 0:
                    blocked.add(destination)
                    to_visit.append(destination)
    return blocked


def _update_blocked_nodes(tx, edges, feedback_ids):
    """
    Decides again which nodes are BLOCKED, since that follows from the hyperedges a swap has replaced.
    The caller holds the write locks of all nodes. Nodes that have started keep their status.
    """
    tx.run("MATCH (n:ServiceNode {status: 'BLOCKED'}) SET n.status = 'PENDING'").consume()
    # Only an ANY node can be ready while one of its sources has failed.
    nodes = {row["id"]: row for row in tx.run(
        "MATCH (n:ServiceNode) WHERE n.id IS NOT NULL "
        "RETURN n.id AS id, n.status AS status, coalesce(n.join_mode, 'ALL') AS join_mode, "
        "(n.join_mode = 'ANY' AND EXISTS { MATCH (n)<-[:INFLOW]-(:Hyperedge {status: 'ACTIVE'}) }) AS ready"
    )}
    blocked = find_blocked_nodes(nodes, edges, feedback_ids)
    if blocked:
        tx.run(
            "MATCH (n:ServiceNode) WHERE n.id IN $ids SET n.status = 'BLOCKED'", ids=sorted(blocked)
        ).consume()


def apply_hotswap_neo4j(driver, edges):
    """
    Atomically replaces the hyperedges, restores readiness from completed sources, and updates which
    nodes are blocked by a failure. A loop that keeps the ID of its feedback hyperedge keeps its round count.
    """
    feedback_ids = detect_feedback_edges(edges)
    t0 = time.perf_counter_ns()
    with driver.session() as session:
        tx = session.begin_transaction()
        # A reload can replace the service nodes while keeping their workflow IDs.
        observed_nodes = dict(tx.run(
            "MATCH (n:ServiceNode) WHERE n.id IS NOT NULL "
            "RETURN collect([n.id, elementId(n)]) AS node_refs"
        ).single()["node_refs"])
        locked = tx.run(
            "MATCH (n:ServiceNode) WHERE n.id IS NOT NULL WITH n ORDER BY n.id "
            "SET n._hotswap_lock = true REMOVE n._hotswap_lock "
            "RETURN collect([n.id, elementId(n)]) AS node_refs, "
            "collect([n.id, coalesce(n.json_fields, '')]) AS json_fields"
        ).single()
        locked_nodes = dict(locked["node_refs"])
        if locked_nodes != observed_nodes:
            tx.rollback()
            raise ValueError("The workflow changed during the hot-swap. Refresh the topology and retry.")
        existing_ids = {int(node_id) for node_id in locked_nodes}
        json_fields = {int(node_id): json.loads(fields or "{}") for node_id, fields in locked["json_fields"]}
        for idx, edge in enumerate(edges):
            if "sources" in edge and edge["sources"] is not None:
                sources = [int(s) for s in edge["sources"]]
            else:
                sources = [int(edge["source"])]
            dests = [int(d) for d in edge["destinations"]]
            for s in sources:
                if s not in existing_ids:
                    tx.rollback()
                    raise ValueError(f"Edge at index {idx} references unknown source node ID: {s}.")
            for d in dests:
                if d not in existing_ids:
                    tx.rollback()
                    raise ValueError(f"Edge at index {idx} references unknown destination node ID: {d}.")
        check_loop_goals(edges, feedback_ids, json_fields)
        if not existing_ids:
            # An empty swap on an empty graph must not touch a concurrent first load.
            tx.commit()
            return round((time.perf_counter_ns() - t0) / 1e6, 3)
        progress = {row["id"]: (row["rounds"], row["ended"]) for row in tx.run(
            "MATCH (e:Hyperedge) "
            "WITH e, e.id AS id, coalesce(e[$names[0]], 0) AS rounds, coalesce(e[$names[1]], '') AS ended "
            "DETACH DELETE e "
            "WITH id, rounds, ended WHERE rounds > 0 RETURN id, rounds, ended",
            names=["rounds", "loop_ended"],  # As parameters, so that Neo4j does not warn before the first loop.
        )}
        rows = []
        for edge in edges:
            sources = edge["sources"] if edge.get("sources") is not None else [edge["source"]]
            is_feedback = edge["id"] in feedback_ids
            rounds, ended = progress.get(edge["id"], (0, "")) if is_feedback else (0, "")
            rows.append({
                "id": int(edge["id"]),
                "label": str(edge["label"]),
                "status": "ACTIVE" if is_feedback else "IDLE",
                "is_blocking": bool(edge.get("is_blocking", True)),
                "is_feedback": is_feedback,
                "override": edge.get("is_feedback"),
                "until": "" if edge.get("until") is None else json.dumps(edge["until"], ensure_ascii=False),
                "max_rounds": edge.get("max_rounds") or 0,
                "rounds": rounds,
                "ended": ended,
                "sources": [int(node_id) for node_id in sources],
                "destinations": [int(node_id) for node_id in edge["destinations"]],
            })
        # One statement for all hyperedges, the same as in replace_edges in src/controller/edge_store.mojo.
        tx.run(
            "UNWIND $edges AS edge "
            "CREATE (e:Hyperedge {id: edge.id, label: edge.label, status: edge.status, "
            "is_blocking: edge.is_blocking, is_feedback: edge.is_feedback, "
            "is_feedback_override: edge.override, ack_status: 'NONE', until: edge.until, "
            "max_rounds: edge.max_rounds, rounds: edge.rounds, loop_ended: edge.ended, last_value: ''}) "
            "WITH e, edge UNWIND edge.sources AS id MATCH (n:ServiceNode {id: id}) CREATE (n)-[:OUTFLOW]->(e) "
            "WITH DISTINCT e, edge UNWIND edge.destinations AS id MATCH (n:ServiceNode {id: id}) CREATE (e)-[:INFLOW]->(n) "
            # Feedback edges already start ACTIVE. Keep their bootstrap state.
            "WITH DISTINCT e WHERE e.status = 'IDLE' AND NOT EXISTS { "
            "  MATCH (source:ServiceNode)-[:OUTFLOW]->(e) WHERE coalesce(source.status, '') <> 'COMPLETED' "
            "} "
            "SET e.status = 'ACTIVE', "
            "    e.ack_status = CASE WHEN e.is_blocking THEN 'CONFIRMED' ELSE 'ASYNC_EMITTED' END",
            edges=rows,
        ).consume()
        _update_blocked_nodes(tx, edges, feedback_ids)
        tx.commit()
    return round((time.perf_counter_ns() - t0) / 1e6, 3)


# RO-Crate 1.1 requires a license on the root; CC-BY-4.0 is the usual license for provenance metadata.
CRATE_LICENSE = {
    "@id": "https://spdx.org/licenses/CC-BY-4.0",
    "@type": "CreativeWork",
    "name": "Creative Commons Attribution 4.0 International",
}


WORKFLOW_RO_CRATE = {
    "@id": "https://w3id.org/workflowhub/workflow-ro-crate/1.0",
    "@type": "CreativeWork",
    "name": "Workflow RO-Crate",
    "version": "1.0",
}
# Claimed only when the crate holds execution records: without a run there is nothing to describe.
RUN_CRATE_PROFILES = [
    {"@id": f"https://w3id.org/ro/wfrun/{kind}/0.5", "@type": "CreativeWork",
     "name": f"{kind.capitalize()} Run Crate", "version": "0.5"}
    for kind in ("process", "workflow", "provenance")
]
ARARAT_ENGINE = {
    "@id": "https://github.com/KathiraveluLab/Ararat",
    "@type": "SoftwareApplication",
    "name": "Ararat",
    "url": "https://github.com/KathiraveluLab/Ararat",
}
WORKFLOW_LANGUAGE = {
    "@id": "https://mojolang.org/docs/",
    "@type": "ComputerLanguage",
    "name": "Mojo",
    "url": "https://mojolang.org/docs/",
}


# What each failure_reason of an :ExecutionRecord means, for the crate's readers.
FAILURE_REASONS = {
    "service_failed": "The service could not be started or did not finish successfully.",
    "timed_out": "The service was stopped because it reached its timeout_seconds.",
    "worker_lost": "The worker lost its claim before the service's result was saved.",
    "invalid_json": "The service finished but did not write the expected JSON to its --json-out file.",
}

# The node fields that define a workflow. Its digest leaves out run state such as status.
WORKFLOW_NODE_FIELDS = ("id", "name", "platform", "image", "join_mode")


def _count(n, noun):
    return f"{n} {noun}" + ("" if n == 1 else "s")


def build_rocrate_provenance(
    nodes, edges, records, policy_info, workflow_name="Ararat Workflow", workflow_sha256="", *, run_is_active=False,
):
    """
    Builds an RO-Crate 1.1 JSON-LD document for an Ararat workflow.

    With execution records it follows the Provenance Run Crate 0.5 profile: each executed
    ServiceNode is a tool in the workflow's hasPart with a HowToStep, each :ExecutionRecord is
    a CreateAction of that tool with a ControlAction linking it to its step, one CreateAction
    stands for the whole run, and an OrganizeAction ties the run to the Ararat engine.
    Without records it describes only the workflow, as a Workflow RO-Crate 1.0.
    """
    now_iso = datetime.datetime.now(datetime.timezone.utc).isoformat()
    node_definitions = [{field: n.get(field) for field in WORKFLOW_NODE_FIELDS} for n in nodes]
    wf_id = "#workflow-ararat"
    policy_name = policy_info.get("policy", "LATENCY_FIRST") if policy_info else "LATENCY_FIRST"
    completed = "http://schema.org/CompletedActionStatus"
    failed = "http://schema.org/FailedActionStatus"

    agents = {}
    tools = {}  # node id -> tool, in order of first execution
    executions = []
    controls = []
    outputs = []
    # execution id -> the JSON output of that execution, which others may have read
    json_ids = {
        rec["execution_id"]: f"#json-{idx}-{rec.get('node_id', idx)}"
        for idx, rec in enumerate(records) if rec.get("execution_id") and rec.get("json_sha256")
    }

    for idx, rec in enumerate(records):
        node_id = rec.get("node_id", idx)
        node_name = rec.get("node_name", "ServiceNode")
        tool_id = f"#node-{node_id}"
        if node_id not in tools:
            tools[node_id] = {
                "@id": tool_id,
                "@type": "SoftwareApplication",
                "name": node_name,
                "ararat:platform": rec.get("platform", ""),
                "ararat:image": rec.get("image", ""),
            }
        worker_id = str(rec.get("worker_id", "worker-0"))
        agent_id = f"#agent-{worker_id}"
        if agent_id not in agents:
            agents[agent_id] = {
                "@id": agent_id,
                "@type": ["SoftwareApplication", "prov:Agent"],
                "name": worker_id,
            }
        succeeded = str(rec.get("status", "COMPLETED")) == "COMPLETED"
        action_status = completed if succeeded else failed
        act_id = f"#exec-{idx}-{node_id}"
        out_id = f"#output-{idx}-{node_id}"
        execution = {
            "@id": act_id,
            "@type": ["CreateAction", "prov:Activity"],
            "name": f"Execute {node_name} ({node_id})",
            "instrument": {"@id": tool_id},
            "agent": {"@id": agent_id},
            # The orchestrator writes timestamp_utc once the node has finished.
            "endTime": rec.get("timestamp_utc", now_iso),
            "actionStatus": action_status,
            "ararat:nodeId": node_id,
            "ararat:platform": rec.get("platform", ""),
            "ararat:image": rec.get("image", ""),
            "ararat:policy": rec.get("policy", policy_name),
        }
        if rec.get("execution_id"):
            execution["identifier"] = rec["execution_id"]
        if rec.get("arguments"):
            execution["ararat:arguments"] = json.loads(rec["arguments"])
        if rec.get("parameters"):
            execution["ararat:parameters"] = [
                f"{name}={json.dumps(value, ensure_ascii=False)}" for name, value in json.loads(rec["parameters"]).items()
            ]
        if rec.get("reused_from"):
            # The action stands for the node's turn in this run. Nobody may take it for a run of the service.
            execution["name"] = f"Reuse an earlier result of {node_name} ({node_id})"
            execution["description"] = (
                "The service was not started, because its code, settings and input had not changed. This is the result of "
                f"execution {rec['reused_from']}, which {rec['reused_worker']} finished at {rec['reused_time']}."
            )
            execution["ararat:reusedFrom"] = rec["reused_from"]
        executions.append(execution)
        used = set(rec.get("used_executions") or [])
        inputs = [json_id for execution_id, json_id in json_ids.items() if execution_id in used]
        if inputs:
            execution["object"] = [{"@id": json_id} for json_id in inputs]
        if succeeded:
            execution["result"] = {"@id": out_id}
            outputs.append({
                "@id": out_id,
                "@type": "CreativeWork",
                "name": f"Output of {node_name} ({node_id})",
                "sha256": rec.get("output_sha256", ""),
                "contentSize": rec.get("output_bytes", 0),
                "encodingFormat": "application/json",
            })
            if rec.get("json_sha256"):
                json_id = f"#json-{idx}-{node_id}"
                execution["result"] = [{"@id": out_id}, {"@id": json_id}]
                outputs.append({
                    "@id": json_id,
                    "@type": "CreativeWork",
                    "name": f"JSON output of {node_name} ({node_id})",
                    "sha256": rec["json_sha256"],
                    "contentSize": rec.get("json_bytes", 0),
                    "encodingFormat": "application/json",
                })
        else:
            # A failed attempt has no output. Older records still hold the digest of an empty one.
            reason = rec.get("failure_reason")
            if reason:
                execution["error"] = FAILURE_REASONS.get(reason, reason)
                execution["ararat:failureReason"] = reason
        controls.append({
            "@id": f"#control-{idx}-{node_id}",
            "@type": "ControlAction",
            "name": f"Orchestrate {node_name} ({node_id})",
            "instrument": {"@id": f"#step-{node_id}"},
            "object": {"@id": act_id},
            "actionStatus": action_status,
        })

    steps = [
        {"@id": f"#step-{node_id}", "@type": "HowToStep", "position": pos, "workExample": {"@id": tool["@id"]}}
        for pos, (node_id, tool) in enumerate(tools.items())
    ]
    run_entities = []
    if records:
        if run_is_active:
            run_status = "http://schema.org/ActiveActionStatus"
            run_timing = {}
        else:
            run_status = failed if any(e["actionStatus"] == failed for e in executions) else completed
            run_timing = {"endTime": max(e["endTime"] for e in executions)}
        run_entities = [
            {
                "@id": "#run",
                "@type": "CreateAction",
                "name": f"Run of {workflow_name}",
                "instrument": {"@id": wf_id},
                "actionStatus": run_status,
                **run_timing,
            },
            ARARAT_ENGINE,
            {
                "@id": "#organize",
                "@type": "OrganizeAction",
                "name": f"Orchestration of {workflow_name} by Ararat",
                "instrument": {"@id": ARARAT_ENGINE["@id"]},
                "object": [{"@id": c["@id"]} for c in controls],
                "result": {"@id": "#run"},
                "actionStatus": run_status,
                **run_timing,
            },
        ]

    profiles = (RUN_CRATE_PROFILES if records else []) + [WORKFLOW_RO_CRATE]
    if records:
        description = f"Provenance of {_count(len(records), 'node execution')} of the Ararat workflow '{workflow_name}'."
    else:
        description = (
            f"The Ararat workflow '{workflow_name}' with "
            f"{_count(len(nodes), 'node')} and {_count(len(edges), 'hyperedge')}."
        )
    root_dataset = {
        "@id": "./",
        "@type": "Dataset",
        "name": workflow_name,
        "description": description,
        "license": {"@id": CRATE_LICENSE["@id"]},
        "datePublished": now_iso,
        "conformsTo": [{"@id": p["@id"]} for p in profiles],
        "mainEntity": {"@id": wf_id},
        "mentions": [{"@id": e["@id"]} for e in run_entities[:1] + executions],
        "hasPart": [{"@id": wf_id}],
    }
    metadata_desc = {
        "@id": "ro-crate-metadata.json",
        "@type": "CreativeWork",
        "about": {"@id": "./"},
        "conformsTo": [{"@id": "https://w3id.org/ro/crate/1.1"}, {"@id": WORKFLOW_RO_CRATE["@id"]}],
    }
    workflow_entity = {
        "@id": wf_id,
        "@type": ["File", "SoftwareSourceCode", "ComputationalWorkflow", "prov:Plan"],
        "name": workflow_name,
        "programmingLanguage": {"@id": WORKFLOW_LANGUAGE["@id"]},
        "sha256": workflow_sha256 or hashlib.sha256(
            json.dumps({"nodes": node_definitions, "edges": edges}, sort_keys=True, default=str).encode("utf-8")
        ).hexdigest(),
        "ararat:placementPolicy": policy_name,
        "ararat:nodeCount": len(nodes),
        "ararat:hyperedgeCount": len(edges),
    }
    if steps:
        workflow_entity["@type"].append("HowTo")
        workflow_entity["hasPart"] = [{"@id": t["@id"]} for t in tools.values()]
        workflow_entity["step"] = [{"@id": s["@id"]} for s in steps]

    return {
        "@context": [
            "https://w3id.org/ro/crate/1.1/context",
            "https://w3id.org/ro/terms/workflow-run/context",  # Defines sha256.
            {"prov": "http://www.w3.org/ns/prov#", "ararat": "https://github.com/kathiravelulab/ararat#"},
        ],
        "@graph": [metadata_desc, root_dataset, workflow_entity, WORKFLOW_LANGUAGE, CRATE_LICENSE]
        + profiles + list(tools.values()) + steps + list(agents.values())
        + run_entities + controls + executions + outputs,
    }


def get_provenance_neo4j(driver, workflow_name="Ararat Workflow", workflow_sha256=""):
    """
    Queries live Neo4j topology, policy, and immutable :ExecutionRecord lineage and returns
    a Workflow Run RO-Crate JSON-LD provenance bundle alongside query latency.
    """
    t0 = time.perf_counter_ns()
    with driver.session() as session:
        workflow = session.run(
            "MATCH (s:ServiceNode)-[:OUTFLOW]->(e:Hyperedge)-[:INFLOW]->(d:ServiceNode) "
            "WITH e, collect(DISTINCT s.id) AS sources, min(s.id) AS source, "
            "collect(DISTINCT d.id) AS destinations ORDER BY e.id "
            "WITH collect({id: e.id, label: e.label, is_blocking: e.is_blocking, sources: sources, source: source, "
            "destinations: destinations, until: e[$until], max_rounds: e[$max_rounds]}) AS edges "
            "OPTIONAL MATCH (p:ControlPolicy {id: 'active'}) WITH edges, collect(p.policy)[0] AS policy "
            "OPTIONAL MATCH (n:ServiceNode) WITH edges, policy, n ORDER BY n.id "
            # A PENDING node can be ready between claims. Match the scheduler's ALL and ANY rules.
            "WITH edges, policy, n, "
            "     (n.status = 'RUNNING' OR (n.status = 'PENDING' AND ("
            "       (coalesce(n.join_mode, 'ALL') = 'ALL' "
            "        AND NOT EXISTS { MATCH (n)<-[:INFLOW]-(:Hyperedge {status: 'IDLE'}) }) "
            "       OR (n.join_mode = 'ANY' AND ("
            "         NOT EXISTS { MATCH (n)<-[:INFLOW]-(:Hyperedge) } "
            "         OR EXISTS { MATCH (n)<-[:INFLOW]-(:Hyperedge {status: 'ACTIVE'}) }"
            "       ))"
            "     ))) AS has_active_work "
            "RETURN edges, policy, collect(CASE WHEN n IS NOT NULL THEN {id: n.id, name: n.name, platform: n.platform, "
            "image: n.image, join_mode: coalesce(n.join_mode, 'ALL'), status: n.status} END) AS nodes, "
            "coalesce(max(CASE WHEN has_active_work THEN 1 END), 0) = 1 AS run_is_active",
            until="until", max_rounds="max_rounds",
        ).single()
        nodes, edges = workflow["nodes"], workflow["edges"]
        for edge in edges:
            # Leave the digest of a workflow without goals as it was.
            for key in ("until", "max_rounds"):
                if not edge.get(key):
                    edge.pop(key, None)
        records = [dict(r) for r in session.run(
            "MATCH (r:ExecutionRecord) "
            "RETURN r.node_id AS node_id, r.node_name AS node_name, r.worker_id AS worker_id, "
            "r.status AS status, r.timestamp_utc AS timestamp_utc, r.output_sha256 AS output_sha256, "
            "r.output_bytes AS output_bytes, r.platform AS platform, r.image AS image, r.policy AS policy, "
            "r.failure_reason AS failure_reason, r.execution_id AS execution_id, "
            "r.json_sha256 AS json_sha256, r.json_bytes AS json_bytes, "
            "r[$names[0]] AS arguments, r[$names[1]] AS parameters, "
            "r[$names[2]] AS reused_from, r[$names[3]] AS reused_worker, r[$names[4]] AS reused_time, "
            "[(r)-[:USED]->(used:ExecutionRecord) | used.execution_id] AS used_executions "
            "ORDER BY r.timestamp_utc, r.node_id",
            names=["arguments", "parameters", "reused_from", "reused_worker", "reused_time"],
        )]
    latency_ms = round((time.perf_counter_ns() - t0) / 1e6, 3)
    pol_info = {"policy": workflow["policy"] or "LATENCY_FIRST"}
    crate = build_rocrate_provenance(
        nodes, edges, records, pol_info, workflow_name, workflow_sha256, run_is_active=workflow["run_is_active"],
    )
    crate["ararat:exportLatencyMs"] = latency_ms
    return crate


def get_json_output_neo4j(driver, node_id):
    """
    Reads the latest JSON output of a json_io node. Returns (output, None), or (None, reason) if there is none.
    The output is the text the service wrote, so its SHA-256 matches the one in GET /provenance.
    """
    if not -(2 ** 63) <= node_id < 2 ** 63:
        return None, f"There is no node {node_id}."
    with driver.session() as session:
        row = session.run(
            "MATCH (n:ServiceNode {id: $id}) "
            "RETURN coalesce(n.json_io, false) AS json_io, n.json_output AS json_output",
            id=node_id,
        ).single()
    if row is None:
        return None, f"There is no node {node_id}."
    if not row["json_io"]:
        return None, f"Node {node_id} does not set json_io, so it has no JSON output."
    if row["json_output"] is None:
        return None, f"Node {node_id} has not written a JSON output yet."
    return row["json_output"], None


# The order of the fields in GET /topology.
TOPOLOGY_NODE = ("id", "name", "join_mode", "status", "json_io", "last_output", "element_id")
TOPOLOGY_EDGE = (
    "id", "label", "status", "is_blocking", "is_feedback", "until", "max_rounds", "rounds", "loop_ended",
    "sources", "source", "destinations", "element_id",
)


def _show_loop(edge):
    """Keeps the loop settings and progress only on an edge that sets them, in the form POST /hotswap accepts."""
    until, max_rounds = edge.pop("until", None), edge.pop("max_rounds", None)
    rounds, ended = edge.pop("rounds", None), edge.pop("loop_ended", None)
    if not until and not max_rounds:
        return
    if until:
        edge["until"] = json.loads(until)
    if max_rounds:
        edge["max_rounds"] = max_rounds
    edge["loop"] = {"rounds": rounds or 0, "ended": ended or None}


def _read_workflow(tx):
    """
    The nodes and hyperedges for get_topology_neo4j, in one query, because each query costs a round trip. A replacement
    can still commit while it runs, so the caller has to check what it returns.
    """
    row = tx.run(
        "MATCH (s:ServiceNode)-[:OUTFLOW]->(e:Hyperedge)-[:INFLOW]->(d:ServiceNode) "
        "WITH e, collect(DISTINCT s.id) AS sources, min(s.id) AS source, "
        "collect(DISTINCT d.id) AS destinations ORDER BY e.id "
        "WITH collect({id: e.id, label: e.label, status: e.status, is_blocking: e.is_blocking, "
        "is_feedback: e[$feedback_override_key], until: e[$loop_keys[0]], max_rounds: e[$loop_keys[1]], "
        "rounds: e[$loop_keys[2]], loop_ended: e[$loop_keys[3]], sources: sources, source: source, "
        "destinations: destinations, element_id: elementId(e)}) AS edges "
        "OPTIONAL MATCH (n:ServiceNode) WITH edges, n ORDER BY n.id "
        "RETURN edges, collect(CASE WHEN n IS NOT NULL THEN {id: n.id, name: n.name, "
        "join_mode: coalesce(n.join_mode, 'ALL'), status: n.status, json_io: coalesce(n.json_io, false), "
        "last_output: n.last_output, element_id: elementId(n)} END) AS nodes",
        # Edges stored by older versions lack these keys, which Neo4j would warn about.
        feedback_override_key="is_feedback_override",
        loop_keys=["until", "max_rounds", "rounds", "loop_ended"],
    ).single()
    # Neo4j does not keep the order of the keys in a map.
    return [
        [dict(sorted(item.items(), key=lambda pair: keys.index(pair[0]))) for item in row[name]]
        for name, keys in (("nodes", TOPOLOGY_NODE), ("edges", TOPOLOGY_EDGE))
    ]


def get_topology_neo4j(driver):
    """Read the nodes and edges, retrying if a topology replacement overlaps the read."""
    from neo4j.exceptions import ClientError, TransientError

    with driver.session() as session:
        for _ in range(3):
            try:
                # A reload or hot-swap can commit between reads. Compare both sets
                # of database elements in one transaction to detect reused workflow IDs.
                with session.begin_transaction() as tx:
                    nodes, edges = _read_workflow(tx)
                    current = tx.run(
                        "MATCH (n:ServiceNode) WITH collect(elementId(n)) AS node_elements "
                        "OPTIONAL MATCH (e:Hyperedge) "
                        "WHERE EXISTS { MATCH (:ServiceNode)-[:OUTFLOW]->(e) } "
                        "AND EXISTS { MATCH (e)-[:INFLOW]->(:ServiceNode) } "
                        "RETURN node_elements, collect(elementId(e)) AS edge_elements"
                    ).single()
            except TransientError:
                continue
            except ClientError as exc:
                if exc.code != "Neo.ClientError.Statement.EntityNotFound":
                    raise
                continue

            if (
                {node.pop("element_id") for node in nodes} != set(current["node_elements"])
                or {edge.pop("element_id") for edge in edges} != set(current["edge_elements"])
            ):
                continue
            node_ids = {node["id"] for node in nodes}
            if all(node_ids.issuperset(edge["sources"]) and node_ids.issuperset(edge["destinations"]) for edge in edges):
                for edge in edges:
                    if edge.get("is_feedback") is None:
                        edge.pop("is_feedback", None)
                    _show_loop(edge)
                return {"nodes": nodes, "edges": edges}
    return None


def make_handler(driver, api_token=None, *, max_body_bytes=DEFAULT_LIMITS.max_body_bytes):
    # Requests share a driver, while helpers open sessions per operation. Preserve serial
    # writes within this server, especially when two requests replace the full topology.
    mutation_lock = threading.Lock()
    body_limit = str(max_body_bytes)

    class NorthboundHandler(BaseHTTPRequestHandler):
        def _send_json(self, code, obj, content_type="application/json"):
            self._send_body(code, json.dumps(obj).encode("utf-8"), content_type)

        def _send_body(self, code, body, content_type):
            self.send_response(code)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):
            self._reply_or_503(self._handle_get)

        def do_POST(self):
            self._reply_or_503(self._handle_post)

        def _reply_or_503(self, handle):
            from neo4j.exceptions import AuthError, ClientError, ServiceUnavailable, SessionExpired

            try:
                handle()
            except (ServiceUnavailable, SessionExpired) as exc:
                self._send_503("Database unavailable", exc)
            except AuthError as exc:
                self._send_503("Cannot access database", exc)
            except ClientError as exc:
                # Neo4j sends this after repeated wrong passwords. Other client errors are not outages.
                if exc.code != "Neo.ClientError.Security.AuthenticationRateLimit":
                    raise
                self._send_503("Cannot access database", exc)

        def _send_503(self, message, exc):
            # The caller gets a short message; the reason goes to the server log only.
            reason = getattr(exc, "code", None) or exc
            print(f"[Northbound API] {message}: {type(exc).__name__}: {reason}", file=sys.stderr, flush=True)
            self._send_json(503, {"error": message})

        def _handle_health(self):
            body = {"status": "ok", "database": "ok", "auth_enabled": bool(api_token)}
            try:
                driver.verify_connectivity()
            except Exception:
                body["status"] = body["database"] = "unavailable"
                self._send_json(503, body)
                return
            self._send_json(200, body)

        def _handle_get(self):
            if self.path == "/health":
                self._handle_health()
            elif self.path == "/policy":
                self._send_json(200, get_policy_neo4j(driver))
            elif self.path == "/provenance":
                self._send_json(200, get_provenance_neo4j(driver), content_type="application/ld+json")
            elif self.path == "/topology":
                topology = get_topology_neo4j(driver)
                if topology is None:
                    self._send_json(503, {"error": "Workflow topology is temporarily unavailable. Please retry."})
                else:
                    self._send_json(200, topology)
            elif data_path := re.fullmatch(r"/data/(-?[0-9]{1,19})", self.path):
                self._handle_data(int(data_path[1]))
            else:
                self._send_json(404, {"error": "Not found"})

        def _handle_data(self, node_id):
            # Unlike the other GET routes this returns what the services exchange, so it needs the token.
            if not check_bearer_auth(self.headers, api_token):
                self._send_json(401, {"error": "Unauthorized: valid Bearer token required."})
                return
            output, reason = get_json_output_neo4j(driver, node_id)
            if output is None:
                self._send_json(404, {"error": reason})
            else:
                self._send_body(200, output.encode("utf-8"), "application/json")

        def _read_post_body(self):
            if "Transfer-Encoding" in self.headers:
                self._send_json(400, {"error": "Transfer-Encoding is unsupported. Send a Content-Length."})
                return None
            lengths = self.headers.get_all("Content-Length", [])
            length_header = lengths[0].strip(" \t") if len(lengths) == 1 else ""
            if not length_header.isascii() or not length_header.isdecimal():
                self._send_json(400, {"error": "Content-Length must be a single non-negative integer."})
                return None

            # Compare decimal strings first so even a very large declaration fits in this check.
            digits = length_header.lstrip("0") or "0"
            if (len(digits), digits) > (len(body_limit), body_limit):
                self._send_json(413, {"error": f"Request body exceeds {max_body_bytes} bytes."})
                return None
            length = int(digits)
            try:
                raw = self.rfile.read(length)
            except TimeoutError:
                self._send_json(408, {"error": "Timed out reading request body."})
                return None
            if len(raw) != length:
                self._send_json(400, {"error": "Request body ended before Content-Length bytes were received."})
                return None
            return raw

        def _handle_post(self):
            if self.path not in ("/hotswap", "/policy"):
                self._send_json(404, {"error": "Not found"})
                return
            if not check_bearer_auth(self.headers, api_token):
                self._send_json(401, {"error": "Unauthorized: valid Bearer token required."})
                return
            raw = self._read_post_body()
            if raw is None:
                return
            try:
                payload = json.loads(raw.decode("utf-8"))
            except (ValueError, RecursionError) as exc:
                self._send_json(400, {"error": f"Invalid JSON: {exc}"})
                return
            if self.path == "/policy":
                ok, err = validate_policy_payload(payload)
                if not ok:
                    self._send_json(400, {"error": err})
                    return
                with mutation_lock:
                    res = set_policy_neo4j(driver, payload["policy"], payload)
                self._send_json(200, res)
                return
            ok, err = validate_hotswap_payload(payload)
            if not ok:
                self._send_json(400, {"error": err})
                return
            try:
                with mutation_lock:
                    latency_ms = apply_hotswap_neo4j(driver, payload["edges"])
            except ValueError as exc:
                self._send_json(400, {"error": str(exc)})
                return
            self._send_json(200, {"status": "swapped", "hyperedges": len(payload["edges"]), "latency_ms": latency_ms})

        def log_message(self, fmt, *args):
            return

    return NorthboundHandler


def main(argv=None):
    parser = argparse.ArgumentParser(description="Ararat Northbound HTTP Control Interface")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8080)
    parser.add_argument("--api-token", default=os.getenv("ARARAT_API_TOKEN", ""))
    parser.add_argument(
        "--workers", type=int, default=DEFAULT_LIMITS.workers,
        help="maximum simultaneous connections (default: %(default)s)",
    )
    parser.add_argument(
        "--request-timeout", type=float, default=DEFAULT_LIMITS.request_timeout,
        help="socket I/O timeout in seconds (default: %(default)s)",
    )
    parser.add_argument(
        "--max-body-bytes", type=int, default=DEFAULT_LIMITS.max_body_bytes,
        help="maximum POST body size in bytes (default: %(default)s)",
    )
    args = parser.parse_args(argv)
    try:
        limits = NorthboundLimits(args.workers, args.request_timeout, args.max_body_bytes)
    except ValueError as exc:
        parser.error(str(exc))

    from neo4j import GraphDatabase

    uri = os.getenv("NEO4J_URI", "bolt://localhost:7687")
    user = os.getenv("NEO4J_USER", "neo4j")
    password = os.getenv("NEO4J_PASSWORD", "")
    if not password:
        raise RuntimeError("NEO4J_PASSWORD environment variable must be set.")

    api_token = args.api_token.strip() or None
    with GraphDatabase.driver(uri, auth=(user, password)) as driver:
        with NorthboundServer((args.host, args.port), driver, api_token, limits=limits) as server:
            host, port = cast(tuple[str, int], server.server_address)
            auth = "enabled" if api_token else "disabled"
            print(f"[Northbound API] Listening on http://{host}:{port} (Neo4j={uri}, auth={auth})", flush=True)
            try:
                server.serve_forever()
            except KeyboardInterrupt:
                pass


if __name__ == "__main__":
    main()
