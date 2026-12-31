from std.python import Python, PythonObject
from std.collections import Dict, List
from src.infra.launcher import ServiceLauncher, command_line, is_claim_lost, output_summary
from src.infra.fingerprint import Fingerprint
from src.infra.saved_results import SavedResult, try_find, try_save
from src.controller.active_run import ActiveRun, is_run_lost
from src.controller.neo4j_results import Neo4jResults
from src.controller.run_summary import NodeState, describe_unfinished, find_blockers, print_run_summary
from src.infra.json_exchange import JsonExchange, JsonProducer, add_producer, combine_inputs, describe_inputs
from src.controller.database_wait import wait_for_database
from src.controller.worker_lease import WorkerLease, claim_columns, find_live_claim, json_inputs, lock_claim, note_json_inputs, result_was_saved
from src.infra.parser import WorkflowParser
from src.core.workflow_node import WorkflowNode
from src.core.hyperedge import Hyperedge
from src.core.feedback import detect_feedback_edges
from src.core.loop_goal import check_loop_goals
from src.core.loops import find_loops
from src.controller.edge_store import check_endpoints, check_stored_goals, describe_loops, finish_round, reopen_ended_loops, replace_edges
from src.sim.topology import EuropeanCoreTopology
from src.optimization.placement import BANDWIDTH_SAFETY_FACTOR, place_services
from src.core.service import Service
from src.core.run_policy import RunPolicy


def _fingerprint_claim(claim: PythonObject, input: Optional[String]) raises -> Fingerprint:
    return Fingerprint.of(
        String(claim["platform"]), String(claim["image"]), String(claim["arguments"]), String(claim["json_fields"]),
        String(claim["reuse_files"]), input,
    )


def _new_token() raises -> String:
    return String(Python.import_module("uuid").uuid4())


# A worker gives up after this many passes, or attempts to save one result, that fail in a row
# while the database can be reached. Then the problem is not the connection.
comptime MAX_DATABASE_ERRORS = 3
# How many nodes of a loop check_cycles names.
comptime MAX_LOOP_NODES = 12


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
    var use_saved: Bool       # Take saved results of nodes that set reuse.
    var run: ActiveRun        # Which workflow this worker belongs to.

    def __init__(
        out self, uri: String, auth_user: String, auth_pass: String, lease_ms: Int = 30_000, reconnect_ms: Int = 60_000,
        use_saved: Bool = True,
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
        self.use_saved = use_saved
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
        self.run = ActiveRun(self.driver, lease_ms)
        print("[Neo4j Orchestrator] Connected to Neo4j database at: " + uri)

    def close(mut self) raises:
        """
        Signs off from the workflow, so that another one can be loaded, and closes the database connection.
        """
        self.run.close()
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

    def initialize_workflow(
        mut self, nodes: List[WorkflowNode], edges: List[Hyperedge], replace: Bool = False, workflow_name: String = ""
    ) raises:
        """
        Replaces the saved DHG workflow (ServiceNodes and intermediate Hyperedge vertices) in Neo4j
        in one transaction, so workers see either the old workflow or the complete new one.
        Initializes all ServiceNodes to PENDING, forward hyperedges to IDLE, and cycle-closing
        feedback hyperedges (see detect_feedback_edges) to ACTIVE (is_feedback=true) so closed-loop workflows
        bootstrap without deadlocking the entry node.
        Raises an error if another process still works on the saved workflow, unless replace is set.
        After this the orchestrator only works on the workflow that it loaded.
        """
        var declared_ids = List[Int]()
        var json_fields = Dict[Int, String]()
        for i in range(len(nodes)):
            declared_ids.append(nodes[i].id)
            json_fields[nodes[i].id] = nodes[i].json_fields
        check_endpoints(edges, declared_ids)
        var feedback_ids = detect_feedback_edges(edges)
        check_loop_goals(edges, feedback_ids, json_fields)
        self.ensure_indexes()
        for i in range(len(nodes)):
            if nodes[i].reuse.enabled:
                Neo4jResults(self.driver).prepare()
                break
        var session = self.driver.session(notifications_min_severity="OFF")
        try:
            # Workers must never see a node without its hyperedges. This locks the old nodes,
            # so a busy worker finishes its write first.
            var tx = self.run.begin_load(session, len(nodes), workflow_name, replace)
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
                "timeout_ms: $timeout_ms, max_attempts: $max_attempts, retry_delay_ms: $retry_delay_ms, "
                "arguments: $arguments, parameters: $parameters, reuse: $reuse, reuse_files: $reuse_files, run_id: $run_id})"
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
                params["arguments"] = node.arguments
                params["parameters"] = node.parameters
                params["reuse"] = node.reuse.enabled
                params["reuse_files"] = node.reuse.files
                params["run_id"] = self.run.loading
                tx.run(create_node_q, params)

            replace_edges(tx, edges, feedback_ids)
            tx.commit()
            self.run.loaded(workflow_name)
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
        var tx = session.begin_transaction()
        self.run.lock_in(tx)
        var params = Python.dict()
        params["policy"] = policy
        params["lambda_w"] = 0.5
        params["mu_w"] = 0.01
        params["eta_w"] = eta_w
        params["carbon_w"] = carbon_w
        params["kappa_w"] = kappa_w
        tx.run(
            "MERGE (p:ControlPolicy {id: 'active'}) "
            "SET p.policy = $policy, p.lambda_w = $lambda_w, p.mu_w = $mu_w, "
            "p.eta_w = $eta_w, p.carbon_w = $carbon_w, p.kappa_w = $kappa_w",
            params,
        )
        tx.commit()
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
        var tx = session.begin_transaction()
        self.run.lock_in(tx)
        tx.run("MATCH (n:NetworkNode) DETACH DELETE n")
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
            tx.run(node_q, p)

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
            tx.run(link_q, lp)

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
            tx.run(
                "MATCH (s:ServiceNode {id: $sid}), (n:NetworkNode {id: $nid}) "
                "CREATE (s)-[:MAPPED_TO {cpu: $cpu, memory: $memory, bandwidth: $bandwidth}]->(n)",
                mp,
            )
            mapped_cnt += 1

        tx.commit()
        session.close()
        print(
            "[Neo4j Orchestrator] Placed " + String(mapped_cnt) + " of " + String(len(services))
            + " ServiceNodes onto physical topology (policy=" + policy + ")."
        )

    def initialize_workflow_from_yaml(
        mut self, yaml_path: String, place_topology: Bool = False, settings: Dict[String, String] = Dict[String, String](),
        replace: Bool = False,
    ) raises:
        """
        Parses a YAML workflow definition and initializes nodes, hyperedges, and placement policy in Neo4j,
        optionally materializing physical :NetworkNode placement (:MAPPED_TO) bindings. The settings replace
        the values of the file's parameters. See initialize_workflow for replace.
        """
        var parser = WorkflowParser(settings)
        var workflow = parser.load_with_policy_from_yaml(yaml_path)
        var policy = workflow[2].copy()
        self.initialize_workflow(workflow[0], workflow[1], replace, parser.workflow_name)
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
            self.run.check_in(tx)  # From here on, the locks keep the run from being replaced.
            if not Bool(observed_nodes.__eq__(locked_nodes)):
                raise Error("[Neo4j Orchestrator Error] The workflow changed during the hot-swap. Refresh the topology and retry.")
            var locked_ids = builtins.list(locked_nodes)
            var existing_ids = List[Int]()
            for ri in range(len(locked_ids)):
                existing_ids.append(atol(String(locked_ids[ri])))
            check_endpoints(new_edges, existing_ids)
            check_stored_goals(tx, new_edges, feedback_ids)

            if len(existing_ids) == 0:
                # An empty swap on an empty graph must not touch a concurrent first load.
                tx.commit()
                print("[Neo4j Orchestrator] Hot-swapped topology atomically (0 hyperedges).")
                return
            replace_edges(tx, new_edges, feedback_ids)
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
        var ready = self._ready_condition() + self.run.node_condition()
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
        params["run_id"] = self.run.run_id

        for _attempt in range(3):
            var result = session.run(claim_query, params)
            var records = builtins.list(result)
            if len(records) > 0:
                return records[0]
            var check_res = session.run(
                "MATCH (n:ServiceNode {status: 'PENDING'}) WHERE " + ready + "RETURN count(n) AS cnt", params
            )
            var cnt_list = builtins.list(check_res)
            if len(cnt_list) == 0 or atol(String(cnt_list[0]["cnt"])) == 0:
                break
        return Python.none()

    def recover_expired_claims(self, session: PythonObject) raises -> Int:
        """Reschedule opted-in nodes once, or fail the expired attempt and prune its dependents."""
        var builtins = Python.import_module("builtins")
        var parameters = Python.dict()
        parameters["run_id"] = self.run.run_id
        var candidates = builtins.list(session.run(
            "MATCH (n:ServiceNode {status: 'RUNNING'}) "
            "WHERE n.claim_token IS NOT NULL AND n.claim_expires_ms <= datetime.realtime().epochMillis "
            + self.run.node_condition() + "RETURN n.id AS id, n.claim_token AS token ORDER BY n.id",
            parameters,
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

    def join_workflow(mut self) raises -> Bool:
        """
        Work only on the workflow that is saved now, as a worker that did not load it. Returns False if there is none.
        Without this, a worker that has not loaded a workflow takes the nodes of whichever one is loaded.
        """
        return self.run.join()

    def run_orchestration_loop(mut self, worker_id: String = "worker-0", worker_slot: Int = 0) raises -> Bool:
        """
        Recover expired claims, then execute and finalize at most one ready node. Returns True
        if the node completed. False can mean that it failed or that none was ready, so a worker
        should go on while has_pending_worker_activity() returns True.

        A lost claim ends only that attempt, and a database error only this pass, once the
        database is back. Both return False and add to `interruptions`. The error is raised if
        the database stays away for reconnect_ms, or if passes keep failing without that. It is also
        raised, at once, if another workflow replaced the one that this worker loaded or joined.
        """
        try:
            var completed = self._run_pass(worker_id, worker_slot)
            self.failed_passes = 0
            return completed
        except error:
            if is_run_lost(String(error)):
                raise Error(String(error))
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
        reason: String, json_output: Optional[String], reused: Optional[SavedResult] = None,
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
                    saved = self._mark_node_completed(session, node_id, token, output, json_output, reused)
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
            if self.run.run_id != "" or self.run.present:
                self.run.stay(worker_id)
            _ = self.recover_expired_claims(session)
            var record = self._claim_or_take_up(session, worker_id, worker_slot)
            if record is None:
                self.run.rest()
                var message = self._describe_idle(session)
                if message != self.idle_message:  # Polling workers get here many times a second.
                    print("   [Control Plane] " + message)
                    self.idle_message = message^
                return False
            self.idle_message = ""
            self.run.try_to_stay(worker_id)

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
            var before = Fingerprint()
            var reused: Optional[SavedResult] = None
            if platform != "" and image != "":
                try:
                    if Bool(record["json_io"]):
                        exchange = self._open_exchange(node_id, platform, record)
                    if Bool(record["reuse"]):
                        before = _fingerprint_claim(record, exchange.input)
                        if before.key == "":
                            print("   [Reuse] The result of Node " + String(node_id) + " will not be saved: " + before.problem)
                        elif self.use_saved:
                            reused = try_find(Neo4jResults(self.driver), before)
                    if reused:
                        print("   [Reuse] Node " + String(node_id) + " takes the result of " + reused.value().when())
                        return self._finish_reused(session, node_id, name, token, reused.value())
                    var lease = WorkerLease(session, node_id, token, self.lease_ms)
                    var policy = RunPolicy(
                        Int(py=record["timeout_ms"]), Int(py=record["max_attempts"]), Int(py=record["retry_delay_ms"])
                    )
                    var result = self.launcher.launch_monitored(
                        platform, image, self.lease_ms, lease, exchange, policy, command_line(String(record["arguments"]))
                    )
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

            self.run.try_to_stay(worker_id)
            if not self._save_result(session, node_id, token, succeeded, output, reason, exchange.output):
                self._give_up(node_id, name, "Worker claim expired before the result was saved")
                return False
            if succeeded and before.key != "":
                try_save(
                    Neo4jResults(self.driver), before, _fingerprint_claim(record, exchange.input), name,
                    exchange.output.value(), output, token, worker_id,
                )
            return succeeded
        finally:
            session.close()

    def _finish_reused(
        mut self, session: PythonObject, node_id: Int, name: String, token: String, reused: SavedResult
    ) raises -> Bool:
        """Complete a claimed node with a saved result instead of starting its service."""
        if self._save_result(session, node_id, token, True, reused.summary, "", reused.output.copy(), reused.copy()):
            return True
        self._give_up(node_id, name, "Worker claim expired before the result was saved")
        return False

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
        var params = Python.dict()
        params["reused_from"] = "reused_from"  # As a parameter, so that Neo4j does not warn before the first one exists.
        var rows = Python.import_module("builtins").list(session.run(
            "MATCH (n:ServiceNode) RETURN n.id AS id, n.name AS name, n.status AS status, "
            "coalesce(n.join_mode, 'ALL') AS join_mode, "
            "n.status = 'PENDING' AND " + self._ready_condition() + "AS ready, "
            "COUNT { (n)-[:EXECUTED]->(:ExecutionRecord {status: 'COMPLETED'}) } AS runs, "
            "COUNT { MATCH (n)-[:EXECUTED]->(r:ExecutionRecord) WHERE coalesce(r[$reused_from], '') <> '' } AS reused "
            "ORDER BY n.id",
            params,
        ))
        var nodes = List[NodeState]()
        for i in range(len(rows)):
            var row = rows[i]
            nodes.append(NodeState(
                Int(py=row["id"]), String(row["name"]), String(row["join_mode"]), String(row["status"]), Int(py=row["runs"]),
                Bool(row["ready"]), Int(py=row["reused"]),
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
            var loops = describe_loops(session)
            self.run.check()  # Never report on a workflow that took the place of this one.
            for i in range(len(loops[0])):
                unfinished.append(loops[0][i])
            if len(records) == 0:
                var title = String("WORKFLOW COMPLETED SUCCESSFULLY") if loops[1] else String("WORKFLOW NOT FINISHED")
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

    def json_outputs(self) raises -> Dict[Int, String]:
        """The latest JSON output of every node that has written one."""
        var outputs = Dict[Int, String]()
        var params = Python.dict()
        params["output"] = "json_output"
        var session = self.driver.session()
        try:
            for row in Python.import_module("builtins").list(session.run(
                "MATCH (n:ServiceNode) WHERE n[$output] IS NOT NULL RETURN n.id AS id, n[$output] AS output", params
            )):
                outputs[Int(py=row["id"])] = String(row["output"])
        finally:
            session.close()
        return outputs^

    def node_states(self) raises -> List[NodeState]:
        var session = self.driver.session()
        try:
            return self._node_states(session)
        finally:
            session.close()

    def check_cycles(self) raises -> Bool:
        """
        Prints a line for each loop in the saved workflow, with its nodes and the feedback hyperedges that close
        it. Loops that share nodes are one line. Returns True if there is a loop, otherwise False.
        """
        var session = self.driver.session()
        try:
            var graph = self._read_edges(session)
            var loops = find_loops(graph[0])
            if len(loops.groups) == 0:
                return False
            var names = Python.import_module("builtins").dict(session.run(
                "MATCH (n:ServiceNode) RETURN collect([n.id, n.name]) AS names"
            ).single()["names"])
            for g in range(len(loops.groups)):
                ref group = loops.groups[g]
                var line = String(len(group)) + (" node: " if len(group) == 1 else " nodes: ")
                for k in range(min(len(group), MAX_LOOP_NODES)):
                    line += (", " if k > 0 else "") + String(names[group[k]]) + " (ID: " + String(group[k]) + ")"
                if len(group) > MAX_LOOP_NODES:
                    line += " and " + String(len(group) - MAX_LOOP_NODES) + " more"
                var closing = String("")
                for e in range(len(graph[0])):
                    if graph[1][e] and loops.closed_by(graph[0][e]) == g:
                        closing += (", " if closing != "" else "") + graph[0][e].label
                print("   [Cycle Warning] Loop of " + line + ("" if closing == "" else ". Closed by " + closing))
            return True
        finally:
            session.close()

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
        parameters["run_id"] = self.run.run_id
        var records = builtins.list(session.run(
            "MATCH (n:ServiceNode) WHERE n.id IN $ids " + self.run.node_condition() + "WITH n AS downstream "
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
        reused: Optional[SavedResult] = None,
    ) raises:
        """
        Appends an immutable :ExecutionRecord provenance vertex with the size and SHA-256 digest
        of the complete output, UTC timestamp, worker identity, runtime image, and active
        placement policy. A failed attempt has no output, so its record has no digest or size.
        A json_io node's record also has the size and digest of its JSON output, and a :USED
        relationship to each execution whose JSON output it read. A reused result has the digest of what
        the service printed when it ran, and `reused_from` says which execution that was.
        """
        var hashlib = Python.import_module("hashlib")
        var dt_mod = Python.import_module("datetime")
        var builtins = Python.import_module("builtins")

        var sha256_hex = Python.none()
        var out_len = Python.none()
        if reused:
            sha256_hex = PythonObject(reused.value().stdout_sha256)
            out_len = PythonObject(reused.value().stdout_bytes)
        elif status == "COMPLETED":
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
            "execution_id: n.execution_id, json_sha256: $json_sha256, json_bytes: $json_bytes, "
            "arguments: coalesce(n.arguments, ''), parameters: coalesce(n.parameters, ''), "
            "reused_from: $reused_from, reused_worker: $reused_worker, reused_time: $reused_time}) "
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
        params["reused_from"] = reused.value().execution_id if reused else String("")
        params["reused_worker"] = reused.value().worker_id if reused else String("")
        params["reused_time"] = reused.value().finished_at if reused else String("")
        session.run(prov_query, params).consume()

    def _mark_node_completed(
        self, session: PythonObject, node_id: Int, claim_token: String, output: String = "",
        json_output: Optional[String] = None, reused: Optional[SavedResult] = None,
    ) raises -> Bool:
        """Finalize only the current attempt, together with its graph and provenance changes."""
        var tx = session.begin_transaction()
        try:
            var claim = lock_claim(tx, node_id, claim_token, False)
            if claim is None:
                return False
            var worker = String(claim["worker"])
            var records = self._complete_and_activate(tx, node_id, output_summary(output), json_output)
            self._record_execution_provenance(tx, node_id, worker, "COMPLETED", output, json_output=json_output, reused=reused)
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
        self, tx: PythonObject, node_id: Int, summary: String, json_output: Optional[String] = None
    ) raises -> PythonObject:
        """
        Activate ready outbound edges in the caller's transaction, and start the next round of each
        loop that they close, unless the loop has reached its goal or its limit.
        """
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
            "       edge.is_feedback AS is_feedback, edge.ack_status AS ack_status, "
            "       coalesce(edge.until, '') AS until, coalesce(edge.max_rounds, 0) AS max_rounds, "
            "       coalesce(edge.rounds, 0) AS rounds, coalesce(edge.last_value, '') AS last_value, $node_id AS source"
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
            if record["is_feedback"] is None or not Bool(record["is_feedback"]):
                continue
            if String(record["until"]) != "" or Int(py=record["max_rounds"]) > 0:
                var progress = finish_round(tx, record, node_id, json_output)
                if progress.ended != "":
                    print("   [Control Plane] " + progress.describe(String(record["label"])))
                    continue
            feedback_ids.append(record["eid"])

        if len(feedback_ids) > 0:
            # Distinct endpoints let Neo4j prune revisits during traversal. Include the
            # heads themselves and collect completed nodes before writing any new status.
            # Do not follow other feedback hyperedges: a round of an inner loop must not restart
            # the start of the loop around it.
            var reset_loop_q = (
                "MATCH (feedback:Hyperedge)-[:INFLOW]->(head:ServiceNode) "
                "WHERE feedback.id IN $feedback_ids AND feedback.is_feedback = true "
                "WITH DISTINCT head "
                "MATCH path = (head)-[:OUTFLOW|INFLOW*0..]->(n:ServiceNode) "
                "WHERE all(x IN nodes(path) WHERE NOT coalesce(x.is_feedback, false)) "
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
            reopen_ended_loops(tx)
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
