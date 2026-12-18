from std.collections import List, Dict
from src.core.workflow_node import WorkflowNode
from src.core.hyperedge import Hyperedge
from src.infra.launcher import ServiceLauncher
from src.controller.neo4j_orchestrator import detect_feedback_edges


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
    var pass_count: Int
    var feedback_ids: List[Int]
    
    def __init__(out self):
        self.nodes = List[WorkflowNode]()
        self.hyperedges = List[Hyperedge]()
        self.launcher = ServiceLauncher()
        self.node_status = Dict[Int, String]()
        self.ack_signals = Dict[Int, Bool]()
        self.failures = List[String]()
        self.pass_count = 0
        self.feedback_ids = List[Int]()
        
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
        self.feedback_ids = detect_feedback_edges(edges)
        self.hyperedges = edges.copy()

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
        self.feedback_ids = detect_feedback_edges(new_edges)
        print("\n[Control Plane] !!! HOT-SWAPPING WORKFLOW TOPOLOGY !!!")
        self.hyperedges = new_edges.copy()
        for i in range(len(self.hyperedges)):
            print("   -> New Path Active: " + self.hyperedges[i].label)

    def run_simulation(mut self, iterations: Int) -> Bool:
        """
        Executes the closed-loop workflow for N iterations as defined in Equation 2.
        Returns False if any node failed in any pass, True otherwise.
        """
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
            
            self.orchestrate_pass()
            
        var succeeded = len(self.failures) == 0
        print("\n" + "="*40)
        if succeeded:
            print(" WORKFLOW COMPLETED SUCCESSFULLY")
        else:
            print(" WORKFLOW COMPLETED WITH FAILURES")
            for i in range(len(self.failures)):
                print("   -> " + self.failures[i])
        print("="*40)
        return succeeded

    def orchestrate_pass(mut self):
        """
        Orchestrates Algorithm 2: Service Executions across the DHG.
        Supports both Synchronous (Blocking) and Asynchronous (Thin) hyperedges.
        Each node runs at most once per pass, under the rules Neo4jOrchestrator uses: a
        hyperedge activates once all its sources have completed, an ALL node waits for all
        its incoming hyperedges and an ANY node for one of them. Feedback hyperedges carry
        a pass into the next one, so they do not hold nodes back within a pass. Ready nodes
        run in the order they are listed; nodes left waiting on a failure are blocked.
        """
        self.pass_count += 1

        # Reset ACK signals and node states for fresh pass
        for k in range(len(self.nodes)):
            self.ack_signals[self.nodes[k].id] = False
            self.node_status[self.nodes[k].id] = "PENDING"

        while True:
            var i = self._next_ready_node()
            if i < 0:
                break
            var node = self.nodes[i].copy()
            
            # 1. Trigger service via control plane
            self.emit_control_event(node.id, "TRIGGER_EXECUTION")
            
            # 2. Invoke Data Plane Service with Failure Tracking
            var execution_success = True
            if node.platform != "":
                try:
                    _ = self.launcher.launch_container(node.platform, node.image, "")
                    self.node_status[node.id] = "COMPLETED"
                except err:
                    print("   [Orchestrator] ERROR: Service execution failed for Node " + String(node.id) + ": " + String(err))
                    self.node_status[node.id] = "FAILED"
                    # node_status is overwritten by later passes, so keep a separate record
                    self.failures.append("Node " + String(node.id) + " (" + node.name + ") failed in iteration " + String(self.pass_count))
                    execution_success = False
            else:
                var dummy_input = Dict[String, Float64]()
                _ = self.nodes[i].process(dummy_input)
                self.node_status[node.id] = "COMPLETED"
            
            # 3. Propagate output through Hyperedges (Respecting Synchronicity)
            if execution_success:
                var dummy_output = Dict[String, Float64]()
                self._propagate_data(node.id, dummy_output)
            else:
                print("   [Orchestrator] Step failed on Node " + String(node.id) + " — halting propagation down failed path.")

        for k in range(len(self.nodes)):
            var waiting = self.nodes[k].copy()
            if self.node_status.get(waiting.id, "") == "PENDING":
                self.node_status[waiting.id] = "BLOCKED"
                print("   [Fault Isolation] -> Blocked downstream Node " + waiting.name + " (ID: " + String(waiting.id) + ")")

    def _edge_active(self, edge: Hyperedge) -> Bool:
        """
        A hyperedge is active once every one of its sources has completed in this pass.
        """
        for j in range(len(edge.source_ids)):
            if self.node_status.get(edge.source_ids[j], "") != "COMPLETED":
                return False
        return True

    def _is_ready(self, node: WorkflowNode) -> Bool:
        """
        An ALL node is ready when all its incoming hyperedges are active, an ANY node when
        one is, or when it has none. Feedback hyperedges are left out.
        """
        var incoming = 0
        var active = 0
        for i in range(len(self.hyperedges)):
            var edge = self.hyperedges[i].copy()
            if _contains(self.feedback_ids, edge.id) or not _contains(edge.destination_ids, node.id):
                continue
            incoming += 1
            if self._edge_active(edge):
                active += 1
        if node.join_mode == "ANY":
            return incoming == 0 or active > 0
        return active == incoming

    def _next_ready_node(self) -> Int:
        """
        Returns the index of the first listed node that is pending and ready, or -1.
        """
        for i in range(len(self.nodes)):
            if self.node_status.get(self.nodes[i].id, "") == "PENDING" and self._is_ready(self.nodes[i]):
                return i
        return -1

    def _propagate_data(mut self, source_id: Int, data: Dict[String, Float64]):
        """
        Finds all hyperedges where source_id is the origin and signals destinations,
        once every source of the hyperedge has completed.
        Implements Section III.A Synchronous/Asynchronous variants with ACK confirmation.
        """
        for i in range(len(self.hyperedges)):
            var edge = self.hyperedges[i].copy()
            if edge.has_source(source_id) and self._edge_active(edge):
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


