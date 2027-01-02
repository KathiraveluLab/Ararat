from std.collections import List, Dict
from std.python import Python
from src.core.workflow_node import WorkflowNode
from src.core.hyperedge import Hyperedge
from src.infra.launcher import ServiceLauncher, Unclaimed, command_line
from src.infra.fingerprint import Fingerprint, fingerprint_of
from src.infra.saved_results import FileResults, try_find, try_save
from src.infra.json_exchange import JsonExchange, JsonProducer, add_producer, combine_inputs, describe_inputs
from src.core.feedback import detect_feedback_edges
from src.core.loop_goal import LoopProgress, check_loop_goals, goal_node
from src.controller.run_summary import NodeState, RunOutcome, describe_blockers, find_blockers, print_run_summary


def _contains(ids: List[Int], target: Int) -> Bool:
    for i in range(len(ids)):
        if ids[i] == target:
            return True
    return False


struct AraratOrchestrator:
    """
    Logically centralized controller for Software-Defined Workflows (SDW).
    Manages the Control Plane and orchestrates events across the Directed Hypergraph (DHG).
    """
    var nodes: List[WorkflowNode]
    var hyperedges: List[Hyperedge]
    var launcher: ServiceLauncher
    var node_status: Dict[Int, String]
    var ack_signals: Dict[Int, Bool]
    var failures: List[String]
    var completed_runs: Dict[Int, Int]    # node id -> passes in which it completed
    var blocked_runs: Dict[Int, Int]      # node id -> passes in which a failure held it back
    var blocked_reason: Dict[Int, String] # node id -> what held it back last
    var pass_count: Int
    var feedback_ids: List[Int]
    # Built once per topology, so a pass never rescans every hyperedge:
    var node_index: Dict[Int, Int]        # node id -> position in self.nodes
    var incoming: List[List[Int]]         # per node: hyperedges into it, feedback left out
    var feedback_in: List[List[Int]]      # per node: feedback hyperedges into it
    var outgoing: List[List[Int]]         # per node: hyperedges it is a source of
    var outgoing_hits: List[List[Int]]    # how many times the node is listed in each of those
    var edge_dests: List[List[Int]]       # per hyperedge: destination node positions, once each
    var edge_is_feedback: List[Bool]
    # Per pass state:
    var edge_remaining: List[Int]         # sources of each hyperedge still to complete
    var active_in: List[Int]              # active incoming hyperedges per node
    var queued: List[Bool]
    var ready_heap: List[Int]             # ready nodes, smallest list position first
    var json_outputs: Dict[Int, String]   # node id -> latest JSON output, kept from pass to pass
    var loops: Dict[Int, LoopProgress]    # feedback hyperedge id -> rounds of its loop so far
    var use_saved: Bool                   # Take saved results of nodes that set reuse.
    var reused_runs: Dict[Int, Int]       # node id -> passes in which a saved result was used
    
    def __init__(out self, use_saved: Bool = True):
        self.use_saved = use_saved
        self.reused_runs = Dict[Int, Int]()
        self.nodes = List[WorkflowNode]()
        self.hyperedges = List[Hyperedge]()
        self.launcher = ServiceLauncher()
        self.node_status = Dict[Int, String]()
        self.ack_signals = Dict[Int, Bool]()
        self.failures = List[String]()
        self.completed_runs = Dict[Int, Int]()
        self.blocked_runs = Dict[Int, Int]()
        self.blocked_reason = Dict[Int, String]()
        self.pass_count = 0
        self.feedback_ids = List[Int]()
        self.node_index = Dict[Int, Int]()
        self.incoming = List[List[Int]]()
        self.feedback_in = List[List[Int]]()
        self.outgoing = List[List[Int]]()
        self.outgoing_hits = List[List[Int]]()
        self.edge_dests = List[List[Int]]()
        self.edge_is_feedback = List[Bool]()
        self.edge_remaining = List[Int]()
        self.active_in = List[Int]()
        self.queued = List[Bool]()
        self.ready_heap = List[Int]()
        self.json_outputs = Dict[Int, String]()
        self.loops = Dict[Int, LoopProgress]()
        
    def _validate_edges_against_nodes(self, edges: List[Hyperedge]) raises:
        """
        Verifies every hyperedge specifies non-empty source/destination lists
        and references only initialized nodes in self.node_status.
        """
        for i in range(len(edges)):
            var edge = edges[i].copy()
            if len(edge.source_ids) == 0:
                raise Error("[Orchestrator Error] Hyperedge '" + edge.label + "' (ID " + String(edge.id) + ") has empty sources")
            if len(edge.destination_ids) == 0:
                raise Error("[Orchestrator Error] Hyperedge '" + edge.label + "' (ID " + String(edge.id) + ") has empty destinations")
            for j in range(len(edge.source_ids)):
                var src_id = edge.source_ids[j]
                if src_id not in self.node_status:
                    raise Error("[Orchestrator Error] Hyperedge '" + edge.label + "' (ID " + String(edge.id) + ") references unknown source node ID: " + String(src_id))
            for j in range(len(edge.destination_ids)):
                var dst_id = edge.destination_ids[j]
                if dst_id not in self.node_status:
                    raise Error("[Orchestrator Error] Hyperedge '" + edge.label + "' (ID " + String(edge.id) + ") references unknown destination node ID: " + String(dst_id))

    def _check_loops(self, edges: List[Hyperedge]) raises -> List[Int]:
        """Finds the hyperedges that close a loop and checks the goals set on them."""
        var feedback_ids = detect_feedback_edges(edges)
        var json_fields = Dict[Int, String]()
        for i in range(len(self.nodes)):
            json_fields[self.nodes[i].id] = self.nodes[i].json_fields
        check_loop_goals(edges, feedback_ids, json_fields)
        return feedback_ids^

    def _finish_rounds(mut self) raises -> Bool:
        """
        Counts the rounds that this pass has completed. Returns True if every loop of the workflow
        has reached its goal or its limit, so that another pass has nothing left to do.
        """
        var open_loops = 0
        var ended_loops = 0
        for e in range(len(self.hyperedges)):
            if not self.edge_is_feedback[e]:
                continue
            ref edge = self.hyperedges[e]
            if edge.until == "" and edge.max_rounds == 0:
                open_loops += 1
                continue
            var progress = self.loops.get(edge.id, LoopProgress())
            if self.edge_remaining[e] == 0:
                var output = String("") if edge.until == "" else self.json_outputs[goal_node(edge)]
                progress.finish_round(edge.until, edge.max_rounds, output)
            if progress.ended == "":
                open_loops += 1
            else:
                ended_loops += 1
            self.loops[edge.id] = progress^
        return ended_loops > 0 and open_loops == 0

    def initialize_workflow(mut self, nodes: List[WorkflowNode], edges: List[Hyperedge]) raises:
        """
        Algorithm 1: Parse and set the workflow representation.
        Initializes the control plane state for all service nodes and validates hyperedge endpoints.
        """
        print("[Orchestrator] Initializing Ararat Workflow...")
        self.nodes = nodes.copy()
        self.node_status.clear()
        self.ack_signals.clear()
        self.failures.clear()
        self.completed_runs.clear()
        self.blocked_runs.clear()
        self.blocked_reason.clear()
        self.json_outputs.clear()
        self.loops.clear()
        self.reused_runs.clear()
        self.pass_count = 0
        
        # Algorithm 1: serviceInit for all nodes
        for i in range(len(self.nodes)):
            var node_id = self.nodes[i].id
            if node_id in self.node_status:
                raise Error("[Orchestrator Error] Duplicate node ID: " + String(node_id))
            var join_mode = self.nodes[i].join_mode
            if join_mode != "ALL" and join_mode != "ANY":
                raise Error("[Orchestrator Error] Unsupported join_mode '" + join_mode + "' for node ID " + String(node_id))
            self.node_status[node_id] = "PENDING"
            self.ack_signals[node_id] = False
            print("   -> Initializing Service Agent at Node " + String(node_id) + ": " + self.nodes[i].name)

        self._validate_edges_against_nodes(edges)
        self.feedback_ids = self._check_loops(edges)
        self.hyperedges = edges.copy()
        self._build_index()

    def emit_control_event(mut self, node_id: Int, event: String):
        """
        Emulates the RESTful control events sent via the Northbound interface.
        Decouples control from the data-plane execution.
        """
        print("   [Control Event] Node " + String(node_id) + " :: " + event)
        if event == "ACK_RECEIVED":
            self.ack_signals[node_id] = True

    def update_topology(mut self, new_edges: List[Hyperedge]) raises:
        """
        Section II.A: 'hot deployment of workflow definitions by managing and propagating the control'.
        Allows the Orchestrator to re-route data flows without process restart.
        """
        self._validate_edges_against_nodes(new_edges)
        self.feedback_ids = self._check_loops(new_edges)
        print("\n[Control Plane] !!! HOT-SWAPPING WORKFLOW TOPOLOGY !!!")
        self.hyperedges = new_edges.copy()
        self._build_index()
        for i in range(len(self.hyperedges)):
            print("   -> New Path Active: " + self.hyperedges[i].label)

    def run_simulation(mut self, iterations: Int, stop_on_failure: Bool = False) raises -> Bool:
        """
        Executes the closed-loop workflow for N iterations as defined in Equation 2, or until
        every loop has reached its goal or limit, or the first failure if stop_on_failure is set.
        Returns False if any node failed in any pass, True otherwise.
        """
        return self.run_iterations(iterations, stop_on_failure).succeeded

    def run_iterations(mut self, iterations: Int, stop_on_failure: Bool = False) raises -> RunOutcome:
        """Does the work of run_simulation, and also returns whether the workflow has finished."""
        print("\n" + "="*40)
        print(" Ararat SOFTWARE-DEFINED WORKFLOW ENGINE")
        print("="*40)
        print("Topology: Directed Hypergraph (DHG)")
        print("Loops: Cycles supported via iterative orchestration")
        
        for i in range(iterations):
            print("\n--- [Global Iteration " + String(i + 1) + "] ---")
            
            # Hot-Swap Simulation: at iteration 3, we update the topology
            if i == 2:
                # This would normally be triggered by a Northbound REST event
                print("   [Trigger] Dynamic update event received from Northbound API...")
            
            self.orchestrate_pass(stop_on_failure)
            if stop_on_failure and len(self.failures) > 0:
                break
            if self._finish_rounds():
                break

        var outcome = RunOutcome(succeeded=len(self.failures) == 0, finished=True)
        var lines = self.failures.copy()
        var nodes = self.node_states()
        for k in range(len(nodes)):
            var missed = self.blocked_runs.get(nodes[k].id, 0)
            if missed > 0:
                lines.append(
                    nodes[k].label() + " did not run in " + String(missed) + " of " + String(self.pass_count)
                    + " iterations: " + self.blocked_reason[nodes[k].id]
                )
            elif nodes[k].status == "PENDING":
                lines.append(nodes[k].label() + " did not run: stopped at the first failure (--stop-on-failure)")
        for e in range(len(self.hyperedges)):
            var id = self.hyperedges[e].id
            if self.edge_is_feedback[e] and id in self.loops:
                lines.append(self.loops[id].describe(self.hyperedges[e].label))
                if self.loops[id].ended == "":
                    outcome.finished = False
        print_run_summary(outcome.title(), lines, nodes)
        return outcome^

    def node_states(self) -> List[NodeState]:
        var states = List[NodeState]()
        for k in range(len(self.nodes)):
            var id = self.nodes[k].id
            states.append(NodeState(
                id, self.nodes[k].name, self.nodes[k].join_mode,
                self.node_status.get(id, "PENDING"), self.completed_runs.get(id, 0),
                reused=self.reused_runs.get(id, 0),
            ))
        return states^

    def orchestrate_pass(mut self, stop_on_failure: Bool = False) raises:
        """
        Orchestrates Algorithm 2: Service Executions across the DHG.
        Supports both Synchronous (Blocking) and Asynchronous (Thin) hyperedges.
        Each node runs at most once per pass, under the rules Neo4jOrchestrator uses: a
        hyperedge activates once all its sources have completed, an ALL node waits for all
        its incoming hyperedges and an ANY node for one of them. Feedback hyperedges carry
        a pass into the next one, so they do not hold nodes back within a pass. Ready nodes
        run in the order they are listed; nodes left waiting on a failure are blocked. With
        stop_on_failure, the pass ends at the first failure and other nodes stay pending.
        """
        self.pass_count += 1

        # Reset ACK signals and node states for fresh pass
        for k in range(len(self.nodes)):
            self.ack_signals[self.nodes[k].id] = False
            self.node_status[self.nodes[k].id] = "PENDING"
            self.active_in[k] = 0
            self.queued[k] = False
        for e in range(len(self.hyperedges)):
            self.edge_remaining[e] = len(self.hyperedges[e].source_ids)
        self.ready_heap.clear()
        for k in range(len(self.nodes)):
            if self._is_ready(k):
                self._push_ready(k)

        while len(self.ready_heap) > 0:
            var i = self._pop_ready()
            var node = self.nodes[i].copy()
            
            # 1. Trigger service via control plane
            self.emit_control_event(node.id, "TRIGGER_EXECUTION")
            
            # 2. Invoke Data Plane Service with Failure Tracking
            var execution_success = True
            if node.platform != "":
                try:
                    self._run_service(i)
                    self.node_status[node.id] = "COMPLETED"
                except err:
                    print("   [Orchestrator] ERROR: Service execution failed for Node " + String(node.id) + ": " + String(err))
                    self.node_status[node.id] = "FAILED"
                    # node_status is overwritten by later passes, so keep a separate record
                    self.failures.append("Node " + String(node.id) + " (" + node.name + ") failed in iteration " + String(self.pass_count) + ": " + String(err))
                    execution_success = False
            else:
                var dummy_input = Dict[String, Float64]()
                _ = self.nodes[i].process(dummy_input)
                self.node_status[node.id] = "COMPLETED"
            
            # 3. Propagate output through Hyperedges (Respecting Synchronicity)
            if execution_success:
                self.completed_runs[node.id] = self.completed_runs.get(node.id, 0) + 1
                var dummy_output = Dict[String, Float64]()
                self._propagate_data(node.id, dummy_output)
            else:
                print("   [Orchestrator] Step failed on Node " + String(node.id) + " — halting propagation down failed path.")
                if stop_on_failure:
                    break
        self._block_waiting_nodes()

    def _block_waiting_nodes(mut self) raises:
        """
        Marks the nodes that a failure in this pass kept from running, and remembers which one.
        """
        var states = self.node_states()
        var any_waiting = False
        for k in range(len(states)):
            any_waiting = any_waiting or states[k].status == "PENDING"
        if not any_waiting:
            return
        var blockers = find_blockers(states, self.hyperedges, self.edge_is_feedback)
        for k in range(len(states)):
            if states[k].status != "PENDING" or len(blockers[k]) == 0:
                continue
            var id = states[k].id
            self.node_status[id] = "BLOCKED"
            self.blocked_runs[id] = self.blocked_runs.get(id, 0) + 1
            self.blocked_reason[id] = describe_blockers(states, blockers[k])
            print("   [Fault Isolation] -> Blocked downstream Node " + states[k].name + " (ID: " + String(id) + ")")

    def _run_service(mut self, k: Int) raises:
        """Launch a node's service. A json_io node reads and writes JSON, see docs/USER-GUIDE.md."""
        var node = self.nodes[k].copy()
        if not node.json_io:
            var no_exchange = JsonExchange()
            _ = self._launch(node, no_exchange)
            return
        var producers = self._json_producers(k)
        var input = combine_inputs(producers, node.json_input)
        var before = Fingerprint()
        if node.reuse.enabled:
            before = fingerprint_of(node, input)
            if before.key == "":
                print("   [Reuse] The result of Node " + String(node.id) + " will not be saved: " + before.problem)
            elif self.use_saved:
                var saved = try_find(FileResults(), before)
                if saved:
                    print("   [Reuse] Node " + String(node.id) + " takes the result of " + saved.value().when())
                    self.json_outputs[node.id] = saved.value().output.copy()
                    self.reused_runs[node.id] = self.reused_runs.get(node.id, 0) + 1
                    return
        var exchange = JsonExchange(node.platform, input, node.json_fields)
        try:
            if exchange.input:
                print("   [Data] Node " + String(node.id) + " reads " + describe_inputs(producers))
            var stdout = self._launch(node, exchange)
            self.json_outputs[node.id] = exchange.output.value()
            if before.key != "":
                var id = String(Python.import_module("uuid").uuid4())
                try_save(
                    FileResults(), before, fingerprint_of(node, input), node.name, exchange.output.value(), stdout, id,
                    "in-memory backend",
                )
        finally:
            exchange.close()

    def _launch(self, node: WorkflowNode, mut exchange: JsonExchange) raises -> String:
        # The lease only sets how often Unclaimed is asked, which costs nothing.
        var result = self.launcher.launch_monitored(
            node.platform, node.image, 60_000, Unclaimed(), exchange, node.run_policy, command_line(node.arguments)
        )
        if not result[0]:
            raise Error(result[1])
        return result[1].copy()

    def _json_producers(self, k: Int) raises -> List[JsonProducer]:
        """
        The json_io sources of a node's incoming hyperedges. A forward hyperedge delivers once it is
        active in this pass. A feedback hyperedge delivers the latest output, usually of the last pass.
        """
        var producers = List[JsonProducer]()
        for f in range(len(self.incoming[k]) + len(self.feedback_in[k])):
            var forward = f < len(self.incoming[k])
            var e = self.incoming[k][f] if forward else self.feedback_in[k][f - len(self.incoming[k])]
            var delivers = not forward or self.edge_remaining[e] == 0
            for j in range(len(self.hyperedges[e].source_ids)):
                var source_id = self.hyperedges[e].source_ids[j]
                if not self.nodes[self.node_index[source_id]].json_io:
                    continue
                var producer = JsonProducer(source_id)
                if delivers and source_id in self.json_outputs:
                    producer.output = self.json_outputs[source_id].copy()
                add_producer(producers, producer)
        return producers^

    def _build_index(mut self):
        """
        Indexes the hyperedges by node, so a pass only touches the hyperedges of the nodes it
        runs. Called whenever the topology is set or hot swapped.
        """
        self.node_index = Dict[Int, Int]()
        self.incoming = List[List[Int]]()
        self.feedback_in = List[List[Int]]()
        self.outgoing = List[List[Int]]()
        self.outgoing_hits = List[List[Int]]()
        for k in range(len(self.nodes)):
            self.node_index[self.nodes[k].id] = k
            self.incoming.append(List[Int]())
            self.feedback_in.append(List[Int]())
            self.outgoing.append(List[Int]())
            self.outgoing_hits.append(List[Int]())
        self.edge_dests = List[List[Int]]()
        self.edge_is_feedback = List[Bool]()
        for e in range(len(self.hyperedges)):
            var is_feedback = _contains(self.feedback_ids, self.hyperedges[e].id)
            self.edge_is_feedback.append(is_feedback)
            var dests = List[Int]()
            for j in range(len(self.hyperedges[e].destination_ids)):
                var d = self.node_index.get(self.hyperedges[e].destination_ids[j], -1)
                if d >= 0 and not _contains(dests, d):
                    dests.append(d)
                    if is_feedback:
                        self.feedback_in[d].append(e)
                    else:
                        self.incoming[d].append(e)
            self.edge_dests.append(dests^)
            for j in range(len(self.hyperedges[e].source_ids)):
                var s = self.node_index.get(self.hyperedges[e].source_ids[j], -1)
                if s < 0:
                    continue
                # Hyperedges are visited in order, so a repeated source finds e at the end
                var last = len(self.outgoing[s]) - 1
                if last >= 0 and self.outgoing[s][last] == e:
                    self.outgoing_hits[s][last] += 1
                else:
                    self.outgoing[s].append(e)
                    self.outgoing_hits[s].append(1)
        self.edge_remaining = List[Int](length=len(self.hyperedges), fill=0)
        self.active_in = List[Int](length=len(self.nodes), fill=0)
        self.queued = List[Bool](length=len(self.nodes), fill=False)

    def _is_ready(self, k: Int) -> Bool:
        """
        An ALL node is ready when all its incoming hyperedges are active, an ANY node when
        one is, or when it has none. Feedback hyperedges are left out.
        """
        var total = len(self.incoming[k])
        if self.nodes[k].join_mode == "ANY":
            return total == 0 or self.active_in[k] > 0
        return self.active_in[k] == total

    def _push_ready(mut self, k: Int):
        """
        Queues a ready node. The heap keeps the smallest list position on top, so nodes run
        in the order they are listed whenever more than one is ready.
        """
        self.queued[k] = True
        self.ready_heap.append(k)
        var c = len(self.ready_heap) - 1
        while c > 0:
            var p = (c - 1) // 2
            if self.ready_heap[p] <= self.ready_heap[c]:
                break
            var t = self.ready_heap[p]
            self.ready_heap[p] = self.ready_heap[c]
            self.ready_heap[c] = t
            c = p

    def _pop_ready(mut self) -> Int:
        """
        Removes and returns the first listed ready node.
        """
        var top = self.ready_heap[0]
        var last = self.ready_heap.pop()
        var n = len(self.ready_heap)
        if n > 0:
            self.ready_heap[0] = last
            var p = 0
            while True:
                var l = 2 * p + 1
                if l >= n:
                    break
                var m = l
                if l + 1 < n and self.ready_heap[l + 1] < self.ready_heap[l]:
                    m = l + 1
                if self.ready_heap[p] <= self.ready_heap[m]:
                    break
                var t = self.ready_heap[p]
                self.ready_heap[p] = self.ready_heap[m]
                self.ready_heap[m] = t
                p = m
        return top

    def _propagate_data(mut self, source_id: Int, data: Dict[String, Float64]):
        """
        Finds all hyperedges where source_id is the origin and signals destinations,
        once every source of the hyperedge has completed.
        Implements Section III.A Synchronous/Asynchronous variants with ACK confirmation.
        """
        var src = self.node_index.get(source_id, -1)
        if src < 0:
            return
        for k in range(len(self.outgoing[src])):
            var e = self.outgoing[src][k]
            self.edge_remaining[e] -= self.outgoing_hits[src][k]
            if self.edge_remaining[e] != 0:
                continue
            # Every source has completed: the hyperedge is active from here on in this pass
            if not self.edge_is_feedback[e]:
                for j in range(len(self.edge_dests[e])):
                    var d = self.edge_dests[e][j]
                    self.active_in[d] += 1
                    if not self.queued[d] and self.node_status.get(self.nodes[d].id, "") == "PENDING" and self._is_ready(d):
                        self._push_ready(d)
            var edge = self.hyperedges[e].copy()
            if edge.is_blocking:
                print("   [Sync Signal] Awaiting ACK confirmation from destinations of " + edge.label + "...")
                edge.display()
                var all_acked = True
                for j in range(len(edge.destination_ids)):
                    var dest_id = edge.destination_ids[j]
                    self.emit_control_event(dest_id, "DATA_AVAILABLE")
                    # Destination signals receipt confirmation
                    self.emit_control_event(dest_id, "ACK_RECEIVED")
                    if not self.ack_signals.get(dest_id, False):
                        all_acked = False
                if all_acked:
                    print("   [Sync Signal] Synchronous ACK confirmed for " + edge.label)
                else:
                    print("   [Sync Signal] WARNING: Pending ACK for " + edge.label)
            else:
                print("   [Async Signal] Fire-and-forget update via Thin Edge " + edge.label)
                edge.display()
                for j in range(len(edge.destination_ids)):
                    self.emit_control_event(edge.destination_ids[j], "DATA_AVAILABLE")
