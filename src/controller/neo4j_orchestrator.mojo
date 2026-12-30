from std.python import Python, PythonObject
from std.collections import Dict, List
from src.infra.launcher import ServiceLauncher, is_claim_lost, output_summary
from src.controller.run_summary import NodeState, describe_unfinished, find_blockers, print_run_summary
from src.infra.json_exchange import JsonExchange, JsonProducer, add_producer, combine_inputs, describe_inputs
from src.controller.database_wait import wait_for_database
from src.controller.worker_lease import WorkerLease, claim_columns, find_live_claim, json_inputs, lock_claim, note_json_inputs, result_was_saved
from src.infra.parser import WorkflowParser
from src.core.workflow_node import WorkflowNode
from src.core.hyperedge import Hyperedge
from src.sim.topology import EuropeanCoreTopology
from src.optimization.placement import BANDWIDTH_SAFETY_FACTOR, place_services
from src.core.service import Service
from src.core.run_policy import RunPolicy


def _check_true_flags(edges: List[Hyperedge]) raises:
    """
    Raises an error if an edge marked is_feedback=True is not part of a loop, i.e. none of its
    destinations leads back to one of its sources.
    """
    var neighbours = Dict[Int, List[Int]]()
    for i in range(len(edges)):
        for s in range(len(edges[i].source_ids)):
            var src = edges[i].source_ids[s]
            if src not in neighbours:
                neighbours[src] = List[Int]()
            for d in range(len(edges[i].destination_ids)):
                neighbours[src].append(edges[i].destination_ids[d])
    for i in range(len(edges)):
        if edges[i].is_feedback is None or not edges[i].is_feedback.value():
            continue
        var reached = Dict[Int, Bool]()
        var to_visit = List[Int]()
        for d in range(len(edges[i].destination_ids)):
            reached[edges[i].destination_ids[d]] = True
            to_visit.append(edges[i].destination_ids[d])
        while len(to_visit) > 0:
            var node = to_visit.pop()
            if node not in neighbours:
                continue
            for k in range(len(neighbours[node])):
                var nxt = neighbours[node][k]
                if nxt not in reached:
                    reached[nxt] = True
                    to_visit.append(nxt)
        var in_loop = False
        for s in range(len(edges[i].source_ids)):
            if edges[i].source_ids[s] in reached:
                in_loop = True
        if not in_loop:
            raise Error(
                "Hyperedge " + String(edges[i].id) + " has 'is_feedback' set to true but is not part of a loop."
            )


def _find_back_edges(
    edges: List[Hyperedge],
    feedback: List[Bool],
    mut back_edges: List[Bool],
    mut replacements: List[Bool],
) raises -> Bool:
    """
    Runs one DFS over the workflow, ignoring the edges already in feedback. The lists hold one
    value per edge. Fills back_edges with the unflagged edges that close a loop, and replacements
    with the edges to use instead when a loop closes on an edge marked is_feedback=False.
    Returns True if there are replacements. Uses a stack instead of recursion so long workflows
    do not overflow the call stack.
    """
    var node_ids = List[Int]()
    for i in range(len(edges)):
        for j in range(len(edges[i].source_ids)):
            node_ids.append(edges[i].source_ids[j])
        for j in range(len(edges[i].destination_ids)):
            node_ids.append(edges[i].destination_ids[j])
    sort(node_ids)

    # Number the nodes 0..n-1 in id order, so the lowest id comes first
    var index = Dict[Int, Int]()
    for i in range(len(node_ids)):
        if node_ids[i] not in index:
            index[node_ids[i]] = len(index)
    var n = len(index)

    var arrow_nodes = List[List[Int]]()  # for each node: the nodes it points to
    var arrow_edges = List[List[Int]]()  # for each node: the edge used for each arrow
    for _ in range(n):
        arrow_nodes.append(List[Int]())
        arrow_edges.append(List[Int]())
    var in_degree = List[Int](length=n, fill=0)
    for i in range(len(edges)):
        if feedback[i]:
            continue
        for s in range(len(edges[i].source_ids)):
            var src = index[edges[i].source_ids[s]]
            for d in range(len(edges[i].destination_ids)):
                var dst = index[edges[i].destination_ids[d]]
                arrow_nodes[src].append(dst)
                arrow_edges[src].append(i)
                in_degree[dst] += 1

    var state = List[Int](length=n, fill=0)  # 0 = white (unvisited), 1 = grey (on path), 2 = black (done)
    var next_arrow = List[Int](length=n, fill=0)
    var replaced = False
    for step in range(2 * n):  # first the nodes with no incoming edges, then all the others
        var start = step % n
        if state[start] != 0 or (step < n and in_degree[start] != 0):
            continue
        state[start] = 1
        var path = List[Int]()  # nodes on the current path
        var path_edges = List[Int]()  # path_edges[k] leads from path[k] to path[k + 1]
        path.append(start)
        while len(path) > 0:
            var node = path[len(path) - 1]
            if next_arrow[node] == len(arrow_nodes[node]):  # every arrow of this node is checked
                state[node] = 2
                _ = path.pop()
                if len(path_edges) > 0:
                    _ = path_edges.pop()
                continue
            var nxt = arrow_nodes[node][next_arrow[node]]
            var e = arrow_edges[node][next_arrow[node]]
            next_arrow[node] += 1
            if state[nxt] == 0:
                state[nxt] = 1
                path.append(nxt)
                path_edges.append(e)
            elif state[nxt] == 1 and edges[e].is_feedback is None:
                back_edges[e] = True
            elif state[nxt] == 1:
                # Marked false: walk back along the loop to the nearest unflagged edge
                var choice = -1
                var already_replaced = False
                var k = len(path) - 1
                while path[k] != nxt:
                    k -= 1
                    if replacements[path_edges[k]]:
                        already_replaced = True
                    if choice == -1 and edges[path_edges[k]].is_feedback is None:
                        choice = path_edges[k]
                if already_replaced:
                    continue
                if choice == -1:
                    raise Error("A loop has 'is_feedback' set to false on every edge, so it can never start.")
                replacements[choice] = True
                replaced = True
    return replaced


def detect_feedback_edges(edges: List[Hyperedge]) raises -> List[Int]:
    """
    Returns the ids of the hyperedges that close a loop.
    An explicit is_feedback value is respected; otherwise back-edges are found with DFS,
    starting from nodes with no incoming edges, then from the lowest unvisited node id.
    Raises an error if an edge marked true is not in a loop, or a loop has only false edges.
    Must stay consistent with detect_feedback_edges in scripts/northbound_api.py.
    """
    _check_true_flags(edges)
    var feedback = List[Bool]()
    for i in range(len(edges)):
        feedback.append(edges[i].is_feedback is not None and edges[i].is_feedback.value())
    while True:
        var back_edges = List[Bool](length=len(edges), fill=False)
        var replacements = List[Bool](length=len(edges), fill=False)
        var replaced = _find_back_edges(edges, feedback, back_edges, replacements)
        for i in range(len(edges)):
            if replacements[i] or (not replaced and back_edges[i]):
                feedback[i] = True
        if not replaced:
            break
    var feedback_ids = List[Int]()
    for i in range(len(edges)):
        if feedback[i]:
            feedback_ids.append(edges[i].id)
    return feedback_ids^


def _new_token() raises -> String:
    return String(Python.import_module("uuid").uuid4())


# A worker gives up after this many passes, or attempts to save one result, that fail in a row
# while the database can be reached. Then the problem is not the connection.
comptime MAX_DATABASE_ERRORS = 3


struct Neo4jOrchestrator:
    """
    Stateless, database-driven orchestrator for Ararat.
    Coordinates execution of Directed Hypergraph (DHG) workflows directly
    using Neo4j as the shared state machine and control plane.
    """
    var driver: PythonObject
    var launcher: ServiceLauncher
    var lease_ms: Int
    var idle_message: String  # What the last pass without a ready node printed.
    var reconnect_ms: Int     # How long a worker waits for a database that went away.
    var interruptions: Int    # Attempts and passes given up without an outcome so far.
    var failed_passes: Int    # Passes in a row that ended with a database error.
    var claiming_token: String  # Set while it is not known whether a claim was made.

    def __init__(
        out self, uri: String, auth_user: String, auth_pass: String, lease_ms: Int = 30_000, reconnect_ms: Int = 60_000
    ) raises:
        """
        Initializes the connection to the Neo4j instance.
        """
        if reconnect_ms < 0:
            raise Error("The time to wait for the database cannot be negative")
        self.reconnect_ms = reconnect_ms
        self.interruptions = 0
        self.failed_passes = 0
        self.claiming_token = ""
        if lease_ms < 300 or lease_ms > 86_400_000:
            raise Error("Worker lease must be between 300 and 86400000 milliseconds")
        self.lease_ms = lease_ms
        self.idle_message = ""
        var neo4j = Python.import_module("neo4j")
        var builtins = Python.import_module("builtins")
        var auth_list = builtins.list()
        auth_list.append(auth_user)
        auth_list.append(auth_pass)
        var auth = builtins.tuple(auth_list)
        self.driver = neo4j.GraphDatabase.driver(uri, auth=auth)
        self.launcher = ServiceLauncher()
        print("[Neo4j Orchestrator] Connected to Neo4j database at: " + uri)

    def close(self) raises:
        """
        Closes the active database connection.
        """
        self.driver.close()
        print("[Neo4j Orchestrator] Database connection closed.")

    def ensure_indexes(self) raises:
        """
        Creates Neo4j indexes on workflow and network properties for point-lookup claims.
        """
        var session = self.driver.session()
        session.run("CREATE INDEX service_node_status IF NOT EXISTS FOR (n:ServiceNode) ON (n.status)")
        session.run("CREATE INDEX service_node_id IF NOT EXISTS FOR (n:ServiceNode) ON (n.id)")
        session.run("CREATE INDEX service_node_claim_expiry IF NOT EXISTS FOR (n:ServiceNode) ON (n.status, n.claim_expires_ms)")
        session.run("CREATE INDEX hyperedge_id IF NOT EXISTS FOR (e:Hyperedge) ON (e.id)")
        session.run("CREATE INDEX hyperedge_status IF NOT EXISTS FOR (e:Hyperedge) ON (e.status)")
        session.run("CREATE INDEX network_node_id IF NOT EXISTS FOR (n:NetworkNode) ON (n.id)")
        session.run("CREATE INDEX exec_record_ts IF NOT EXISTS FOR (r:ExecutionRecord) ON (r.timestamp_utc)")
        session.run("CREATE INDEX exec_record_id IF NOT EXISTS FOR (r:ExecutionRecord) ON (r.execution_id)")
        session.close()

    def initialize_workflow(self, nodes: List[WorkflowNode], edges: List[Hyperedge]) raises:
        """
        Replaces the saved DHG workflow (ServiceNodes and intermediate Hyperedge vertices) in Neo4j
        in one transaction, so workers see either the old workflow or the complete new one.
        Initializes all ServiceNodes to PENDING, forward hyperedges to IDLE, and cycle-closing
        feedback hyperedges (see detect_feedback_edges) to ACTIVE (is_feedback=true) so closed-loop workflows
        bootstrap without deadlocking the entry node.
        """
        var declared_ids = List[Int]()
        for i in range(len(nodes)):
            declared_ids.append(nodes[i].id)
        for i in range(len(edges)):
            var edge = edges[i].copy()
            if len(edge.source_ids) == 0:
                raise Error("[Neo4j Orchestrator Error] Hyperedge '" + edge.label + "' (ID " + String(edge.id) + ") has empty sources")
            if len(edge.destination_ids) == 0:
                raise Error("[Neo4j Orchestrator Error] Hyperedge '" + edge.label + "' (ID " + String(edge.id) + ") has empty destinations")
            for si in range(len(edge.source_ids)):
                var src_id = edge.source_ids[si]
                var found_src = False
                for k in range(len(declared_ids)):
                    if declared_ids[k] == src_id:
                        found_src = True
                        break
                if not found_src:
                    raise Error("[Neo4j Orchestrator Error] Hyperedge '" + edge.label + "' (ID " + String(edge.id) + ") references unknown source node ID: " + String(src_id))
            for dj in range(len(edge.destination_ids)):
                var dst_id = edge.destination_ids[dj]
                var found_dst = False
                for k in range(len(declared_ids)):
                    if declared_ids[k] == dst_id:
                        found_dst = True
                        break
                if not found_dst:
                    raise Error("[Neo4j Orchestrator Error] Hyperedge '" + edge.label + "' (ID " + String(edge.id) + ") references unknown destination node ID: " + String(dst_id))

        var feedback_ids = detect_feedback_edges(edges)
        self.ensure_indexes()
        var session = self.driver.session()
        try:
            var tx = session.begin_transaction()
            # Workers must never see a node without its hyperedges. Lock the old nodes
            # in the same order as a hot-swap, so a busy worker finishes its write first.
            tx.run(
                "MATCH (n:ServiceNode) WITH n ORDER BY n.id "
                "SET n._load_lock = true REMOVE n._load_lock"
            ).consume()
            tx.run("MATCH (n:ServiceNode) DETACH DELETE n")
            tx.run("MATCH (e:Hyperedge) DETACH DELETE e")
            tx.run("MATCH (r:ExecutionRecord) DETACH DELETE r")
            # The old workflow's services are gone, so nothing is reserved on their hosts any more.
            tx.run(
                "MATCH (h:NetworkNode) "
                "SET h.available_cpu = h.cpu_capacity, h.available_memory = h.memory_capacity"
            )
            tx.run("MATCH (:NetworkNode)-[l:LINK]->() SET l.available_bandwidth = l.bandwidth")

            var create_node_q = (
                "CREATE (:ServiceNode {id: $id, name: $name, platform: $platform, "
                "image: $image, join_mode: $join_mode, retry_on_worker_loss: $retry_on_worker_loss, "
                "json_io: $json_io, json_input: $json_input, json_fields: $json_fields, status: 'PENDING', last_output: '', "
                "timeout_ms: $timeout_ms, max_attempts: $max_attempts, retry_delay_ms: $retry_delay_ms})"
            )
            for i in range(len(nodes)):
                var node = nodes[i].copy()
                var params = Python.dict()
                params["id"] = node.id
                params["name"] = node.name
                params["platform"] = node.platform
                params["image"] = node.image
                params["join_mode"] = node.join_mode
                params["timeout_ms"] = node.run_policy.timeout_ms
                params["max_attempts"] = node.run_policy.max_attempts
                params["retry_delay_ms"] = node.run_policy.retry_delay_ms
                params["retry_on_worker_loss"] = node.retry_on_worker_loss
                params["json_io"] = node.json_io
                params["json_input"] = node.json_input
                params["json_fields"] = node.json_fields
                tx.run(create_node_q, params)

            var create_edge_q = (
                "CREATE (:Hyperedge {id: $id, label: $label, status: $status, "
                "is_blocking: $is_blocking, is_feedback: $is_feedback, "
                "is_feedback_override: $is_feedback_override, ack_status: 'NONE'})"
            )
            var link_out_q = (
                "MATCH (src:ServiceNode {id: $src}), (e:Hyperedge {id: $eid}) "
                "CREATE (src)-[:OUTFLOW]->(e)"
            )
            var link_in_q = (
                "MATCH (e:Hyperedge {id: $eid}), (dst:ServiceNode {id: $dst}) "
                "CREATE (e)-[:INFLOW]->(dst)"
            )
            for i in range(len(edges)):
                var edge = edges[i].copy()
                var is_fb = edge.id in feedback_ids
                var init_status = String("ACTIVE") if is_fb else String("IDLE")
                var eparams = Python.dict()
                eparams["id"] = edge.id
                eparams["label"] = edge.label
                eparams["status"] = init_status
                eparams["is_blocking"] = edge.is_blocking
                eparams["is_feedback"] = is_fb
                eparams["is_feedback_override"] = Python.none()
                if edge.is_feedback is not None:
                    eparams["is_feedback_override"] = edge.is_feedback.value()
                tx.run(create_edge_q, eparams)

                for si in range(len(edge.source_ids)):
                    var oparams = Python.dict()
                    oparams["src"] = edge.source_ids[si]
                    oparams["eid"] = edge.id
                    tx.run(link_out_q, oparams)

                for j in range(len(edge.destination_ids)):
                    var iparams = Python.dict()
                    iparams["eid"] = edge.id
                    iparams["dst"] = edge.destination_ids[j]
                    tx.run(link_in_q, iparams)
            tx.commit()
        finally:
            session.close()
        print("[Neo4j Orchestrator] Initialized workflow in Neo4j (" + String(len(nodes)) + " nodes, " + String(len(edges)) + " hyperedges).")

    def set_active_policy(self, policy: String) raises:
        """
        Persists the active placement policy and default objective weights into Neo4j
        as a singleton :ControlPolicy vertex matching northbound_api.py and heuristics.mojo.
        """
        var eta_w: Float64 = 0.0
        var carbon_w: Float64 = 0.0
        var kappa_w: Float64 = 0.0
        if policy == "ENERGY_AWARE":
            eta_w = 3.0
        elif policy == "CARBON_AWARE":
            carbon_w = 10.0
        elif policy == "COST_AWARE":
            kappa_w = 350.0
        elif policy == "BALANCED_GREEN":
            eta_w = 2.5
            carbon_w = 5.0
            kappa_w = 120.0

        var session = self.driver.session()
        var params = Python.dict()
        params["policy"] = policy
        params["lambda_w"] = 0.5
        params["mu_w"] = 0.01
        params["eta_w"] = eta_w
        params["carbon_w"] = carbon_w
        params["kappa_w"] = kappa_w
        session.run(
            "MERGE (p:ControlPolicy {id: 'active'}) "
            "SET p.policy = $policy, p.lambda_w = $lambda_w, p.mu_w = $mu_w, "
            "p.eta_w = $eta_w, p.carbon_w = $carbon_w, p.kappa_w = $kappa_w",
            params,
        )
        session.close()
        print("[Neo4j Orchestrator] Active placement policy set to: " + policy)

    def place_workflow_on_topology(self, nodes: List[WorkflowNode], policy: String = "LATENCY_FIRST") raises:
        """
        Places the workflow on EuropeanCoreTopology under the active placement policy, using the
        CPU, memory and bandwidth each node asks for. Saves the hosts (:NetworkNode) and links
        (:LINK) with what is left of them, and a :MAPPED_TO binding per placed node with what it
        reserved. Warns about each node that no host has room for.
        """
        var topo = EuropeanCoreTopology()
        var services = List[Service]()
        for i in range(len(nodes)):
            services.append(nodes[i].service())
        var host_ids = place_services(topo.nodes, topo.links, services, policy)

        self.ensure_indexes()
        var session = self.driver.session()
        session.run("MATCH (n:NetworkNode) DETACH DELETE n")
        var node_q = (
            "CREATE (:NetworkNode {id: $id, name: $name, cpu_capacity: $cpu_cap, "
            "memory_capacity: $mem_cap, available_cpu: $cpu_avail, available_memory: $mem_avail, "
            "node_type: $type})"
        )
        for i in range(len(topo.nodes)):
            var net_node = topo.nodes[i].copy()
            var p = Python.dict()
            p["id"] = net_node.id
            p["name"] = net_node.node_type
            p["cpu_cap"] = net_node.cpu_capacity
            p["mem_cap"] = net_node.memory_capacity
            p["cpu_avail"] = net_node.available_cpu
            p["mem_avail"] = net_node.available_memory
            p["type"] = "EDGE"
            session.run(node_q, p)

        var link_q = (
            "MATCH (src:NetworkNode {id: $src}), (dst:NetworkNode {id: $dst}) "
            "CREATE (src)-[:LINK {bandwidth: $bw, available_bandwidth: $bw_avail, latency: $lat}]->(dst)"
        )
        for i in range(len(topo.links)):
            var lnk = topo.links[i].copy()
            var lp = Python.dict()
            lp["src"] = lnk.source_id
            lp["dst"] = lnk.dest_id
            lp["bw"] = lnk.bandwidth
            lp["bw_avail"] = lnk.available_bandwidth
            lp["lat"] = lnk.latency
            session.run(link_q, lp)

        var mapped_cnt: Int = 0
        for i in range(len(services)):
            var bandwidth = services[i].bandwidth_required * BANDWIDTH_SAFETY_FACTOR
            if host_ids[i] == -1:
                print(
                    "   [Placement Warning] Node " + String(services[i].id) + " (" + services[i].service_type
                    + ") was not placed: no host has " + String(services[i].cpu_required) + " CPU, "
                    + String(services[i].memory_required) + " MB memory and " + String(bandwidth)
                    + " Mbps on one link free"
                )
                continue
            var mp = Python.dict()
            mp["sid"] = services[i].id
            mp["nid"] = host_ids[i]
            mp["cpu"] = services[i].cpu_required
            mp["memory"] = services[i].memory_required
            mp["bandwidth"] = bandwidth
            session.run(
                "MATCH (s:ServiceNode {id: $sid}), (n:NetworkNode {id: $nid}) "
                "CREATE (s)-[:MAPPED_TO {cpu: $cpu, memory: $memory, bandwidth: $bandwidth}]->(n)",
                mp,
            )
            mapped_cnt += 1

        session.close()
        print(
            "[Neo4j Orchestrator] Placed " + String(mapped_cnt) + " of " + String(len(services))
            + " ServiceNodes onto physical topology (policy=" + policy + ")."
        )

    def initialize_workflow_from_yaml(self, yaml_path: String, place_topology: Bool = False) raises:
        """
        Parses a YAML workflow definition and initializes nodes, hyperedges, and placement policy in Neo4j,
        optionally materializing physical :NetworkNode placement (:MAPPED_TO) bindings.
        """
        var parser = WorkflowParser()
        var workflow = parser.load_with_policy_from_yaml(yaml_path)
        var policy = workflow[2].copy()
        self.initialize_workflow(workflow[0], workflow[1])
        self.set_active_policy(policy)
        if place_topology:
            self.place_workflow_on_topology(workflow[0], policy)
        _ = self.check_cycles()

    def hot_swap_topology(self, new_edges: List[Hyperedge]) raises:
        """
        Atomically replaces active Hyperedge vertices and OUTFLOW/INFLOW links in Neo4j
        and restores readiness from completed sources without resetting ServiceNode states.
        """
        var feedback_ids = detect_feedback_edges(new_edges)
        var builtins = Python.import_module("builtins")
        var session = self.driver.session()
        try:
            var tx = session.begin_transaction()
            # Compare database identities, since a reload can reuse workflow IDs.
            var observed_nodes = builtins.dict(tx.run(
                "MATCH (n:ServiceNode) WHERE n.id IS NOT NULL "
                "RETURN collect([n.id, elementId(n)]) AS node_refs"
            ).single()["node_refs"])
            var locked_nodes = builtins.dict(tx.run(
                "MATCH (n:ServiceNode) WHERE n.id IS NOT NULL WITH n ORDER BY n.id "
                "SET n._hotswap_lock = true REMOVE n._hotswap_lock "
                "RETURN collect([n.id, elementId(n)]) AS node_refs"
            ).single()["node_refs"])
            if not Bool(observed_nodes.__eq__(locked_nodes)):
                raise Error("[Neo4j Orchestrator Error] The workflow changed during the hot-swap. Refresh the topology and retry.")
            var locked_ids = builtins.list(locked_nodes)
            var existing_ids = List[Int]()
            for ri in range(len(locked_ids)):
                existing_ids.append(atol(String(locked_ids[ri])))

            for i in range(len(new_edges)):
                var edge = new_edges[i].copy()
                if len(edge.source_ids) == 0 or len(edge.destination_ids) == 0:
                    raise Error("[Neo4j Orchestrator Error] Hyperedge '" + edge.label + "' (ID " + String(edge.id) + ") must define non-empty sources and destinations")
                for si in range(len(edge.source_ids)):
                    var src_id = edge.source_ids[si]
                    var found_src = False
                    for k in range(len(existing_ids)):
                        if existing_ids[k] == src_id:
                            found_src = True
                            break
                    if not found_src:
                        raise Error("[Neo4j Orchestrator Error] Hyperedge '" + edge.label + "' (ID " + String(edge.id) + ") references unknown source node ID: " + String(src_id))
                for dj in range(len(edge.destination_ids)):
                    var dst_id = edge.destination_ids[dj]
                    var found_dst = False
                    for k in range(len(existing_ids)):
                        if existing_ids[k] == dst_id:
                            found_dst = True
                            break
                    if not found_dst:
                        raise Error("[Neo4j Orchestrator Error] Hyperedge '" + edge.label + "' (ID " + String(edge.id) + ") references unknown destination node ID: " + String(dst_id))

            if len(existing_ids) == 0:
                # An empty swap on an empty graph must not touch a concurrent first load.
                tx.commit()
                print("[Neo4j Orchestrator] Hot-swapped topology atomically (0 hyperedges).")
                return
            tx.run("MATCH (e:Hyperedge) DETACH DELETE e")
            var create_edge_q = (
                "CREATE (:Hyperedge {id: $id, label: $label, status: $status, "
                "is_blocking: $is_blocking, is_feedback: $is_feedback, "
                "is_feedback_override: $is_feedback_override, ack_status: 'NONE'})"
            )
            var link_out_q = (
                "MATCH (src:ServiceNode {id: $src}), (e:Hyperedge {id: $eid}) "
                "CREATE (src)-[:OUTFLOW]->(e)"
            )
            var link_in_q = (
                "MATCH (e:Hyperedge {id: $eid}), (dst:ServiceNode {id: $dst}) "
                "CREATE (e)-[:INFLOW]->(dst)"
            )
            for i in range(len(new_edges)):
                var edge = new_edges[i].copy()
                var is_fb = edge.id in feedback_ids
                var init_status = String("ACTIVE") if is_fb else String("IDLE")
                var eparams = Python.dict()
                eparams["id"] = edge.id
                eparams["label"] = edge.label
                eparams["status"] = init_status
                eparams["is_blocking"] = edge.is_blocking
                eparams["is_feedback"] = is_fb
                eparams["is_feedback_override"] = Python.none()
                if edge.is_feedback is not None:
                    eparams["is_feedback_override"] = edge.is_feedback.value()
                tx.run(create_edge_q, eparams)

                for si in range(len(edge.source_ids)):
                    var oparams = Python.dict()
                    oparams["src"] = edge.source_ids[si]
                    oparams["eid"] = edge.id
                    tx.run(link_out_q, oparams)

                for j in range(len(edge.destination_ids)):
                    var iparams = Python.dict()
                    iparams["eid"] = edge.id
                    iparams["dst"] = edge.destination_ids[j]
                    tx.run(link_in_q, iparams)

            # Feedback edges already start ACTIVE. Keep their bootstrap state.
            tx.run(
                "MATCH (e:Hyperedge {status: 'IDLE'}) "
                "WHERE EXISTS { MATCH (:ServiceNode)-[:OUTFLOW]->(e) } "
                "AND NOT EXISTS { "
                "  MATCH (src:ServiceNode)-[:OUTFLOW]->(e) "
                "  WHERE coalesce(src.status, '') <> 'COMPLETED' "
                "} "
                "SET e.status = 'ACTIVE', "
                "    e.ack_status = CASE WHEN e.is_blocking THEN 'CONFIRMED' ELSE 'ASYNC_EMITTED' END"
            ).consume()
            tx.commit()
        finally:
            session.close()
        print("[Neo4j Orchestrator] Hot-swapped topology atomically (" + String(len(new_edges)) + " hyperedges).")

    def hot_swap_from_yaml(self, yaml_path: String) raises:
        """
        Loads updated hyperedges from YAML and commits an atomic hot-swap in Neo4j.
        """
        var parser = WorkflowParser()
        var new_edges = parser.load_edges_from_yaml(yaml_path)
        self.hot_swap_topology(new_edges)

    def _ready_condition(self) -> String:
        return (
            "("
            "  (coalesce(n.join_mode, 'ALL') = 'ALL' "
            "   AND NOT (n)<-[:INFLOW]-(:Hyperedge {status: 'IDLE'})) "
            "  OR "
            "  (n.join_mode = 'ANY' "
            "   AND (NOT (n)<-[:INFLOW]-(:Hyperedge) "
            "        OR EXISTS { MATCH (n)<-[:INFLOW]-(:Hyperedge {status: 'ACTIVE'}) }))"
            ") "
        )

    def claim_next_ready_node(
        self,
        session: PythonObject,
        worker_id: String = "worker-0",
        worker_slot: Int = 0,
        window: Int = 16,
        token: String = "",
    ) raises -> PythonObject:
        """
        Atomically claims a PENDING ServiceNode using a Contention-Spread Lock-Recheck
        Cypher query. Collecting up to `window` ready candidates and indexing by
        `worker_slot % sz` prevents head-of-line collisions across concurrent workers,
        while the post-lock recheck accounts for other claims and concurrent hot-swaps.
        Each claim receives a fresh token and an expiration from Neo4j's clock. A caller that
        passes its own token can still find the claim if the reply does not arrive.
        For a json_io node, the same statement reads its inputs and notes the executions they came from.
        """
        var builtins = Python.import_module("builtins")
        var ready = self._ready_condition()
        var claim_query = (
            "MATCH (n:ServiceNode {status: 'PENDING'}) WHERE " + ready +
            "WITH collect(n)[0..$window] AS cands "
            "WITH cands, size(cands) AS sz "
            "WHERE sz > 0 "
            "WITH cands[$worker_slot % sz] AS n "
            "SET n._claim_lock = $worker_id REMOVE n._claim_lock "
            "WITH n "
            "WHERE n.status = 'PENDING' AND " + ready +
            "WITH n, " + json_inputs() + "AS json_producers "
            "SET n.status = 'RUNNING', n.claimed_by = $worker_id, "
            "n.claim_token = $claim_token, n.claim_expires_ms = datetime.realtime().epochMillis + $lease_ms, "
            "n.execution_id = $claim_token, " + note_json_inputs() +
            "RETURN " + claim_columns()
        )
        var params = Python.dict()
        params["worker_id"] = worker_id
        params["worker_slot"] = worker_slot
        params["window"] = window
        params["claim_token"] = token if token != "" else _new_token()
        params["lease_ms"] = self.lease_ms

        for _attempt in range(3):
            var result = session.run(claim_query, params)
            var records = builtins.list(result)
            if len(records) > 0:
                return records[0]
            var check_res = session.run(
                "MATCH (n:ServiceNode {status: 'PENDING'}) WHERE " + ready + "RETURN count(n) AS cnt"
            )
            var cnt_list = builtins.list(check_res)
            if len(cnt_list) == 0 or atol(String(cnt_list[0]["cnt"])) == 0:
                break
        return Python.none()

    def recover_expired_claims(self, session: PythonObject) raises -> Int:
        """Reschedule opted-in nodes once, or fail the expired attempt and prune its dependents."""
        var builtins = Python.import_module("builtins")
        var candidates = builtins.list(session.run(
            "MATCH (n:ServiceNode {status: 'RUNNING'}) "
            "WHERE n.claim_token IS NOT NULL AND n.claim_expires_ms <= datetime.realtime().epochMillis "
            "RETURN n.id AS id, n.claim_token AS token ORDER BY n.id"
        ))
        var recovered = 0
        for i in range(len(candidates)):
            var candidate = candidates[i]
            var node_id = Int(py=candidate["id"])
            var token = String(candidate["token"])
            var tx = session.begin_transaction()
            try:
                var claim = lock_claim(tx, node_id, token, True)
                if claim is None:
                    continue
                var worker = String(claim["worker"])
                if Bool(claim["can_replay"]):
                    var params = Python.dict()
                    params["node_id"] = node_id
                    tx.run(
                        "MATCH (n:ServiceNode {id: $node_id}) "
                        "SET n.status = 'PENDING', n.crash_replays = 1 "
                        "REMOVE n.claim_token, n.claim_expires_ms, n.claimed_by",
                        params,
                    ).consume()
                    self._record_execution_provenance(tx, node_id, worker, "FAILED", "", "worker_lost")
                else:
                    self._fail_claimed_node(tx, node_id, worker, "worker_lost")
                tx.commit()
                recovered += 1
            finally:
                tx.close()
        return recovered

    def has_pending_worker_activity(self) raises -> Bool:
        """Tell a polling worker whether a claim can still complete, expire, or be taken."""
        self.wait_for_database()
        var session = self.driver.session()
        try:
            var record = session.run(
                "MATCH (n:ServiceNode) "
                "WHERE (n.status = 'RUNNING' AND n.claim_token IS NOT NULL AND n.claim_expires_ms IS NOT NULL) "
                "OR (n.status = 'PENDING' AND " + self._ready_condition() + ") "
                "RETURN n.id AS id LIMIT 1"
            ).single()
            return record is not None
        finally:
            session.close()

    def failed_node_count(self) raises -> Int:
        self.wait_for_database()
        var session = self.driver.session()
        try:
            return Int(py=session.run("MATCH (n:ServiceNode {status: 'FAILED'}) RETURN count(n) AS n").single()["n"])
        finally:
            session.close()

    def has_workflow(self) raises -> Bool:
        var session = self.driver.session()
        try:
            return session.run("MATCH (n:ServiceNode) RETURN n.id LIMIT 1").single() is not None
        finally:
            session.close()

    def run_orchestration_loop(mut self, worker_id: String = "worker-0", worker_slot: Int = 0) raises -> Bool:
        """
        Recover expired claims, then execute and finalize at most one ready node. Returns True
        if the node completed. False can mean that it failed or that none was ready, so a worker
        should go on while has_pending_worker_activity() returns True.

        A lost claim ends only that attempt, and a database error only this pass, once the
        database is back. Both return False and add to `interruptions`. The error is raised if
        the database stays away for reconnect_ms, or if passes keep failing without that.
        """
        try:
            var completed = self._run_pass(worker_id, worker_slot)
            self.failed_passes = 0
            return completed
        except error:
            self.interruptions += 1
            self.failed_passes += 1
            if self.failed_passes == MAX_DATABASE_ERRORS:
                raise Error(String(error))
            print("   [Control Plane] Worker pass failed: " + String(error))
            self.wait_for_database()
            return False

    def wait_for_database(self) raises:
        """Returns once Neo4j answers. Raises an error if that takes longer than reconnect_ms."""
        wait_for_database(self.driver, self.reconnect_ms)

    def _claim_or_take_up(
        mut self, session: PythonObject, worker_id: String, worker_slot: Int
    ) raises -> PythonObject:
        """
        Claims a ready node. If the reply to the last claim was lost, first looks whether it was
        made: nobody else would run that node before the claim expires.
        """
        if self.claiming_token != "":
            var held = find_live_claim(session, self.claiming_token)
            if held is not None:
                self.claiming_token = ""
                return held
        self.claiming_token = _new_token()
        var record = self.claim_next_ready_node(session, worker_id, worker_slot, token=self.claiming_token)
        self.claiming_token = ""
        return record

    def _give_up(mut self, node_id: Int, name: String, reason: String):
        """The claim is gone, so another worker decides what happens to the node."""
        self.interruptions += 1
        print("   [Control Plane] Gave up Node " + String(node_id) + " :: " + name + ": " + reason)

    def _save_result(
        self, session: PythonObject, node_id: Int, token: String, succeeded: Bool, output: String,
        reason: String, json_output: Optional[String],
    ) raises -> Bool:
        """
        Saves the output of a finished service, or why it failed. The service is not run again
        because of a database error: saving is retried while the claim can still be valid.
        Returns False if the claim is gone and the result was not saved.
        """
        var clock = Python.import_module("time")
        var until = Int(py=clock.monotonic_ns()) + self.lease_ms * 1_000_000
        var errors = 0
        while True:
            try:
                var saved: Bool
                if succeeded:
                    saved = self._mark_node_completed(session, node_id, token, output, json_output)
                else:
                    saved = self._mark_node_failed(session, node_id, token, reason, output)
                # An earlier try can have been saved although its reply was lost.
                return saved or (errors > 0 and result_was_saved(session, node_id, token))
            except error:
                errors += 1
                var left_ms = (until - Int(py=clock.monotonic_ns())) // 1_000_000
                if errors == MAX_DATABASE_ERRORS or left_ms <= 0:
                    raise Error(String(error))
                print("   [Control Plane] Could not save the result of Node " + String(node_id) + ", retrying: " + String(error))
                wait_for_database(self.driver, min(left_ms, self.reconnect_ms))

    def _run_pass(mut self, worker_id: String, worker_slot: Int) raises -> Bool:
        var session = self.driver.session()
        try:
            _ = self.recover_expired_claims(session)
            var record = self._claim_or_take_up(session, worker_id, worker_slot)
            if record is None:
                var message = self._describe_idle(session)
                if message != self.idle_message:  # Polling workers get here many times a second.
                    print("   [Control Plane] " + message)
                    self.idle_message = message^
                return False
            self.idle_message = ""

            var node_id = Int(py=record["id"])
            var name = String(record["name"])
            var platform = String(record["platform"])
            var image = String(record["image"])
            var token = String(record["claim_token"])
            print("   [Control Plane] Claimed Node " + String(node_id) + " :: " + name + " (worker=" + worker_id + ")")
            print("   [Control Plane] Executing on platform: " + platform + " with image: " + image)

            var succeeded = True
            var output = String("COMPLETED_LOCAL")
            var reason = String("service_failed")
            var exchange = JsonExchange()
            if platform != "" and image != "":
                try:
                    if Bool(record["json_io"]):
                        exchange = self._open_exchange(node_id, platform, record)
                    var lease = WorkerLease(session, node_id, token, self.lease_ms)
                    var policy = RunPolicy(
                        Int(py=record["timeout_ms"]), Int(py=record["max_attempts"]), Int(py=record["retry_delay_ms"])
                    )
                    var result = self.launcher.launch_monitored(platform, image, self.lease_ms, lease, exchange, policy)
                    succeeded = result[0]
                    output = result[1].copy()
                    if not succeeded:
                        reason = result[2].copy()
                except error:
                    if is_claim_lost(String(error)):
                        self._give_up(node_id, name, String(error))
                        return False
                    # The service could not be run here, for example because the disk is full.
                    succeeded = False
                    output = String(error)
                finally:
                    exchange.close()

            if not self._save_result(session, node_id, token, succeeded, output, reason, exchange.output):
                self._give_up(node_id, name, "Worker claim expired before the result was saved")
                return False
            return succeeded
        finally:
            session.close()

    def _open_exchange(
        self, node_id: Int, platform: String, claim: PythonObject
    ) raises -> JsonExchange:
        """Prepare the JSON files of a claimed node from the outputs its claim returned."""
        var rows = claim["json_producers"]
        var producers = List[JsonProducer]()
        for i in range(len(rows)):
            var producer = JsonProducer(Int(py=rows[i]["id"]))
            if rows[i]["output"] is not None:
                producer.output = String(rows[i]["output"])
            add_producer(producers, producer)
        var input = combine_inputs(producers, String(claim["json_input"]))
        if input:
            print("   [Data] Node " + String(node_id) + " reads " + describe_inputs(producers))
        return JsonExchange(platform, input, String(claim["json_fields"]))

    def _describe_idle(self, session: PythonObject) raises -> String:
        """Say why no node is ready: other workers still hold claims, or nothing is left to run."""
        var claims = Python.import_module("builtins").list(session.run(
            "MATCH (n:ServiceNode {status: 'RUNNING'}) "
            "WHERE n.claim_token IS NOT NULL AND n.claim_expires_ms IS NOT NULL "
            "RETURN n.id AS id, n.name AS name, n.claimed_by AS worker ORDER BY n.id"
        ))
        if len(claims) == 0:
            return "No pending ready nodes found. Workflow completed or blocked."
        var message = String("Waiting for ")
        for i in range(len(claims)):
            if i > 0:
                message += ", "
            var claim = claims[i]
            message += "Node " + String(claim["id"]) + " (" + String(claim["name"]) + ", claimed by " + String(claim["worker"]) + ")"
        return message + " to complete or its claim to expire."

    def _node_states(self, session: PythonObject) raises -> List[NodeState]:
        var rows = Python.import_module("builtins").list(session.run(
            "MATCH (n:ServiceNode) RETURN n.id AS id, n.name AS name, n.status AS status, "
            "coalesce(n.join_mode, 'ALL') AS join_mode, "
            "n.status = 'PENDING' AND " + self._ready_condition() + "AS ready, "
            "COUNT { (n)-[:EXECUTED]->(:ExecutionRecord {status: 'COMPLETED'}) } AS runs ORDER BY n.id"
        ))
        var nodes = List[NodeState]()
        for i in range(len(rows)):
            var row = rows[i]
            nodes.append(NodeState(
                Int(py=row["id"]), String(row["name"]), String(row["join_mode"]), String(row["status"]), Int(py=row["runs"]),
                Bool(row["ready"]),
            ))
        return nodes^

    def _read_edges(self, session: PythonObject) raises -> Tuple[List[Hyperedge], List[Bool]]:
        """The hyperedges as they are now, and for each whether it is a feedback hyperedge."""
        var rows = Python.import_module("builtins").list(session.run(
            "MATCH (e:Hyperedge) RETURN e.id AS id, e.label AS label, coalesce(e.is_feedback, false) AS is_feedback, "
            "[(source:ServiceNode)-[:OUTFLOW]->(e) | source.id] AS sources, "
            "[(e)-[:INFLOW]->(target:ServiceNode) | target.id] AS targets"
        ))
        var edges = List[Hyperedge]()
        var feedback = List[Bool]()
        for i in range(len(rows)):
            var row = rows[i]
            var sources = List[Int]()
            for id in row["sources"]:
                sources.append(Int(py=id))
            var targets = List[Int]()
            for id in row["targets"]:
                targets.append(Int(py=id))
            edges.append(Hyperedge(Int(py=row["id"]), String(row["label"]), sources, targets))
            feedback.append(Bool(row["is_feedback"]))
        return (edges^, feedback^)

    def report_failed_nodes(self, ended_because: String = "the run ended first") raises -> Bool:
        """
        Print how the run ended: terminal failures, claims that have no live owner, and nodes
        that did not run. `ended_because` explains those that no failure holds back. Returns
        False if there are failures or abandoned claims.
        """
        var session = self.driver.session()
        try:
            var builtins = Python.import_module("builtins")
            var records = builtins.list(session.run(
                "MATCH (n:ServiceNode) "
                "WHERE n.status = 'FAILED' OR (n.status = 'RUNNING' AND "
                "(n.claim_token IS NULL OR n.claim_expires_ms IS NULL "
                "OR n.claim_expires_ms <= datetime.realtime().epochMillis)) "
                "RETURN n.id AS id, n.name AS name, n.status AS status, n.failure_reason AS reason, "
                "coalesce(n.failure_detail, '') AS detail ORDER BY n.id"
            ))
            var nodes = self._node_states(session)
            var graph = self._read_edges(session)
            var unfinished = describe_unfinished(nodes, graph[0], graph[1], ended_because)
            if len(records) == 0:
                var title = String("WORKFLOW COMPLETED SUCCESSFULLY")
                for k in range(len(nodes)):
                    if nodes[k].runs == 0:
                        title = "WORKFLOW NOT FINISHED"
                print_run_summary(title, unfinished, nodes)
                return True
            var lines = List[String]()
            for i in range(len(records)):
                var record = records[i]
                var description = String("failed")
                if String(record["status"]) == "RUNNING":
                    description = "has an abandoned or untracked worker claim"
                elif record["reason"] is not None and String(record["reason"]) == "worker_lost":
                    description = "failed after losing its worker"
                elif String(record.get("detail", "")) != "":
                    description = "failed: " + String(record["detail"])
                lines.append("Node " + String(record["id"]) + " (" + String(record["name"]) + ") " + description)
            for i in range(len(unfinished)):
                lines.append(unfinished[i])
            print_run_summary("WORKFLOW COMPLETED WITH FAILURES", lines, nodes)
            return False
        finally:
            session.close()

    def check_cycles(self) raises -> Bool:
        """
        Runs a cycle detection query with a depth cap (1..20) to check for loop dependencies
        in the workflow. Returns True if a cycle is detected, otherwise False.
        """
        var session = self.driver.session()
        var builtins = Python.import_module("builtins")
        var cycle_query = (
            "MATCH path = (n:ServiceNode)-[:OUTFLOW|INFLOW*1..20]->(n) "
            "RETURN DISTINCT n.id AS id, n.name AS name, length(path) / 2 AS cycle_length"
        )
        var result = session.run(cycle_query)
        var records = builtins.list(result)
        var found_cycle = False
        for i in range(len(records)):
            var record = records[i]
            found_cycle = True
            var node_id = String(record["id"])
            var name = String(record["name"])
            var cycle_len = String(record["cycle_length"])
            print("   [Cycle Warning] Node " + name + " (ID: " + node_id + ") is part of a cycle of length " + cycle_len)
        session.close()
        return found_cycle

    def prune_downstream(self, session: PythonObject, failed_node_id: Int) raises:
        """
        Marks the nodes that can no longer run because of the failed node as 'BLOCKED', by the
        same rules as the in-memory backend (see find_blockers).
        """
        var nodes = self._node_states(session)
        var failed_at = -1
        for k in range(len(nodes)):
            if nodes[k].id == failed_node_id:
                nodes[k].status = "FAILED"
                failed_at = k
        var graph = self._read_edges(session)
        var blockers = find_blockers(nodes, graph[0], graph[1])
        var builtins = Python.import_module("builtins")
        var ids = builtins.list()
        for k in range(len(nodes)):
            if nodes[k].status == "PENDING" and failed_at in blockers[k]:
                ids.append(nodes[k].id)

        # Take the write locks in ID order, then check again: another worker may have claimed one.
        var parameters = Python.dict()
        parameters["ids"] = ids
        var records = builtins.list(session.run(
            "MATCH (downstream:ServiceNode) WHERE downstream.id IN $ids "
            "WITH downstream ORDER BY downstream.id "
            "SET downstream._prune_lock = true REMOVE downstream._prune_lock "
            "WITH downstream WHERE downstream.status = 'PENDING' "
            "SET downstream.status = 'BLOCKED' "
            "RETURN downstream.id AS id, downstream.name AS name",
            parameters,
        ))
        print("   [Fault Isolation] Pruning downstream nodes from failed Node " + String(failed_node_id))
        for i in range(len(records)):
            var record = records[i]
            var name = String(record["name"])
            var node_id = String(record["id"])
            print("   [Fault Isolation] -> Blocked downstream Node " + name + " (ID: " + node_id + ")")

    def _record_execution_provenance(
        self,
        session: PythonObject,
        node_id: Int,
        worker_id: String,
        status: String,
        output: String,
        failure_reason: String = "",
        failure_detail: String = "",
        json_output: Optional[String] = None,
    ) raises:
        """
        Appends an immutable :ExecutionRecord provenance vertex with the size and SHA-256 digest
        of the complete output, UTC timestamp, worker identity, runtime image, and active
        placement policy. A failed attempt has no output, so its record has no digest or size.
        A json_io node's record also has the size and digest of its JSON output, and a :USED
        relationship to each execution whose JSON output it read.
        """
        var hashlib = Python.import_module("hashlib")
        var dt_mod = Python.import_module("datetime")
        var builtins = Python.import_module("builtins")

        var sha256_hex = Python.none()
        var out_len = Python.none()
        if status == "COMPLETED":
            var raw_bytes = builtins.str(output).encode("utf-8")
            sha256_hex = hashlib.sha256(raw_bytes).hexdigest()
            out_len = builtins.len(raw_bytes)
        var json_sha256 = Python.none()
        var json_bytes = Python.none()
        if json_output:
            var raw_json = builtins.str(json_output.value()).encode("utf-8")
            json_sha256 = hashlib.sha256(raw_json).hexdigest()
            json_bytes = builtins.len(raw_json)
        var ts_utc = dt_mod.datetime.now(dt_mod.timezone.utc).isoformat()

        var prov_query = (
            "MATCH (n:ServiceNode {id: $node_id}) "
            "OPTIONAL MATCH (p:ControlPolicy {id: 'active'}) "
            "CREATE (n)-[:EXECUTED]->(r:ExecutionRecord {"
            "node_id: n.id, node_name: n.name, worker_id: $worker_id, "
            "status: $status, timestamp_utc: $ts, output_sha256: $sha256, "
            "output_bytes: $out_bytes, platform: n.platform, image: n.image, "
            "policy: coalesce(p.policy, 'LATENCY_FIRST'), failure_reason: $failure_reason, "
            "failure_detail: $failure_detail, "
            "execution_id: n.execution_id, json_sha256: $json_sha256, json_bytes: $json_bytes}) "
            "WITH r, n.json_input_executions AS inputs WHERE inputs IS NOT NULL "
            "MATCH (used:ExecutionRecord) WHERE used.execution_id IN inputs "
            "CREATE (r)-[:USED]->(used)"
        )
        var params = Python.dict()
        params["node_id"] = node_id
        params["worker_id"] = worker_id
        params["status"] = status
        params["ts"] = ts_utc
        params["sha256"] = sha256_hex
        params["out_bytes"] = out_len
        params["failure_reason"] = failure_reason
        params["failure_detail"] = failure_detail
        params["json_sha256"] = json_sha256
        params["json_bytes"] = json_bytes
        session.run(prov_query, params).consume()

    def _mark_node_completed(
        self, session: PythonObject, node_id: Int, claim_token: String, output: String = "",
        json_output: Optional[String] = None,
    ) raises -> Bool:
        """Finalize only the current attempt, together with its graph and provenance changes."""
        var tx = session.begin_transaction()
        try:
            var claim = lock_claim(tx, node_id, claim_token, False)
            if claim is None:
                return False
            var worker = String(claim["worker"])
            var records = self._complete_and_activate(tx, node_id, output_summary(output))
            self._record_execution_provenance(tx, node_id, worker, "COMPLETED", output, json_output=json_output)
            if json_output:
                var json_params = Python.dict()
                json_params["node_id"] = node_id
                json_params["json_output"] = json_output.value()
                tx.run(
                    "MATCH (n:ServiceNode {id: $node_id}) "
                    "SET n.json_output = $json_output, n.json_execution_id = n.execution_id",
                    json_params,
                ).consume()
            tx.commit()
            print("   [Control Plane] Node " + String(node_id) + " marked COMPLETED.")
            for i in range(len(records)):
                var record = records[i]
                var mode = String("Sync ACK") if Bool(record["is_blocking"]) else String("Async Thin Edge")
                print("   [" + mode + "] Activated Outbound Hyperedge: " + String(record["label"]) + " (" + String(record["ack_status"]) + ")")
            return True
        finally:
            tx.close()

    def _complete_and_activate(
        self, tx: PythonObject, node_id: Int, summary: String
    ) raises -> PythonObject:
        """Activate ready outbound edges and reset feedback iterations in the caller's transaction."""
        var complete_query = (
            "MATCH (n:ServiceNode {id: $node_id}) "
            "SET n.status = 'COMPLETED', n.last_output = $output, n.crash_replays = 0 "
            "REMOVE n.claim_token, n.claim_expires_ms, n.claimed_by, n.failure_reason, n.failure_detail "
            "WITH n "
            "OPTIONAL MATCH (n)-[:OUTFLOW]->(edge:Hyperedge) "
            "FOREACH (_ IN CASE WHEN edge IS NOT NULL THEN [1] ELSE [] END | "
            "  SET edge._act_lock = $node_id REMOVE edge._act_lock"
            ") "
            "WITH edge "
            "WHERE edge IS NOT NULL "
            "  AND NOT EXISTS {"
            "    MATCH (src:ServiceNode)-[:OUTFLOW]->(edge) "
            "    WHERE coalesce(src.status, '') <> 'COMPLETED'"
            "  } "
            "SET edge.status = 'ACTIVE', "
            "    edge.ack_status = CASE WHEN edge.is_blocking THEN 'CONFIRMED' ELSE 'ASYNC_EMITTED' END "
            "RETURN edge.id AS eid, edge.label AS label, edge.is_blocking AS is_blocking, "
            "       edge.is_feedback AS is_feedback, edge.ack_status AS ack_status"
        )
        var parameters = Python.dict()
        parameters["node_id"] = node_id
        parameters["output"] = summary

        var builtins = Python.import_module("builtins")
        var result = tx.run(complete_query, parameters)
        var records = builtins.list(result)
        var feedback_ids = builtins.list()
        for i in range(len(records)):
            var record = records[i]
            if record["is_feedback"] is not None and Bool(record["is_feedback"]):
                feedback_ids.append(record["eid"])

        if len(feedback_ids) > 0:
            # Distinct endpoints let Neo4j prune revisits during traversal. Include the
            # heads themselves and collect completed nodes before writing any new status.
            var reset_loop_q = (
                "MATCH (feedback:Hyperedge)-[:INFLOW]->(head:ServiceNode) "
                "WHERE feedback.id IN $feedback_ids AND feedback.is_feedback = true "
                "WITH DISTINCT head "
                "MATCH (head)-[:OUTFLOW|INFLOW*0..]->(n:ServiceNode) "
                "WITH DISTINCT head, n "
                "WHERE n.status = 'COMPLETED' "
                "WITH collect(DISTINCT n) AS reset_nodes "
                "UNWIND reset_nodes AS n "
                "SET n.status = 'PENDING' "
                "WITH n "
                "MATCH (n)-[:OUTFLOW]->(e:Hyperedge) "
                "WHERE coalesce(e.is_feedback, false) = false "
                "WITH DISTINCT e "
                "SET e.status = 'IDLE', e.ack_status = 'NONE'"
            )
            var reset_params = Python.dict()
            reset_params["feedback_ids"] = feedback_ids
            tx.run(reset_loop_q, reset_params).consume()
        return records^

    def _mark_node_failed(
        self, session: PythonObject, node_id: Int, claim_token: String,
        reason: String = "service_failed", detail: String = "",
    ) raises -> Bool:
        """Fail only the current attempt. The detail says what went wrong in the service."""
        var tx = session.begin_transaction()
        try:
            var claim = lock_claim(tx, node_id, claim_token, False)
            if claim is None:
                return False
            self._fail_claimed_node(tx, node_id, String(claim["worker"]), reason, detail)
            tx.commit()
            print("   [Control Plane] Node " + String(node_id) + " marked FAILED.")
            return True
        finally:
            tx.close()

    def _fail_claimed_node(
        self, tx: PythonObject, node_id: Int, worker: String, reason: String, detail: String = ""
    ) raises:
        var params = Python.dict()
        params["node_id"] = node_id
        params["reason"] = reason
        params["detail"] = detail
        tx.run(
            "MATCH (n:ServiceNode {id: $node_id}) "
            "SET n.status = 'FAILED', n.failure_reason = $reason, n.failure_detail = $detail "
            "REMOVE n.claim_token, n.claim_expires_ms, n.claimed_by",
            params,
        ).consume()
        self._record_execution_provenance(tx, node_id, worker, "FAILED", "", reason, detail)
        self.prune_downstream(tx, node_id)
