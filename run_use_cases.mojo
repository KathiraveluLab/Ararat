from std.collections import List
from src.core.workflow_node import WorkflowNode
from src.core.hyperedge import Hyperedge
from src.controller.sdn import AraratOrchestrator
from src.infra.parser import WorkflowParser
from src.sim.topology import EuropeanCoreTopology
from src.optimization.heuristics import FineGrainedHeuristic, CoarseGrainedHeuristic, reserve_resources
from src.optimization.bandwidth_allocation import BandwidthAllocator
from src.core.service import Service
from std.python import Python
from src.controller.runner import run_workflow


def run_neuromodulation_sim() raises:
    """
    Executes the Neuromodulation Control System simulation featuring a closed-loop
    interaction represented as a Directed Hypergraph (DHG).
    """
    var orchestrator = AraratOrchestrator()

    var pm_node = WorkflowNode(0, "Sensing Agent")
    var fe_node = WorkflowNode(1, "Feature Extractor")
    var ctl_node = WorkflowNode(2, "Controller (CTL)")
    var stim_node = WorkflowNode(3, "Stimulator Agent")

    pm_node.update_context("gamma_band_power", 0.05)
    ctl_node.update_context("stimulation_frequency", 60.0)
    ctl_node.update_context("stimulation_amplitude", 1.0)

    var nodes = List[WorkflowNode]()
    nodes.append(pm_node^)
    nodes.append(fe_node^)
    nodes.append(ctl_node^)
    nodes.append(stim_node^)

    var e1_dests = List[Int]()
    e1_dests.append(1)
    var e1 = Hyperedge(1, "NEURAL_RECORDING", 0, e1_dests, True)

    var e2_dests = List[Int]()
    e2_dests.append(2)
    var e2 = Hyperedge(2, "BIOMARKERS", 1, e2_dests, True)

    var e3_dests = List[Int]()
    e3_dests.append(3)
    var e3 = Hyperedge(3, "STIMULATION_COMMAND", 2, e3_dests, True)

    var e4_dests = List[Int]()
    e4_dests.append(0)
    var e4 = Hyperedge(4, "FEEDBACK_LOOP", 3, e4_dests, True)

    var edges = List[Hyperedge]()
    edges.append(e1^)
    edges.append(e2^)
    edges.append(e3^)
    edges.append(e4^)

    orchestrator.initialize_workflow(nodes^, edges^)
    _ = orchestrator.run_simulation(20)


def run_yaml_driven_sim() raises:
    """
    Loads a DHG from a YAML definition and orchestrates it via run_workflow.
    """
    print("\n[Simulator] Initializing YAML-driven Workflow...")
    _ = run_workflow("workflows/neuromodulation.yaml", 5)


def run_hot_swap_sim() raises:
    """
    Demonstrates mid-run topology hot-swapping via WorkflowParser and AraratOrchestrator.
    """
    print("\n" + "#" * 40)
    print(" [Simulator] STARTING DYNAMIC HOT-SWAP BENCHMARK")
    print("#" * 40)

    var parser = WorkflowParser()
    var orchestrator = AraratOrchestrator()

    var init_nodes = parser.load_nodes_from_yaml("workflows/neuromodulation.yaml")
    var init_edges = parser.load_edges_from_yaml("workflows/neuromodulation.yaml")
    orchestrator.initialize_workflow(init_nodes^, init_edges^)

    print("\n>> Phase 1: Standard Synchronous Control Flow")
    orchestrator.orchestrate_pass()

    var new_edges = parser.load_edges_from_yaml("workflows/dynamic_update.yaml")
    orchestrator.update_topology(new_edges^)

    print("\n>> Phase 2: Post-Update Control Flow (Asynchronous Signaling)")
    orchestrator.orchestrate_pass()


def run_neo4j_sim() raises:
    """
    Demonstrates the database-driven Neo4jOrchestrator against a live Neo4j instance:
    - Initializes a 4-node workflow (closed loop 0->1->2->0 plus downstream Logger 0->3)
    - Loads the 12-node, 18-span European Core physical network topology in Neo4j
    - Evaluates FineGrainedHeuristic vs CoarseGrainedHeuristic with resource reservation
    - Executes cycle detection, atomic task claims, live hot-swap, and downstream fault pruning.
    """
    print("\n=== Neo4j-Native Database-Driven Simulation ===")
    from src.controller.neo4j_orchestrator import Neo4jOrchestrator
    var os = Python.import_module("os")
    var uri = String(os.getenv("NEO4J_URI", "bolt://localhost:7687"))
    var user = String(os.getenv("NEO4J_USER", "neo4j"))
    var password = String(os.getenv("NEO4J_PASSWORD", ""))
    if password == "":
        print("   [Simulator] NOTICE: NEO4J_PASSWORD is not set; skipping live Neo4j demo.")
        print("   [Simulator] Start Neo4j via docker-compose and export NEO4J_PASSWORD to execute live database checks.")
        return

    try:
        var orchestrator = Neo4jOrchestrator(uri, user, password)

        # Build 4-node workflow: loop 0->1->2->0 plus non-cyclic downstream Logger node 3
        var wf_nodes = List[WorkflowNode]()
        wf_nodes.append(WorkflowNode(0, "Sensing Agent", "local", "scripts/feature_extractor.py"))
        wf_nodes.append(WorkflowNode(1, "Controller (CTL)", "local", "scripts/bayesian_optimizer.py"))
        wf_nodes.append(WorkflowNode(2, "Stimulator Agent", "local", "scripts/stimulator.py"))
        wf_nodes.append(WorkflowNode(3, "Telemetry Logger", "local", "scripts/feature_extractor.py"))

        var d0 = List[Int]()
        d0.append(1)
        d0.append(3)  # 1-to-many hyperedge: Sensing -> {Controller, Logger}
        var d1 = List[Int]()
        d1.append(2)
        var d2 = List[Int]()
        d2.append(0)

        var wf_edges = List[Hyperedge]()
        wf_edges.append(Hyperedge(10, "SENSING_FANOUT", 0, d0, True))
        wf_edges.append(Hyperedge(11, "CONTROL_SIGNAL", 1, d1, True))
        wf_edges.append(Hyperedge(12, "FEEDBACK_LOOP", 2, d2, True))

        orchestrator.initialize_workflow(wf_nodes, wf_edges)

        # Load European Core physical network topology in Neo4j
        var session = orchestrator.driver.session()
        session.run("MATCH (n:NetworkNode) DETACH DELETE n")
        var topo = EuropeanCoreTopology()
        var fg = FineGrainedHeuristic()
        var cg = CoarseGrainedHeuristic()
        var bw_alloc = BandwidthAllocator()

        var node_query = (
            "CREATE (n:NetworkNode {id: $id, name: $name, cpu_capacity: $cpu_cap, "
            "memory_capacity: $mem_cap, available_cpu: $cpu_avail, available_memory: $mem_avail, "
            "node_type: $type})"
        )
        for i in range(len(topo.nodes)):
            var node = topo.nodes[i].copy()
            var parameters = Python.dict()
            parameters["id"] = node.id
            parameters["name"] = node.node_type
            parameters["cpu_cap"] = node.cpu_capacity
            parameters["mem_cap"] = node.memory_capacity
            parameters["cpu_avail"] = node.available_cpu
            parameters["mem_avail"] = node.available_memory
            parameters["type"] = "EDGE"
            session.run(node_query, parameters)

        var link_query = (
            "MATCH (src:NetworkNode {id: $src}), (dst:NetworkNode {id: $dst}) "
            "CREATE (src)-[:LINK {bandwidth: $bw, latency: $lat}]->(dst)"
        )
        for i in range(len(topo.links)):
            var link = topo.links[i].copy()
            var parameters = Python.dict()
            parameters["src"] = link.source_id
            parameters["dst"] = link.dest_id
            parameters["bw"] = link.bandwidth
            parameters["lat"] = link.latency
            session.run(link_query, parameters)

        print("   [Network Topology] Loaded European Core physical network topology in Neo4j (12 cities, 18 spans).")

        var sensing_service = Service(0, "SENSING", 15.0, 128.0, 100.0)
        var controller_service = Service(1, "CONTROL", 30.0, 256.0, 200.0)

        var py_time = Python.import_module("time")
        var t_start = py_time.perf_counter()
        var s_placed_id = fg.allocate_service(topo.nodes, topo.links, sensing_service)
        _ = reserve_resources(topo.nodes, s_placed_id, sensing_service)
        var req_bw_a = bw_alloc.calculate_required_bandwidth(sensing_service.bandwidth_required, 1.1)
        var bw_ok_a = False
        for li in range(len(topo.links)):
            if topo.links[li].source_id == s_placed_id:
                bw_ok_a = bw_alloc.allocate_bandwidth(topo.links, s_placed_id, topo.links[li].dest_id, req_bw_a)
                if bw_ok_a:
                    break
        var c_placed_id = fg.allocate_service(topo.nodes, topo.links, controller_service)
        _ = reserve_resources(topo.nodes, c_placed_id, controller_service)
        var t_end = py_time.perf_counter()
        var alloc_latency_ms = atof(String((t_end - t_start) * 1000.0))

        var cg_id = cg.allocate_service(topo.nodes, sensing_service)

        var s_city = topo.nodes[s_placed_id].node_type if s_placed_id != -1 else String("Unknown")
        var c_city = topo.nodes[c_placed_id].node_type if c_placed_id != -1 else String("Unknown")
        var s_score = fg.score_node(EuropeanCoreTopology().nodes[s_placed_id], topo.links) if s_placed_id != -1 else 0.0
        var london_score = fg.score_node(EuropeanCoreTopology().nodes[0], topo.links)

        print("   [Network-Aware Placement] FineGrainedHeuristic resolved optimal edge nodes in " + String(alloc_latency_ms) + " ms:")
        print("      -> Service Node A (ID: 0) mapped to NetworkNode " + String(s_placed_id) + " (" + s_city + ", S=" + String(s_score) + " vs London S=" + String(london_score) + ", bw_reserved=" + String(bw_ok_a) + ")")
        print("      -> Service Node B (ID: 1) mapped to NetworkNode " + String(c_placed_id) + " (" + c_city + ") after resource deduction")
        print("      -> CoarseGrainedHeuristic baseline selected Node " + String(cg_id) + " (latency/bandwidth agnostic)")

        if s_placed_id != -1:
            var map_params = Python.dict()
            map_params["sid"] = 0
            map_params["nid"] = s_placed_id
            session.run("MATCH (s:ServiceNode {id: $sid}), (n:NetworkNode {id: $nid}) CREATE (s)-[:MAPPED_TO]->(n)", map_params)
        if c_placed_id != -1:
            var map_params = Python.dict()
            map_params["sid"] = 1
            map_params["nid"] = c_placed_id
            session.run("MATCH (s:ServiceNode {id: $sid}), (n:NetworkNode {id: $nid}) CREATE (s)-[:MAPPED_TO]->(n)", map_params)
        session.close()

        print("   [Simulator] Running cycle detection algorithm...")
        _ = orchestrator.check_cycles()

        # Execute live atomic claim + execution
        _ = orchestrator.run_orchestration_loop("sim-daemon-0")

        # Live ACID hot-swap in Neo4j (convert fanout edge to asynchronous thin edge)
        var swapped_edges = List[Hyperedge]()
        swapped_edges.append(Hyperedge(10, "THIN_EDGE_FANOUT", 0, d0, False))
        swapped_edges.append(Hyperedge(11, "CONTROL_SIGNAL", 1, d1, True))
        swapped_edges.append(Hyperedge(12, "FEEDBACK_LOOP", 2, d2, True))
        orchestrator.hot_swap_topology(swapped_edges)

        # Trigger downstream fault pruning on Node 0 -> blocks non-cyclic Logger Node 3
        print("\n   [Simulator] Triggering fault isolation from Node 0 -> pruning non-cyclic downstream nodes...")
        var prune_session = orchestrator.driver.session()
        orchestrator.prune_downstream(prune_session, 0)
        prune_session.close()

        orchestrator.close()
    except err:
        print("   [Simulator] ERROR during Neo4j execution: " + String(err))
        print("   [Simulator] Ensure Neo4j is running at " + uri + " (see docker-compose.yml).")


def run_evaluation_sim() raises:
    """
    Executes telemetry filtration measurement, QoE stochastic evaluation,
    and corrected w_b / w_c cost sensitivity sweep. If live benchmark results exist in
    scripts/benchmark_results.json, reports those empirical measurements; otherwise instructs
    running scripts/run_benchmarks.py without generating fabricated concurrency data.
    """
    print("\n=== 5. Performance and QoE Evaluation ===")
    from src.sim.evaluation import EvaluationEngine

    var engine = EvaluationEngine()
    var json = Python.import_module("json")
    var os = Python.import_module("os")

    var ararat_stall_s = 0.002
    var centralized_stall_s = 0.650
    var has_live_bench = False
    var bench_data = Python.none()

    if os.path.exists("scripts/benchmark_results.json"):
        var bf = open("scripts/benchmark_results.json", "r")
        bench_data = json.loads(bf.read())
        bf.close()
        has_live_bench = True
        if "qoe_stalls" in bench_data:
            ararat_stall_s = atof(String(bench_data["qoe_stalls"]["ararat_swap_stall_mean_s"]))
            centralized_stall_s = atof(String(bench_data["qoe_stalls"]["centralized_restart_stall_mean_s"]))

    # 1. QoE Stability (50 Independent Trials with 95% CI of the mean)
    print("\n   [Evaluation] 1. Quality of Experience (QoE) Stability (50 Independent Trials, 95% CI):")
    var qoe_results = engine.run_multi_trial_qoe(50, ararat_stall_s, centralized_stall_s, 42)
    var a_means = qoe_results["ararat_means"]
    var a_ci = qoe_results["ararat_ci"]
    var c_means = qoe_results["centralized_means"]
    var c_ci = qoe_results["centralized_ci"]

    for i in range(5):
        print(
            "      Segment " + String(i + 1) + " | Ararat QoE: " + String(a_means[i]) + " +/- " + String(a_ci[i])
            + " | Centralized QoE: " + String(c_means[i]) + " +/- " + String(c_ci[i])
        )

    print("      -> Aggregate 50-Trial Ararat QoE:      " + String(qoe_results["overall_ararat_mean"]) + " +/- " + String(qoe_results["overall_ararat_ci"]) + " (95% CI)")
    print("      -> Aggregate 50-Trial Centralized QoE: " + String(qoe_results["overall_centralized_mean"]) + " +/- " + String(qoe_results["overall_centralized_ci"]) + " (95% CI)")
    print("      -> QoE Stability Gain:                 " + String(qoe_results["qoe_gain_pct"]) + "%")

    # 2. Data Plane Telemetry Payload Filtration Measurement
    print("\n   [Evaluation] 2. Core Network Cost Comparison & Measured Telemetry Filtration:")
    var telem = engine.measure_data_plane_telemetry_reduction()
    print("      Raw LFP Stream (30 kHz, 4 ch, 16-bit): " + String(telem["raw_stream_kb_s"]) + " KB/s (" + String(telem["raw_stream_bytes"]) + " B)")
    print("      Edge-Filtered Biomarker Payload:       " + String(telem["biomarker_stream_kb_s"]) + " KB/s (" + String(telem["biomarker_bytes"]) + " B)")
    print("      Measured Payload Filtration:           " + String(telem["payload_filtration_pct"]) + "%")

    var core_bandwidth: Float64 = atof(String(telem["core_bandwidth_units"]))
    var core_cpu: Float64 = 10.0
    var core_cost = engine.calculate_network_cost(core_bandwidth, core_cpu, False)

    var edge_bandwidth: Float64 = atof(String(telem["edge_bandwidth_units"]))
    var edge_cpu: Float64 = 10.0
    var edge_cost = engine.calculate_network_cost(edge_bandwidth, edge_cpu, True)

    var saving = ((core_cost - edge_cost) / core_cost) * 100.0
    print("      Centralized Core-Served Cost: " + String(core_cost))
    print("      Ararat Edge-Served Cost:      " + String(edge_cost))
    print("      Core Network Cost Reduction:  " + String(saving) + "%")

    # 3. Corrected Parameter Sensitivity Analysis (bw_p / cpu_p == r)
    print("\n   [Evaluation] 3. Parameter Sensitivity Analysis (Exact Price Ratio wb/wc):")
    var price_ratios = List[Float64]()
    price_ratios.append(0.1)
    price_ratios.append(0.2)
    price_ratios.append(0.5)
    price_ratios.append(1.0)
    price_ratios.append(2.0)

    var sensitivity_savings = List[Float64]()
    for i in range(len(price_ratios)):
        var r = price_ratios[i]
        var cpu_p = 0.5
        var bw_p = r * cpu_p
        var c_core = engine.calculate_network_cost_custom(100.0, 10.0, bw_p, cpu_p, 1.0)
        var c_edge = engine.calculate_network_cost_custom(50.0, 10.0, bw_p, cpu_p, 0.8)
        var pct_saving = ((c_core - c_edge) / c_core) * 100.0
        sensitivity_savings.append(pct_saving)
        print("      Price Ratio (wb/wc): " + String(r) + " -> Core Cost: " + String(c_core) + " | Edge Cost: " + String(c_edge) + " | Saving: " + String(pct_saving) + "%")

    # 4. Live Concurrency Benchmarks (loaded from scripts/benchmark_results.json if present)
    print("\n   [Evaluation] 4. Live Multi-Daemon Concurrency Scaling:")
    if has_live_bench and "concurrency_scaling" in bench_data:
        var scaling = bench_data["concurrency_scaling"]
        for i in range(len(scaling)):
            var row = scaling[i]
            print(
                "      Daemons: " + String(row["daemons"])
                + " | Ararat Neo4j: " + String(row["ararat_mean_ms"]) + "ms"
                + " | PG Event Replay: " + String(row["pg_replay_mean_ms"]) + "ms"
                + " | PG Lock Poll: " + String(row["pg_poll_mean_ms"]) + "ms"
            )
    else:
        print("      [Notice] scripts/benchmark_results.json not found.")
        print("      [Notice] Run `python3 scripts/run_benchmarks.py` with live Neo4j & PostgreSQL containers to measure concurrency scaling.")


def run_carbon_eo_use_case() raises:
    """
    Demonstrates Use Case 3 (Carbon-Aware & FAIR Federated Earth-Observation Analytics):
    loads workflows/carbon_aware_eo.yaml via WorkflowParser, compares LATENCY_FIRST vs
    CARBON_AWARE placement across EuropeanCoreTopology, and reserves resources/bandwidth.
    """
    print("\n=== Carbon-Aware Federated Earth-Observation Use Case ===")
    var parser = WorkflowParser()
    var yaml_path = String("workflows/carbon_aware_eo.yaml")
    var nodes = parser.load_nodes_from_yaml(yaml_path)
    var edges = parser.load_edges_from_yaml(yaml_path)
    var policy = parser.load_policy_from_yaml(yaml_path)
    print("   [EO Workflow] Loaded " + String(len(nodes)) + " services, " + String(len(edges)) + " hyperedges, policy=" + policy)

    var fg = FineGrainedHeuristic()
    var bw_alloc = BandwidthAllocator()
    var topo = EuropeanCoreTopology()
    var net_nodes = topo.nodes.copy()
    var net_links = topo.links.copy()

    var total_carbon: Float64 = 0.0
    for i in range(len(nodes)):
        var svc = Service(nodes[i].id, nodes[i].name, 25.0, 256.0, 150.0)
        var hid = fg.allocate_service_by_policy(net_nodes, net_links, svc, policy)
        _ = reserve_resources(net_nodes, hid, svc)
        for li in range(len(net_links)):
            if net_links[li].source_id == hid and net_links[li].available_bandwidth >= svc.bandwidth_required:
                _ = bw_alloc.allocate_bandwidth(net_links, hid, net_links[li].dest_id, svc.bandwidth_required)
                break
        if hid >= 0:
            print("      -> EO Node " + String(nodes[i].id) + " (" + nodes[i].name + ") -> " + net_nodes[hid].node_type + " (" + String(net_nodes[hid].carbon_intensity) + " gCO2e/kWh)")

    for ni in range(len(net_nodes)):
        if net_nodes[ni].is_active():
            total_carbon += net_nodes[ni].carbon_rate_g_per_hr()
    print("   [EO Workflow] Compute carbon emission rate under " + policy + ": " + String(total_carbon) + " gCO2e/h")


def run_multisource_use_case() raises:
    """
    Demonstrates Use Case 4 (General Many-to-Many Multi-Source Directed Hypergraphs
    and Disjunctive Cohort Failover): loads workflows/multisource_fusion.yaml via
    WorkflowParser, verifies multi-source tail lists (|T|=2, |D|=2) and join_mode=ANY,
    and runs an in-memory multi-cohort signal propagation pass.
    """
    print("\n=== Multi-Source Directed Hypergraph Use Case (H = (T, D)) ===")
    var parser = WorkflowParser()
    var yaml_path = String("workflows/multisource_fusion.yaml")
    var nodes = parser.load_nodes_from_yaml(yaml_path)
    var edges = parser.load_edges_from_yaml(yaml_path)
    print("   [Multi-Source DHG] Loaded " + String(len(nodes)) + " nodes, " + String(len(edges)) + " many-to-many hyperedges")
    for ei in range(len(edges)):
        var ed = edges[ei].copy()
        ed.display()
    var orchestrator = AraratOrchestrator()
    orchestrator.initialize_workflow(nodes, edges)
    orchestrator.orchestrate_pass()


def main() raises:
    print("\n=== 1. Programmatic Simulation (API) ===")
    run_neuromodulation_sim()
    print("\n=== 2. YAML-Driven Simulation (neuromodulation.yaml) ===")
    run_yaml_driven_sim()
    print("\n=== 3. Hot-Swap Simulation (dynamic_update.yaml) ===")
    run_hot_swap_sim()
    print("\n=== 4. Neo4j-Native Simulation ===")
    run_neo4j_sim()
    run_carbon_eo_use_case()
    run_multisource_use_case()
    run_evaluation_sim()
