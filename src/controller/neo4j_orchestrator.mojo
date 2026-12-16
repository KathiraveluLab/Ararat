from std.python import Python, PythonObject
from std.collections import Dict, List
from src.infra.launcher import ServiceLauncher
from src.infra.parser import WorkflowParser
from src.core.workflow_node import WorkflowNode
from src.core.hyperedge import Hyperedge
from src.sim.topology import EuropeanCoreTopology
from src.optimization.heuristics import FineGrainedHeuristic, reserve_resources
from src.optimization.bandwidth_allocation import BandwidthAllocator
from src.core.service import Service


def _visit_for_back_edges(
    node: Int,
    edges: List[Hyperedge],
    mut state: Dict[Int, Int],
    mut feedback: List[Int],
) raises:
    """
    One DFS step. Node states: 0 = white (unvisited), 1 = grey (on current path), 2 = black (done).
    An edge that reaches a grey node closes a loop.
    """
    state[node] = 1
    for i in range(len(edges)):
        if edges[i].is_feedback is not None and edges[i].is_feedback.value():
            continue
        if not edges[i].has_source(node):
            continue
        for j in range(len(edges[i].destination_ids)):
            var nxt = edges[i].destination_ids[j]
            if state[nxt] == 1:
                if edges[i].is_feedback is None and edges[i].id not in feedback:
                    feedback.append(edges[i].id)
            elif state[nxt] == 0:
                _visit_for_back_edges(nxt, edges, state, feedback)
    state[node] = 2


def detect_feedback_edges(edges: List[Hyperedge]) raises -> List[Int]:
    """
    Returns the ids of the hyperedges that close a loop.
    An explicit is_feedback value is respected; otherwise back-edges are found with DFS,
    starting from nodes with no incoming edges, then from the lowest unvisited node id.
    Must stay consistent with detect_feedback_edges in scripts/northbound_api.py.
    """
    var feedback = List[Int]()
    var state = Dict[Int, Int]()
    var in_degree = Dict[Int, Int]()
    var node_ids = List[Int]()
    for i in range(len(edges)):
        var endpoints = edges[i].source_ids.copy()
        for j in range(len(edges[i].destination_ids)):
            endpoints.append(edges[i].destination_ids[j])
        for j in range(len(endpoints)):
            if endpoints[j] not in state:
                state[endpoints[j]] = 0
                in_degree[endpoints[j]] = 0
                node_ids.append(endpoints[j])
        if edges[i].is_feedback is not None and edges[i].is_feedback.value():
            feedback.append(edges[i].id)
            continue
        for j in range(len(edges[i].destination_ids)):
            in_degree[edges[i].destination_ids[j]] += 1

    sort(node_ids)
    for i in range(len(node_ids)):
        if in_degree[node_ids[i]] == 0 and state[node_ids[i]] == 0:
            _visit_for_back_edges(node_ids[i], edges, state, feedback)
    for i in range(len(node_ids)):
        if state[node_ids[i]] == 0:
            _visit_for_back_edges(node_ids[i], edges, state, feedback)
    return feedback^


struct Neo4jOrchestrator:
    """
    Stateless, database-driven orchestrator for Ararat.
    Coordinates execution of Directed Hypergraph (DHG) workflows directly
    using Neo4j as the shared state machine and control plane.
    """
    var driver: PythonObject
    var launcher: ServiceLauncher

    def __init__(out self, uri: String, auth_user: String, auth_pass: String) raises:
        """
        Initializes the connection to the Neo4j instance.
        """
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
        session.run("CREATE INDEX hyperedge_id IF NOT EXISTS FOR (e:Hyperedge) ON (e.id)")
        session.run("CREATE INDEX hyperedge_status IF NOT EXISTS FOR (e:Hyperedge) ON (e.status)")
        session.run("CREATE INDEX network_node_id IF NOT EXISTS FOR (n:NetworkNode) ON (n.id)")
        session.run("CREATE INDEX exec_record_ts IF NOT EXISTS FOR (r:ExecutionRecord) ON (r.timestamp_utc)")
        session.close()

    def initialize_workflow(self, nodes: List[WorkflowNode], edges: List[Hyperedge]) raises:
        """
        Persists a DHG workflow (ServiceNodes and intermediate Hyperedge vertices) into Neo4j.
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

        self.ensure_indexes()
        var session = self.driver.session()
        session.run("MATCH (n:ServiceNode) DETACH DELETE n")
        session.run("MATCH (e:Hyperedge) DETACH DELETE e")
        session.run("MATCH (r:ExecutionRecord) DETACH DELETE r")

        var create_node_q = (
            "CREATE (:ServiceNode {id: $id, name: $name, platform: $platform, "
            "image: $image, join_mode: $join_mode, status: 'PENDING', last_output: ''})"
        )
        for i in range(len(nodes)):
            var node = nodes[i].copy()
            var params = Python.dict()
            params["id"] = node.id
            params["name"] = node.name
            params["platform"] = node.platform
            params["image"] = node.image
            params["join_mode"] = node.join_mode
            session.run(create_node_q, params)

        var create_edge_q = (
            "CREATE (:Hyperedge {id: $id, label: $label, status: $status, "
            "is_blocking: $is_blocking, is_feedback: $is_feedback, ack_status: 'NONE'})"
        )
        var link_out_q = (
            "MATCH (src:ServiceNode {id: $src}), (e:Hyperedge {id: $eid}) "
            "CREATE (src)-[:OUTFLOW]->(e)"
        )
        var link_in_q = (
            "MATCH (e:Hyperedge {id: $eid}), (dst:ServiceNode {id: $dst}) "
            "CREATE (e)-[:INFLOW]->(dst)"
        )
        var feedback_ids = detect_feedback_edges(edges)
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
            session.run(create_edge_q, eparams)

            for si in range(len(edge.source_ids)):
                var oparams = Python.dict()
                oparams["src"] = edge.source_ids[si]
                oparams["eid"] = edge.id
                session.run(link_out_q, oparams)

            for j in range(len(edge.destination_ids)):
                var iparams = Python.dict()
                iparams["eid"] = edge.id
                iparams["dst"] = edge.destination_ids[j]
                session.run(link_in_q, iparams)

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
        Materializes the physical EuropeanCoreTopology (:NetworkNode and :LINK) in Neo4j,
        evaluates FineGrainedHeuristic under the active placement policy, reserves compute
        and outgoing link bandwidth capacities, and persists :MAPPED_TO bindings.
        """
        self.ensure_indexes()
        var topo = EuropeanCoreTopology()
        var fg = FineGrainedHeuristic()
        var bw_alloc = BandwidthAllocator()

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
            "CREATE (src)-[:LINK {bandwidth: $bw, latency: $lat}]->(dst)"
        )
        for i in range(len(topo.links)):
            var lnk = topo.links[i].copy()
            var lp = Python.dict()
            lp["src"] = lnk.source_id
            lp["dst"] = lnk.dest_id
            lp["bw"] = lnk.bandwidth
            lp["lat"] = lnk.latency
            session.run(link_q, lp)

        var mapped_cnt: Int = 0
        for i in range(len(nodes)):
            var wn = nodes[i].copy()
            var svc = Service(wn.id, wn.name, 15.0, 128.0, 100.0)
            var host_id = fg.allocate_service_by_policy(topo.nodes, topo.links, svc, policy)
            if host_id != -1:
                _ = reserve_resources(topo.nodes, host_id, svc)
                var req_bw = bw_alloc.calculate_required_bandwidth(svc.bandwidth_required, 1.1)
                for li in range(len(topo.links)):
                    if topo.links[li].source_id == host_id:
                        if bw_alloc.allocate_bandwidth(topo.links, host_id, topo.links[li].dest_id, req_bw):
                            break
                var mp = Python.dict()
                mp["sid"] = wn.id
                mp["nid"] = host_id
                session.run(
                    "MATCH (s:ServiceNode {id: $sid}), (n:NetworkNode {id: $nid}) CREATE (s)-[:MAPPED_TO]->(n)",
                    mp,
                )
                mapped_cnt += 1

        session.close()
        print("[Neo4j Orchestrator] Placed " + String(mapped_cnt) + " ServiceNodes onto physical topology (policy=" + policy + ").")

    def initialize_workflow_from_yaml(self, yaml_path: String, place_topology: Bool = False) raises:
        """
        Parses a YAML workflow definition and initializes nodes, hyperedges, and placement policy in Neo4j,
        optionally materializing physical :NetworkNode placement (:MAPPED_TO) bindings.
        """
        var parser = WorkflowParser()
        var nodes = parser.load_nodes_from_yaml(yaml_path)
        var edges = parser.load_edges_from_yaml(yaml_path)
        var policy = parser.load_policy_from_yaml(yaml_path)
        self.initialize_workflow(nodes, edges)
        self.set_active_policy(policy)
        if place_topology:
            self.place_workflow_on_topology(nodes, policy)
        _ = self.check_cycles()

    def hot_swap_topology(self, new_edges: List[Hyperedge]) raises:
        """
        Atomically replaces active Hyperedge vertices and OUTFLOW/INFLOW links in Neo4j
        without restarting orchestrator daemons or clearing active ServiceNode states.
        """
        var builtins = Python.import_module("builtins")
        var session = self.driver.session()
        var tx = session.begin_transaction()
        var existing_rows = builtins.list(tx.run("MATCH (n:ServiceNode) RETURN n.id AS id"))
        var existing_ids = List[Int]()
        for ri in range(len(existing_rows)):
            existing_ids.append(atol(String(existing_rows[ri]["id"])))

        for i in range(len(new_edges)):
            var edge = new_edges[i].copy()
            if len(edge.source_ids) == 0 or len(edge.destination_ids) == 0:
                tx.rollback()
                tx.close()
                session.close()
                raise Error("[Neo4j Orchestrator Error] Hyperedge '" + edge.label + "' (ID " + String(edge.id) + ") must define non-empty sources and destinations")
            for si in range(len(edge.source_ids)):
                var src_id = edge.source_ids[si]
                var found_src = False
                for k in range(len(existing_ids)):
                    if existing_ids[k] == src_id:
                        found_src = True
                        break
                if not found_src:
                    tx.rollback()
                    tx.close()
                    session.close()
                    raise Error("[Neo4j Orchestrator Error] Hyperedge '" + edge.label + "' (ID " + String(edge.id) + ") references unknown source node ID: " + String(src_id))
            for dj in range(len(edge.destination_ids)):
                var dst_id = edge.destination_ids[dj]
                var found_dst = False
                for k in range(len(existing_ids)):
                    if existing_ids[k] == dst_id:
                        found_dst = True
                        break
                if not found_dst:
                    tx.rollback()
                    tx.close()
                    session.close()
                    raise Error("[Neo4j Orchestrator Error] Hyperedge '" + edge.label + "' (ID " + String(edge.id) + ") references unknown destination node ID: " + String(dst_id))

        tx.run("MATCH (e:Hyperedge) DETACH DELETE e")
        var create_edge_q = (
            "CREATE (:Hyperedge {id: $id, label: $label, status: $status, "
            "is_blocking: $is_blocking, is_feedback: $is_feedback, ack_status: 'NONE'})"
        )
        var link_out_q = (
            "MATCH (src:ServiceNode {id: $src}), (e:Hyperedge {id: $eid}) "
            "CREATE (src)-[:OUTFLOW]->(e)"
        )
        var link_in_q = (
            "MATCH (e:Hyperedge {id: $eid}), (dst:ServiceNode {id: $dst}) "
            "CREATE (e)-[:INFLOW]->(dst)"
        )
        var feedback_ids = detect_feedback_edges(new_edges)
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
        tx.close()
        session.close()
        print("[Neo4j Orchestrator] Hot-swapped topology atomically (" + String(len(new_edges)) + " hyperedges).")

    def hot_swap_from_yaml(self, yaml_path: String) raises:
        """
        Loads updated hyperedges from YAML and commits an atomic hot-swap in Neo4j.
        """
        var parser = WorkflowParser()
        var new_edges = parser.load_edges_from_yaml(yaml_path)
        self.hot_swap_topology(new_edges)

    def claim_next_ready_node(
        self,
        session: PythonObject,
        worker_id: String = "worker-0",
        worker_slot: Int = 0,
        window: Int = 16,
    ) raises -> PythonObject:
        """
        Atomically claims a PENDING ServiceNode using a Contention-Spread Lock-Recheck
        Cypher query. Collecting up to `window` ready candidates and indexing by
        `worker_slot % sz` prevents head-of-line collisions across concurrent workers,
        while the post-lock status recheck preserves zero duplicate claims under READ COMMITTED.
        """
        var builtins = Python.import_module("builtins")
        var claim_query = (
            "MATCH (n:ServiceNode {status: 'PENDING'}) "
            "WHERE ("
            "  (coalesce(n.join_mode, 'ALL') = 'ALL' "
            "   AND NOT (n)<-[:INFLOW]-(:Hyperedge {status: 'IDLE'})) "
            "  OR "
            "  (n.join_mode = 'ANY' "
            "   AND (NOT (n)<-[:INFLOW]-(:Hyperedge) "
            "        OR EXISTS { MATCH (n)<-[:INFLOW]-(:Hyperedge {status: 'ACTIVE'}) }))"
            ") "
            "WITH collect(n)[0..$window] AS cands "
            "WITH cands, size(cands) AS sz "
            "WHERE sz > 0 "
            "WITH cands[$worker_slot % sz] AS n "
            "SET n._claim_lock = $worker_id "
            "WITH n "
            "WHERE n.status = 'PENDING' "
            "SET n.status = 'RUNNING', n.claimed_by = $worker_id "
            "REMOVE n._claim_lock "
            "RETURN n.id AS id, n.name AS name, n.platform AS platform, n.image AS image"
        )
        var params = Python.dict()
        params["worker_id"] = worker_id
        params["worker_slot"] = worker_slot
        params["window"] = window

        for _attempt in range(3):
            var result = session.run(claim_query, params)
            var records = builtins.list(result)
            if len(records) > 0:
                return records[0]
            var check_res = session.run(
                "MATCH (n:ServiceNode {status: 'PENDING'}) "
                "WHERE ("
                "  (coalesce(n.join_mode, 'ALL') = 'ALL' "
                "   AND NOT (n)<-[:INFLOW]-(:Hyperedge {status: 'IDLE'})) "
                "  OR "
                "  (n.join_mode = 'ANY' "
                "   AND (NOT (n)<-[:INFLOW]-(:Hyperedge) "
                "        OR EXISTS { MATCH (n)<-[:INFLOW]-(:Hyperedge {status: 'ACTIVE'}) }))"
                ") "
                "RETURN count(n) AS cnt"
            )
            var cnt_list = builtins.list(check_res)
            if len(cnt_list) == 0 or atol(String(cnt_list[0]["cnt"])) == 0:
                break
        return Python.none()

    def run_orchestration_loop(mut self, worker_id: String = "worker-0", worker_slot: Int = 0) raises -> Bool:
        """
        Executes a single pass of the stateless orchestration query:
        1. Atomically claim a PENDING ServiceNode whose incoming dependencies are satisfied.
        2. Execute the service implementation using the ServiceLauncher and capture stdout.
        3. Persist output context, propagate outbound hyperedges, and reset loop iterations on feedback.
        """
        var session = self.driver.session()
        var record = self.claim_next_ready_node(session, worker_id, worker_slot)
        if record is not None:
            var node_id = atol(String(record["id"]))
            var name = String(record["name"])
            var platform = String(record["platform"])
            var image = String(record["image"])

            print("\n   [Control Plane] Claimed Node " + String(node_id) + " :: " + name + " (worker=" + worker_id + ")")
            print("   [Control Plane] Executing on platform: " + platform + " with image: " + image)

            try:
                var output = String("COMPLETED_LOCAL")
                if platform != "" and image != "":
                    output = self.launcher.launch_container(platform, image, "")
                self._mark_node_completed(session, node_id, output, worker_id)
                session.close()
                return True
            except:
                print("   [Control Plane] ERROR: Execution failed for Node " + String(node_id))
                self._mark_node_failed(session, node_id, worker_id)
                self.prune_downstream(session, node_id)
                session.close()
                return False
        else:
            print("   [Control Plane] No pending ready nodes found. Workflow completed or blocked.")
            session.close()
            return False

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
        Finds service nodes downstream of the failed node (bounded to depth 20),
        excluding loop predecessors, and updates their status to 'BLOCKED' to isolate the failure.
        """
        var prune_query = (
            "MATCH (failed:ServiceNode {id: $failed_node_id}) "
            "MATCH path = (failed)-[:OUTFLOW|INFLOW*1..20]->(downstream:ServiceNode) "
            "WHERE downstream <> failed "
            "AND NOT (downstream)-[:OUTFLOW|INFLOW*1..20]->(failed) "
            "AND NOT ("
            "  coalesce(downstream.join_mode, 'ALL') = 'ANY' "
            "  AND EXISTS {"
            "    MATCH (alt:Hyperedge)-[:INFLOW]->(downstream) "
            "    WHERE NOT EXISTS {"
            "      MATCH (s:ServiceNode)-[:OUTFLOW]->(alt) "
            "      WHERE s.status IN ['FAILED', 'BLOCKED'] OR s = failed"
            "    }"
            "  }"
            ") "
            "SET downstream.status = 'BLOCKED' "
            "RETURN DISTINCT downstream.id AS id, downstream.name AS name"
        )
        var parameters = Python.dict()
        parameters["failed_node_id"] = failed_node_id

        var builtins = Python.import_module("builtins")
        var result = session.run(prune_query, parameters)
        var records = builtins.list(result)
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
        output_summary: String
    ) raises:
        """
        Appends an immutable :ExecutionRecord provenance vertex with SHA-256 output digest,
        UTC timestamp, worker identity, runtime image, and active placement policy.
        """
        var hashlib = Python.import_module("hashlib")
        var dt_mod = Python.import_module("datetime")
        var builtins = Python.import_module("builtins")

        var raw_bytes = builtins.str(output_summary).encode("utf-8")
        var sha256_hex = hashlib.sha256(raw_bytes).hexdigest()
        var ts_utc = dt_mod.datetime.now(dt_mod.timezone.utc).isoformat()
        var out_len = builtins.len(raw_bytes)

        var prov_query = (
            "MATCH (n:ServiceNode {id: $node_id}) "
            "OPTIONAL MATCH (p:ControlPolicy {id: 'active'}) "
            "CREATE (n)-[:EXECUTED]->(:ExecutionRecord {"
            "node_id: n.id, node_name: n.name, worker_id: $worker_id, "
            "status: $status, timestamp_utc: $ts, output_sha256: $sha256, "
            "output_bytes: $out_bytes, platform: n.platform, image: n.image, "
            "policy: coalesce(p.policy, 'LATENCY_FIRST')})"
        )
        var params = Python.dict()
        params["node_id"] = node_id
        params["worker_id"] = worker_id
        params["status"] = status
        params["ts"] = ts_utc
        params["sha256"] = sha256_hex
        params["out_bytes"] = out_len
        session.run(prov_query, params)

    def _mark_node_completed(
        self,
        session: PythonObject,
        node_id: Int,
        output_summary: String = "",
        worker_id: String = "worker-0"
    ) raises:
        """
        Marks a node as COMPLETED, persists output context, appends immutable execution
        provenance, and activates outbound hyperedges distinguishing synchronous and asynchronous edges.
        When activating a cycle-closing feedback edge, resets completed cycle vertices back to
        PENDING and non-feedback cycle hyperedges back to IDLE for the next loop iteration.
        """
        var complete_query = (
            "MATCH (n:ServiceNode {id: $node_id}) "
            "SET n.status = 'COMPLETED', n.last_output = $output "
            "WITH n "
            "OPTIONAL MATCH (n)-[:OUTFLOW]->(edge:Hyperedge) "
            "FOREACH (_ IN CASE WHEN edge IS NOT NULL THEN [1] ELSE [] END | "
            "  SET edge._act_lock = $node_id REMOVE edge._act_lock"
            ") "
            "WITH edge "
            "WHERE edge IS NOT NULL "
            "  AND NOT EXISTS {"
            "    MATCH (src:ServiceNode)-[:OUTFLOW]->(edge) "
            "    WHERE src.status <> 'COMPLETED'"
            "  } "
            "SET edge.status = 'ACTIVE', "
            "    edge.ack_status = CASE WHEN edge.is_blocking THEN 'CONFIRMED' ELSE 'ASYNC_EMITTED' END "
            "RETURN edge.id AS eid, edge.label AS label, edge.is_blocking AS is_blocking, "
            "       edge.is_feedback AS is_feedback, edge.ack_status AS ack_status"
        )
        var parameters = Python.dict()
        parameters["node_id"] = node_id
        parameters["output"] = output_summary

        var builtins = Python.import_module("builtins")
        var result = session.run(complete_query, parameters)
        var records = builtins.list(result)
        self._record_execution_provenance(session, node_id, worker_id, "COMPLETED", output_summary)
        print("   [Control Plane] Node " + String(node_id) + " marked COMPLETED.")
        var triggered_feedback = False
        for i in range(len(records)):
            var record = records[i]
            var mode = String("Sync ACK") if Bool(record["is_blocking"]) else String("Async Thin Edge")
            print("   [" + mode + "] Activated Outbound Hyperedge: " + String(record["label"]) + " (" + String(record["ack_status"]) + ")")
            if record["is_feedback"] is not None and Bool(record["is_feedback"]):
                triggered_feedback = True

        if triggered_feedback:
            var reset_loop_q = (
                "MATCH (n:ServiceNode) WHERE n.status = 'COMPLETED' "
                "SET n.status = 'PENDING' "
                "WITH count(n) AS reset_cnt "
                "MATCH (e:Hyperedge) WHERE coalesce(e.is_feedback, false) = false "
                "SET e.status = 'IDLE', e.ack_status = 'NONE'"
            )
            session.run(reset_loop_q)
            print("   [Feedback Loop] Reset cycle vertices to PENDING for next closed-loop iteration.")

    def _mark_node_failed(self, session: PythonObject, node_id: Int, worker_id: String = "worker-0") raises:
        """
        Marks a node as FAILED and records failure provenance.
        """
        var fail_query = (
            "MATCH (n:ServiceNode {id: $node_id}) "
            "SET n.status = 'FAILED' "
            "RETURN n.id"
        )
        var parameters = Python.dict()
        parameters["node_id"] = node_id
        session.run(fail_query, parameters)
        self._record_execution_provenance(session, node_id, worker_id, "FAILED", "")
        print("   [Control Plane] Node " + String(node_id) + " marked FAILED.")
