from std.collections import Dict, List
from std.math import log
from std.testing import (
    TestSuite,
    assert_almost_equal,
    assert_equal,
    assert_false,
    assert_raises,
    assert_true,
)

from src.core.feedback import detect_feedback_edges
from src.controller.run_summary import NodeState, describe_unfinished, find_blockers
from src.controller.sdn import AraratOrchestrator
from src.core.hyperedge import Hyperedge
from src.core.link import Link
from src.core.loops import find_loops
from src.core.node import Node
from src.core.run_policy import RunPolicy, format_ms
from src.core.service import Service
from src.core.workflow_node import WorkflowNode
from src.infra.json_exchange import JsonProducer, add_producer, combine_inputs
from src.infra.parser import WorkflowParser
from src.optimization.bandwidth_allocation import BandwidthAllocator
from src.optimization.heuristics import (
    CoarseGrainedHeuristic,
    FineGrainedHeuristic,
    reserve_resources,
)
from src.optimization.placement import Placement, place_services
from src.optimization.policy_weights import PolicyWeights
from src.sim.evaluation import EvaluationEngine
from src.sim.topology import EuropeanCoreTopology


def _ids1(a: Int) -> List[Int]:
    var out = List[Int]()
    out.append(a)
    return out^


def _ids2(a: Int, b: Int) -> List[Int]:
    var out = List[Int]()
    out.append(a)
    out.append(b)
    return out^


def _ids3(a: Int, b: Int, c: Int) -> List[Int]:
    var out = List[Int]()
    out.append(a)
    out.append(b)
    out.append(c)
    return out^


def _assert_int_list_equal(actual: List[Int], expected: List[Int]) raises:
    assert_equal(len(actual), len(expected))
    for i in range(len(actual)):
        assert_equal(actual[i], expected[i])


def test_hyperedge_single_and_multi_source() raises:
    var e1 = Hyperedge(1, "SYNC_FANOUT", 0, _ids2(1, 2), True, None)
    assert_equal(e1.id, 1)
    assert_equal(e1.label, "SYNC_FANOUT")
    assert_equal(e1.source_id, 0)
    _assert_int_list_equal(e1.source_ids, _ids1(0))
    _assert_int_list_equal(e1.destination_ids, _ids2(1, 2))
    assert_true(e1.has_source(0))
    assert_false(e1.has_source(99))
    assert_true(e1.is_blocking)
    assert_true(e1.is_feedback is None)

    var e2 = Hyperedge(2, "COHORT_FUSION", _ids2(0, 1), _ids2(4, 5), False, True)
    assert_equal(e2.source_id, 0)
    _assert_int_list_equal(e2.source_ids, _ids2(0, 1))
    _assert_int_list_equal(e2.destination_ids, _ids2(4, 5))
    assert_true(e2.has_source(0))
    assert_true(e2.has_source(1))
    assert_false(e2.has_source(2))
    assert_false(e2.is_blocking)
    assert_true(e2.is_feedback is not None)
    assert_true(e2.is_feedback.value())

    var e2_copy = e2.copy()
    e2.destination_ids.append(6)
    e2.is_feedback = Optional[Bool](False)
    _assert_int_list_equal(e2_copy.destination_ids, _ids2(4, 5))
    assert_true(e2_copy.is_feedback.value())


def test_workflow_node_context_and_copy() raises:
    var n = WorkflowNode(10, "Sensor", "local", "scripts/sensor.py")
    assert_equal(n.id, 10)
    assert_equal(n.name, "Sensor")
    assert_equal(n.platform, "local")
    assert_equal(n.image, "scripts/sensor.py")
    assert_equal(n.join_mode, "ALL")

    assert_almost_equal(n.get_context("missing"), 0.0, atol=1e-9)
    n.update_context("gamma_power", 42.5)
    assert_almost_equal(n.get_context("gamma_power"), 42.5, atol=1e-9)

    var empty_inputs = Dict[String, Float64]()
    var out = n.process(empty_inputs)
    assert_almost_equal(out["gamma_power"], 42.5, atol=1e-9)
    assert_almost_equal(out["processed_timestamp"], 1.0, atol=1e-9)

    var n_copy = n.copy()
    n.update_context("gamma_power", 99.0)
    assert_almost_equal(n_copy.get_context("gamma_power"), 42.5, atol=1e-9)


def test_json_input_shape_depends_on_the_producers_only() raises:
    var producers = List[JsonProducer]()
    assert_false(combine_inputs(producers))
    assert_equal(combine_inputs(producers, '{"start": 1}').value(), '{"start": 1}')

    # A single producer is passed on as it is, but only once it has delivered.
    add_producer(producers, JsonProducer(10))
    assert_false(combine_inputs(producers))
    assert_equal(combine_inputs(producers, '{"start": 1}').value(), '{"start": 1}')
    add_producer(producers, JsonProducer(10, String("[10]")))
    assert_equal(len(producers), 1)
    assert_equal(combine_inputs(producers).value(), "[10]")

    # With several, each keeps its ID, in ID order, and one that has not delivered is left out.
    add_producer(producers, JsonProducer(2, String("[2]")))
    add_producer(producers, JsonProducer(7))
    add_producer(producers, JsonProducer(10))
    assert_equal(combine_inputs(producers).value(), '{"2": [2], "10": [10]}')


def test_node_power_and_carbon_model() raises:
    var node = Node(0, "EDGE", 100.0, 1024.0, 100.0, 300.0, 1.25, 200.0, 0.05)
    assert_false(node.is_active())
    assert_almost_equal(node.current_power_w(), 0.0, atol=1e-9)
    assert_almost_equal(node.carbon_rate_g_per_hr(), 0.0, atol=1e-9)

    # Activate at 50% CPU utilization: P = 1.25 * (100 + (300 - 100) * 0.5) = 250.0 W
    node.available_cpu = 50.0
    assert_true(node.is_active())
    assert_almost_equal(node.current_power_w(), 250.0, atol=1e-6)
    # Carbon rate: (250.0 / 1000.0) * 200.0 = 50.0 gCO2e/h
    assert_almost_equal(node.carbon_rate_g_per_hr(), 50.0, atol=1e-6)

    var zero_cap = Node(1, "EDGE", 0.0, 512.0, 50.0, 100.0, 1.2, 100.0, 0.01)
    assert_false(zero_cap.is_active())
    assert_almost_equal(zero_cap.current_power_w(), 0.0, atol=1e-9)


def test_link_and_service_copy() raises:
    var link = Link(0, 1, 10000.0, 10.0, 0.002, 0.005)
    assert_almost_equal(link.available_bandwidth, 10000.0, atol=1e-9)
    var link_copy = link.copy()
    link.available_bandwidth = 2500.0
    assert_almost_equal(link_copy.available_bandwidth, 10000.0, atol=1e-9)
    assert_almost_equal(link_copy.energy_per_mbps_w, 0.002, atol=1e-9)
    assert_almost_equal(link_copy.unit_bw_cost, 0.005, atol=1e-9)

    var svc = Service(3, "TRANSCODING", 12.0, 256.0, 500.0)
    var svc_copy = svc.copy()
    svc.cpu_required = 99.0
    assert_equal(svc_copy.id, 3)
    assert_equal(svc_copy.service_type, "TRANSCODING")
    assert_almost_equal(svc_copy.cpu_required, 12.0, atol=1e-9)
    assert_almost_equal(svc_copy.memory_required, 256.0, atol=1e-9)
    assert_almost_equal(svc_copy.bandwidth_required, 500.0, atol=1e-9)


def test_european_core_topology_structure() raises:
    var topo = EuropeanCoreTopology()
    assert_equal(len(topo.nodes), 12)
    assert_equal(len(topo.links), 36)

    assert_equal(topo.nodes[1].node_type, "Paris")
    assert_almost_equal(topo.nodes[1].carbon_intensity, 50.0, atol=1e-6)
    assert_equal(topo.nodes[7].node_type, "Zurich")
    assert_almost_equal(topo.nodes[7].carbon_intensity, 30.0, atol=1e-6)
    assert_equal(topo.nodes[5].node_type, "Warsaw")
    assert_almost_equal(topo.nodes[5].carbon_intensity, 614.0, atol=1e-6)

    for i in range(len(topo.links)):
        assert_almost_equal(topo.links[i].bandwidth, 10000.0, atol=1e-6)
        assert_almost_equal(topo.links[i].latency, 10.0, atol=1e-6)


def test_evaluation_engine_segment_qoe() raises:
    var eng = EvaluationEngine()
    var q0 = eng.calculate_segment_qoe(1000.0, 0.0, 0.0)
    assert_almost_equal(q0, log(Float64(1000.0)), atol=1e-6)

    var q1 = eng.calculate_segment_qoe(1500.0, 1000.0, 0.2)
    var expected_q1 = (
        log(Float64(1500.0))
        - abs(log(Float64(1500.0)) - log(Float64(1000.0)))
        - 4.3 * 0.2
    )
    assert_almost_equal(q1, expected_q1, atol=1e-6)

    assert_almost_equal(eng.calculate_segment_qoe(0.0, 0.0, 0.0), 0.0, atol=1e-9)
    assert_almost_equal(eng.calculate_segment_qoe(-10.0, 0.0, 0.0), 0.0, atol=1e-9)


def test_fine_grained_heuristic_paris_vs_london() raises:
    var topo = EuropeanCoreTopology()
    var heuristic = FineGrainedHeuristic()
    # Paris (id 1) has 4 outgoing spans (40,000 Mbps) -> 597.4
    var paris_score = heuristic.score_node(topo.nodes[1], topo.links)
    # London (id 0) has 2 outgoing spans (20,000 Mbps) -> 397.4
    var london_score = heuristic.score_node(topo.nodes[0], topo.links)

    assert_almost_equal(paris_score, 597.4, atol=1e-4)
    assert_almost_equal(london_score, 397.4, atol=1e-4)


def test_marginal_power_carbon_and_cost() raises:
    var heuristic = FineGrainedHeuristic()
    var node = Node(1, "EDGE", 100.0, 1024.0, 100.0, 300.0, 1.25, 200.0, 0.05)
    var links = List[Link]()
    links.append(Link(1, 0, 1000.0, 5.0, 0.002, 0.01))
    var svc = Service(0, "ANALYTICS", 10.0, 100.0, 50.0)

    # Idle host: compute = 1.25 * 200 * 0.1 + 1.25 * 100 = 150.0 W, net = 50 * 0.002 = 0.1 W
    var idle_power = heuristic.marginal_power_w(node, links, svc)
    assert_almost_equal(idle_power, 150.1, atol=1e-6)
    assert_almost_equal(
        heuristic.marginal_carbon_g_hr(node, links, svc),
        (150.1 / 1000.0) * 200.0,
        atol=1e-6,
    )
    assert_almost_equal(
        heuristic.marginal_cost_hr(node, links, svc),
        (10.0 * 0.05) + (50.0 * 0.01),
        atol=1e-6,
    )

    # Active host omits idle wake penalty: 25.0 + 0.1 = 25.1 W
    node.available_cpu = 90.0
    var active_power = heuristic.marginal_power_w(node, links, svc)
    assert_almost_equal(active_power, 25.1, atol=1e-6)


def test_fine_grained_heuristic_named_policies_and_filters() raises:
    var heuristic = FineGrainedHeuristic()
    var nodes = List[Node]()
    # Node 0: SDN control node with huge CPU (must always be excluded)
    nodes.append(Node(0, "SDN", 9999.0, 99999.0, 0.0, 0.0, 1.0, 0.0, 0.0))
    # Node 1: Active EDGE host (avoids idle wake penalty under ENERGY_AWARE)
    var n1 = Node(1, "EDGE", 100.0, 1024.0, 200.0, 300.0, 1.25, 500.0, 0.10)
    n1.available_cpu = 80.0
    nodes.append(n1^)
    # Node 2: Idle FOG host with ultra-low carbon intensity
    nodes.append(Node(2, "FOG", 100.0, 1024.0, 200.0, 300.0, 1.25, 5.0, 0.10))
    # Node 3: Idle CLOUD host with highest bandwidth and lowest unit cost
    nodes.append(Node(3, "CLOUD", 100.0, 1024.0, 200.0, 300.0, 1.25, 500.0, 0.001))

    var links = List[Link]()
    links.append(Link(1, 0, 5000.0, 10.0, 0.002, 0.01))
    links.append(Link(2, 0, 5000.0, 10.0, 0.002, 0.01))
    links.append(Link(3, 0, 15000.0, 10.0, 0.002, 0.0001))

    var svc = Service(1, "ANALYTICS", 10.0, 100.0, 10.0)
    assert_equal(heuristic.allocate_service_by_policy(nodes, links, svc, "LATENCY_FIRST"), 3)
    assert_equal(heuristic.allocate_service_by_policy(nodes, links, svc, "ENERGY_AWARE"), 1)
    assert_equal(heuristic.allocate_service_by_policy(nodes, links, svc, "CARBON_AWARE"), 2)
    assert_equal(heuristic.allocate_service_by_policy(nodes, links, svc, "COST_AWARE"), 3)

    var bal = heuristic.allocate_service_by_policy(nodes, links, svc, "BALANCED_GREEN")
    assert_true(bal == 1 or bal == 2 or bal == 3)

    var oversized = Service(2, "HUGE", 500.0, 100.0, 10.0)
    assert_equal(heuristic.allocate_service_by_policy(nodes, links, oversized, "LATENCY_FIRST"), -1)


def test_reserve_resources_and_coarse_heuristic() raises:
    var nodes = List[Node]()
    nodes.append(Node(0, "SDN", 500.0, 4096.0))
    nodes.append(Node(1, "CLIENT", 400.0, 4096.0))
    nodes.append(Node(2, "EDGE", 40.0, 512.0))
    nodes.append(Node(3, "CLOUD", 100.0, 1024.0))

    var svc = Service(0, "STREAMING", 25.0, 256.0, 100.0)
    var coarse = CoarseGrainedHeuristic()
    assert_equal(coarse.allocate_service(nodes, svc), 3)

    assert_true(reserve_resources(nodes, 3, svc))
    assert_almost_equal(nodes[3].available_cpu, 75.0, atol=1e-6)
    assert_almost_equal(nodes[3].available_memory, 768.0, atol=1e-6)

    var too_large = Service(1, "BIG", 90.0, 100.0, 10.0)
    assert_false(reserve_resources(nodes, 3, too_large))
    assert_almost_equal(nodes[3].available_cpu, 75.0, atol=1e-6)
    assert_false(reserve_resources(nodes, 999, svc))
    assert_equal(coarse.allocate_service(nodes, too_large), -1)


def _host_ids(placements: List[Placement]) -> List[Int]:
    var ids = List[Int]()
    for i in range(len(placements)):
        ids.append(placements[i].host_id)
    return ids^


def test_placement_uses_what_each_service_needs() raises:
    var nodes = List[Node]()
    nodes.append(Node(0, "EDGE", 100.0, 1024.0))
    nodes.append(Node(1, "EDGE", 50.0, 512.0))
    var links = List[Link]()
    links.append(Link(0, 1, 1000.0, 10.0))
    links.append(Link(0, 1, 1000.0, 10.0))
    links.append(Link(1, 0, 100.0, 10.0))

    var services = List[Service]()
    services.append(Service(0, "LARGE", 90.0, 900.0, 800.0))  # Only host 0 is large enough.
    services.append(Service(1, "SMALL", 20.0, 100.0, 50.0))  # Host 0 has too little CPU left.
    services.append(Service(2, "STREAM", 1.0, 1.0, 500.0))  # Fits on the other link of host 0.
    services.append(Service(3, "UPLINK", 1.0, 1.0, 2000.0))  # CPU and memory fit, bandwidth never does.
    services.append(Service(4, "HUGE", 500.0, 1.0, 0.0))
    _assert_int_list_equal(_host_ids(place_services(nodes, links, services, PolicyWeights())), [0, 1, 0, -1, -1])

    assert_almost_equal(nodes[0].available_cpu, 9.0, atol=1e-6)
    assert_almost_equal(nodes[0].available_memory, 123.0, atol=1e-6)
    assert_almost_equal(nodes[1].available_cpu, 30.0, atol=1e-6)
    # 10% is reserved on top of what a service asks for.
    assert_almost_equal(links[0].available_bandwidth, 120.0, atol=1e-6)
    assert_almost_equal(links[1].available_bandwidth, 450.0, atol=1e-6)
    assert_almost_equal(links[2].available_bandwidth, 45.0, atol=1e-6)


def test_service_without_bandwidth_needs_no_link() raises:
    var nodes = List[Node]()
    nodes.append(Node(0, "EDGE", 100.0, 1024.0))
    var links = List[Link]()
    var services = List[Service]()
    services.append(Service(0, "OFFLINE", 1.0, 1.0, 0.0))
    services.append(Service(1, "ONLINE", 1.0, 1.0, 1.0))
    _assert_int_list_equal(_host_ids(place_services(nodes, links, services, PolicyWeights())), [0, -1])


def test_bandwidth_allocator() raises:
    var alloc = BandwidthAllocator()
    assert_almost_equal(alloc.calculate_required_bandwidth(1000.0, 1.25), 1250.0, atol=1e-6)

    var links = List[Link]()
    links.append(Link(0, 1, 1000.0, 5.0))
    links.append(Link(1, 0, 1000.0, 5.0))

    assert_true(alloc.allocate_bandwidth(links, 0, 1, 400.0))
    assert_almost_equal(links[0].available_bandwidth, 600.0, atol=1e-6)
    assert_almost_equal(links[1].available_bandwidth, 1000.0, atol=1e-6)

    assert_false(alloc.allocate_bandwidth(links, 0, 1, 700.0))
    assert_almost_equal(links[0].available_bandwidth, 600.0, atol=1e-6)
    assert_false(alloc.allocate_bandwidth(links, 0, 2, 100.0))


def test_detect_feedback_edges_acyclic_and_cycles() raises:
    # Reversed node IDs without cycle -> []
    var rev = List[Hyperedge]()
    rev.append(Hyperedge(1, "E1", _ids1(1), _ids1(0), True, None))
    _assert_int_list_equal(detect_feedback_edges(rev), List[Int]())

    # Reversed multi-source chain -> []
    var multi_rev = List[Hyperedge]()
    multi_rev.append(Hyperedge(1, "E1", _ids2(4, 5), _ids2(2, 3), True, None))
    multi_rev.append(Hyperedge(2, "E2", _ids2(2, 3), _ids1(0), True, None))
    _assert_int_list_equal(detect_feedback_edges(multi_rev), List[Int]())

    # Diamond DAG -> []
    var diamond = List[Hyperedge]()
    diamond.append(Hyperedge(1, "E1", _ids1(3), _ids2(1, 2), True, None))
    diamond.append(Hyperedge(2, "E2", _ids1(1), _ids1(0), True, None))
    diamond.append(Hyperedge(3, "E3", _ids1(2), _ids1(0), True, None))
    _assert_int_list_equal(detect_feedback_edges(diamond), List[Int]())

    # Ordered 2-cycle -> [2]
    var loop2 = List[Hyperedge]()
    loop2.append(Hyperedge(1, "E1", _ids1(0), _ids1(1), True, None))
    loop2.append(Hyperedge(2, "E2", _ids1(1), _ids1(0), True, None))
    _assert_int_list_equal(detect_feedback_edges(loop2), _ids1(2))

    # Non-monotonic 3-cycle -> [3]
    var loop3 = List[Hyperedge]()
    loop3.append(Hyperedge(1, "E1", _ids1(0), _ids1(2), True, None))
    loop3.append(Hyperedge(2, "E2", _ids1(2), _ids1(1), True, None))
    loop3.append(Hyperedge(3, "E3", _ids1(1), _ids1(0), True, None))
    _assert_int_list_equal(detect_feedback_edges(loop3), _ids1(3))

    # Cycle after entry node: 5 -> 3 <-> 1 -> [3]
    var after_entry = List[Hyperedge]()
    after_entry.append(Hyperedge(1, "E1", _ids1(5), _ids1(3), True, None))
    after_entry.append(Hyperedge(2, "E2", _ids1(3), _ids1(1), True, None))
    after_entry.append(Hyperedge(3, "E3", _ids1(1), _ids1(3), True, None))
    _assert_int_list_equal(detect_feedback_edges(after_entry), _ids1(3))

    # Self-loop -> [1]
    var self_loop = List[Hyperedge]()
    self_loop.append(Hyperedge(1, "E1", _ids1(0), _ids1(0), True, None))
    _assert_int_list_equal(detect_feedback_edges(self_loop), _ids1(1))

    # Explicit is_feedback=True wins; explicit is_feedback=False shifts selection to other edge
    var explicit_true = List[Hyperedge]()
    explicit_true.append(Hyperedge(1, "E1", _ids1(1), _ids1(0), True, None))
    explicit_true.append(Hyperedge(2, "E2", _ids1(0), _ids1(1), True, True))
    _assert_int_list_equal(detect_feedback_edges(explicit_true), _ids1(2))

    var explicit_false = List[Hyperedge]()
    explicit_false.append(Hyperedge(1, "E1", _ids1(0), _ids1(1), True, None))
    explicit_false.append(Hyperedge(2, "E2", _ids1(1), _ids1(0), True, False))
    _assert_int_list_equal(detect_feedback_edges(explicit_false), _ids1(1))


def _edge(id: Int, sources: List[Int], destinations: List[Int]) -> Hyperedge:
    return Hyperedge(id, "E" + String(id), sources, destinations, True, None)


def _describe_loops(edges: List[Hyperedge]) raises -> String:
    """Each loop as its node IDs and, after a colon, the hyperedges inside it."""
    var loops = find_loops(edges)
    var text = String("")
    for g in range(len(loops.groups)):
        text += "[ "
        for k in range(len(loops.groups[g])):
            assert_equal(loops.group_of[loops.groups[g][k]], g)
            text += String(loops.groups[g][k]) + " "
        text += ": "
        for i in range(len(edges)):
            if loops.closed_by(edges[i]) == g:
                text += String(edges[i].id) + " "
        text += "]"
    return text


def test_find_loops() raises:
    assert_equal(_describe_loops(List[Hyperedge]()), "")
    # Two ways to the same node are not a loop, and neither is a path to lower IDs.
    assert_equal(_describe_loops([_edge(1, [3], [1, 2]), _edge(2, [1], [0]), _edge(3, [2], [0])]), "")
    assert_equal(_describe_loops([_edge(1, [7], [7]), _edge(2, [7], [8])]), "[ 7 : 1 ]")

    # What leads into a loop or out of it is not part of it. A connection between two loops does not join them.
    var separate = [
        _edge(1, [9], [5]), _edge(2, [5], [6]), _edge(3, [6], [5]), _edge(4, [6], [2]), _edge(5, [2], [1]),
        _edge(6, [1], [2]), _edge(7, [1], [0]),
    ]
    assert_equal(_describe_loops(separate), "[ 1 2 : 5 6 ][ 5 6 : 2 3 ]")

    # A loop inside a loop, and two loops that share node 2.
    var nested = [_edge(1, [0], [1]), _edge(2, [1], [2]), _edge(3, [2], [1]), _edge(4, [2], [3]), _edge(5, [3], [0])]
    assert_equal(_describe_loops(nested), "[ 0 1 2 3 : 1 2 3 4 5 ]")
    var eight = [_edge(1, [0], [2]), _edge(2, [2], [0]), _edge(3, [2], [4]), _edge(4, [4], [2])]
    assert_equal(_describe_loops(eight), "[ 0 2 4 : 1 2 3 4 ]")

    # Only some of the sources and destinations of a hyperedge are in the loop.
    assert_equal(_describe_loops([_edge(1, [0, 1], [2, 3]), _edge(2, [2, 4], [1, 5])]), "[ 1 2 : 1 2 ]")
    # Negative and very large IDs.
    assert_equal(_describe_loops([_edge(1, [-5], [Int.MAX]), _edge(2, [Int.MAX], [-5])]), "[ -5 " + String(Int.MAX) + " : 1 2 ]")


def test_find_loops_of_any_length() raises:
    for size in [2, 10, 11, 5000]:
        var ring = List[Hyperedge]()
        for i in range(size - 1):
            ring.append(_edge(i, [i], [i + 1]))
        assert_equal(len(find_loops(ring).groups), 0)
        ring.append(_edge(size - 1, [size - 1], [0]))
        var loops = find_loops(ring)
        assert_equal(len(loops.groups), 1)
        assert_equal(len(loops.groups[0]), size)
        _assert_int_list_equal(detect_feedback_edges(ring), [size - 1])


def test_find_loops_agrees_with_reachability() raises:
    """Compares 300 random hypergraphs with the definition: two nodes are in one loop if each one reaches the other."""
    var state = 12345
    var with_loops = 0
    var several = 0
    for _ in range(300):
        state = (state * 1103515245 + 12345) % 2147483648
        var n = 2 + (state >> 8) % 7
        var edges = List[Hyperedge]()
        var reaches = List[Bool](length=n * n, fill=False)
        state = (state * 1103515245 + 12345) % 2147483648
        for e in range(1 + (state >> 8) % (n + 1)):
            var sources = List[Int]()
            var destinations = List[Int]()
            for k in range(4):  # One or two of each. The same node twice is not allowed.
                state = (state * 1103515245 + 12345) % 2147483648
                var node = (state >> 8) % n
                if k < 2 and node not in sources and (k == 0 or (state >> 20) % 3 == 0):
                    sources.append(node)
                elif k >= 2 and node not in destinations and (k == 2 or (state >> 20) % 3 == 0):
                    destinations.append(node)
            for s in range(len(sources)):
                for d in range(len(destinations)):
                    reaches[sources[s] * n + destinations[d]] = True
            edges.append(_edge(e, sources, destinations))
        for via in range(n):
            for a in range(n):
                for b in range(n):
                    if reaches[a * n + via] and reaches[via * n + b]:
                        reaches[a * n + b] = True

        var loops = find_loops(edges)
        with_loops += 1 if len(loops.groups) > 0 else 0
        several += 1 if len(loops.groups) > 1 else 0
        for a in range(n):
            assert_equal(a in loops.group_of, reaches[a * n + a])
            for b in range(n):
                if a in loops.group_of and b in loops.group_of:
                    assert_equal(loops.group_of[a] == loops.group_of[b], reaches[a * n + b] and reaches[b * n + a])
        # Marking a hyperedge as feedback is allowed exactly if it is inside a loop.
        for e in range(len(edges)):
            var inside = False
            for s in range(len(edges[e].source_ids)):
                for d in range(len(edges[e].destination_ids)):
                    inside = inside or reaches[edges[e].destination_ids[d] * n + edges[e].source_ids[s]]
                    inside = inside or edges[e].destination_ids[d] == edges[e].source_ids[s]
            var marked = edges.copy()
            marked[e] = Hyperedge(e, "E", edges[e].source_ids, edges[e].destination_ids, True, True)
            var accepted = True
            try:
                _ = detect_feedback_edges(marked)
            except:
                accepted = False
            assert_equal(accepted, inside)
    # The comparison means something only if there are enough graphs of each kind.
    assert_true(with_loops > 50 and with_loops < 290 and several > 10)


def test_detect_feedback_edges_errors() raises:
    var no_loop_true = List[Hyperedge]()
    no_loop_true.append(Hyperedge(1, "E1", _ids1(0), _ids1(1), True, True))
    with assert_raises(contains="Hyperedge 1 has 'is_feedback' set to true"):
        _ = detect_feedback_edges(no_loop_true)

    var rev_true = List[Hyperedge]()
    rev_true.append(Hyperedge(1, "E1", _ids1(1), _ids1(0), True, True))
    with assert_raises(contains="Hyperedge 1 has 'is_feedback' set to true"):
        _ = detect_feedback_edges(rev_true)

    var entering_true = List[Hyperedge]()
    entering_true.append(Hyperedge(1, "E1", _ids1(2), _ids1(0), True, True))
    entering_true.append(Hyperedge(2, "E2", _ids1(0), _ids1(1), True, None))
    entering_true.append(Hyperedge(3, "E3", _ids1(1), _ids1(0), True, None))
    with assert_raises(contains="Hyperedge 1 has"):
        _ = detect_feedback_edges(entering_true)

    var leaving_true = List[Hyperedge]()
    leaving_true.append(Hyperedge(1, "E1", _ids1(0), _ids1(1), True, None))
    leaving_true.append(Hyperedge(2, "E2", _ids1(1), _ids1(0), True, None))
    leaving_true.append(Hyperedge(3, "E3", _ids1(1), _ids1(2), True, True))
    with assert_raises(contains="Hyperedge 3 has"):
        _ = detect_feedback_edges(leaving_true)

    var all_false = List[Hyperedge]()
    all_false.append(Hyperedge(1, "E1", _ids1(0), _ids1(1), True, False))
    all_false.append(Hyperedge(2, "E2", _ids1(1), _ids1(0), True, False))
    with assert_raises(contains="set to false on every edge"):
        _ = detect_feedback_edges(all_false)


def test_detect_feedback_edges_deep_graph_iterative() raises:
    var chain = List[Hyperedge]()
    var n = 2000
    for i in range(n - 1):
        chain.append(Hyperedge(i, "C", _ids1(i), _ids1(i + 1), True, None))
    _assert_int_list_equal(detect_feedback_edges(chain), List[Int]())

    chain.append(Hyperedge(n - 1, "BACK", _ids1(n - 1), _ids1(0), True, None))
    _assert_int_list_equal(detect_feedback_edges(chain), _ids1(n - 1))


def test_sdn_orchestrator_validation_and_hotswap() raises:
    var nodes = List[WorkflowNode]()
    nodes.append(WorkflowNode(0, "N0"))
    nodes.append(WorkflowNode(1, "N1"))

    var valid_edges = List[Hyperedge]()
    valid_edges.append(Hyperedge(1, "LINK", _ids1(0), _ids1(1), True))

    var orch = AraratOrchestrator()
    orch.initialize_workflow(nodes, valid_edges)
    assert_equal(orch.node_status[0], "PENDING")
    assert_equal(orch.node_status[1], "PENDING")
    assert_false(orch.ack_signals[0])
    assert_false(orch.ack_signals[1])

    orch.emit_control_event(0, "ACK_RECEIVED")
    assert_true(orch.ack_signals[0])
    assert_false(orch.ack_signals[1])

    var swap_edges = List[Hyperedge]()
    swap_edges.append(Hyperedge(2, "SWAP", _ids1(1), _ids1(0), False))
    orch.update_topology(swap_edges)
    assert_equal(len(orch.hyperedges), 1)
    assert_equal(orch.hyperedges[0].label, "SWAP")

    var bad_dst = List[Hyperedge]()
    bad_dst.append(Hyperedge(3, "BAD_DST", _ids1(0), _ids1(99), True))
    with assert_raises(contains="unknown destination node ID: 99"):
        orch.update_topology(bad_dst)

    var bad_src = List[Hyperedge]()
    bad_src.append(Hyperedge(4, "BAD_SRC", _ids1(88), _ids1(1), True))
    with assert_raises(contains="unknown source node ID: 88"):
        orch.initialize_workflow(nodes, bad_src)

    var empty_src = List[Hyperedge]()
    empty_src.append(Hyperedge(5, "EMPTY_SRC", List[Int](), _ids1(1), True))
    with assert_raises(contains="empty sources"):
        orch.initialize_workflow(nodes, empty_src)

    var empty_dst = List[Hyperedge]()
    empty_dst.append(Hyperedge(6, "EMPTY_DST", _ids1(0), List[Int](), True))
    with assert_raises(contains="empty destinations"):
        orch.initialize_workflow(nodes, empty_dst)


def test_parser_security_and_edge_validation() raises:
    var parser = WorkflowParser()
    parser._validate_image_name("scripts/stimulator.py")
    parser._validate_image_name("kathiravelulab/neuromod-pm:latest")

    var forbidden = List[String]()
    forbidden.append(";")
    forbidden.append("&")
    forbidden.append("|")
    forbidden.append("`")
    forbidden.append("$")
    forbidden.append("(")
    forbidden.append(")")
    forbidden.append("<")
    forbidden.append(">")
    forbidden.append("\n")
    forbidden.append("\r")
    for i in range(len(forbidden)):
        var bad_img = "img" + forbidden[i] + "evil"
        with assert_raises(contains="Malicious character"):
            parser._validate_image_name(bad_img)

    var nodes = List[WorkflowNode]()
    nodes.append(WorkflowNode(0, "N0"))
    nodes.append(WorkflowNode(1, "N1"))

    var ok_edges = List[Hyperedge]()
    ok_edges.append(Hyperedge(1, "OK", _ids1(0), _ids1(1), True))
    parser.validate_edge_references(nodes, ok_edges)

    var empty_src = List[Hyperedge]()
    empty_src.append(Hyperedge(1, "E", List[Int](), _ids1(1), True))
    with assert_raises(contains="empty sources"):
        parser.validate_edge_references(nodes, empty_src)

    var empty_dst = List[Hyperedge]()
    empty_dst.append(Hyperedge(1, "E", _ids1(0), List[Int](), True))
    with assert_raises(contains="empty destinations"):
        parser.validate_edge_references(nodes, empty_dst)

    var unknown_src = List[Hyperedge]()
    unknown_src.append(Hyperedge(1, "E", _ids1(8), _ids1(1), True))
    with assert_raises(contains="unknown source node ID: 8"):
        parser.validate_edge_references(nodes, unknown_src)

    var unknown_dst = List[Hyperedge]()
    unknown_dst.append(Hyperedge(1, "E", _ids1(0), _ids1(9), True))
    with assert_raises(contains="unknown destination node ID: 9"):
        parser.validate_edge_references(nodes, unknown_dst)


def test_parser_loads_repo_workflows() raises:
    var parser = WorkflowParser()

    var neuro = parser.load_with_policy_from_yaml("workflows/neuromodulation.yaml")
    var neuro_nodes = neuro[0].copy()
    var neuro_edges = neuro[1].copy()
    var neuro_policy = neuro[2]
    assert_equal(len(neuro_nodes), 4)
    assert_equal(len(neuro_edges), 4)
    assert_equal(neuro_policy, "LATENCY_FIRST")
    _assert_int_list_equal(detect_feedback_edges(neuro_edges), _ids1(4))

    var multi = parser.load_with_policy_from_yaml("workflows/multisource_fusion.yaml")
    var multi_nodes = multi[0].copy()
    var multi_edges = multi[1].copy()
    var multi_policy = multi[2]
    assert_equal(len(multi_nodes), 6)
    assert_equal(multi_nodes[4].join_mode, "ANY")
    assert_equal(multi_nodes[5].join_mode, "ANY")
    assert_equal(len(multi_edges), 2)
    assert_equal(len(multi_edges[0].source_ids), 2)
    assert_equal(len(multi_edges[0].destination_ids), 2)
    assert_equal(len(multi_edges[1].source_ids), 2)
    assert_equal(len(multi_edges[1].destination_ids), 2)
    assert_equal(multi_policy, "LATENCY_FIRST")
    _assert_int_list_equal(detect_feedback_edges(multi_edges), List[Int]())


def _states(statuses: List[String], join_mode: String = "ALL") -> List[NodeState]:
    """Nodes n0, n1, ... The join mode is that of the last one."""
    var nodes = List[NodeState]()
    for i in range(len(statuses)):
        var mode = join_mode if i == len(statuses) - 1 else String("ALL")
        nodes.append(NodeState(i, "n" + String(i), mode, statuses[i], 1 if statuses[i] == "COMPLETED" else 0))
    return nodes^


def _no_feedback(edges: List[Hyperedge]) -> List[Bool]:
    return List[Bool](length=len(edges), fill=False)


def test_failure_blocks_only_what_depends_on_it() raises:
    # n0 fails. n1 and n2 hang off it, n3 -> n4 is a separate branch.
    var nodes = _states(["FAILED", "PENDING", "PENDING", "COMPLETED", "PENDING"])
    var edges = List[Hyperedge]()
    edges.append(Hyperedge(1, "A", 0, _ids1(1)))
    edges.append(Hyperedge(2, "B", 1, _ids1(2)))
    edges.append(Hyperedge(3, "C", 3, _ids1(4)))
    var blockers = find_blockers(nodes, edges, _no_feedback(edges))
    _assert_int_list_equal(blockers[1], _ids1(0))
    _assert_int_list_equal(blockers[2], _ids1(0))
    assert_equal(len(blockers[0]) + len(blockers[3]) + len(blockers[4]), 0)

    var lines = describe_unfinished(nodes, edges, _no_feedback(edges), "the run ended first")
    assert_equal(len(lines), 3)
    assert_equal(lines[0], "Node 1 (n1) did not run: blocked by failed Node 0 (n0)")
    assert_equal(lines[2], "Node 4 (n4) did not run: the run ended first")


def test_any_join_is_blocked_only_when_every_cohort_is() raises:
    var edges = List[Hyperedge]()
    edges.append(Hyperedge(1, "PRIMARY", 0, _ids1(2)))
    edges.append(Hyperedge(2, "BACKUP", 1, _ids1(2)))
    var one_failed = find_blockers(_states(["FAILED", "PENDING", "PENDING"], "ANY"), edges, _no_feedback(edges))
    assert_equal(len(one_failed[2]), 0)
    var both_failed = find_blockers(_states(["FAILED", "FAILED", "PENDING"], "ANY"), edges, _no_feedback(edges))
    _assert_int_list_equal(both_failed[2], _ids2(0, 1))


def test_ready_node_is_not_blocked() raises:
    # n0 failed, but feedback lets the ANY node n1 start, so neither n1 nor n2 is blocked.
    var nodes = _states(["FAILED", "PENDING", "PENDING"])
    nodes[1].join_mode = "ANY"
    var edges = List[Hyperedge]()
    edges.append(Hyperedge(1, "IN", 0, _ids1(1)))
    edges.append(Hyperedge(2, "SELF", 1, _ids1(1)))
    edges.append(Hyperedge(3, "OUT", 1, _ids1(2)))
    var feedback = _no_feedback(edges)
    feedback[1] = True
    assert_equal(len(find_blockers(nodes, edges, feedback)[1]), 1)
    nodes[1].ready = True
    var blockers = find_blockers(nodes, edges, feedback)
    assert_equal(len(blockers[1]) + len(blockers[2]), 0)


def test_failure_inside_a_loop_blocks_the_rest_of_the_round() raises:
    # n0 -> n1 -> n2 -> n0. n0 and n2 completed a round, then n1 failed in the next one.
    var nodes = _states(["COMPLETED", "FAILED", "PENDING"])
    nodes[2].runs = 2
    var edges = List[Hyperedge]()
    edges.append(Hyperedge(1, "A", 0, _ids1(1)))
    edges.append(Hyperedge(2, "B", 1, _ids1(2)))
    edges.append(Hyperedge(3, "LOOP", 2, _ids1(0)))
    var feedback = _no_feedback(edges)
    feedback[2] = True
    var lines = describe_unfinished(nodes, edges, feedback, "unused")
    assert_equal(len(lines), 1)
    assert_equal(lines[0], "Node 2 (n2) ran 2x and then stopped: blocked by failed Node 1 (n1)")

    # Without a failure, waiting for the next round is nothing to report.
    nodes[1].status = "COMPLETED"
    assert_equal(len(describe_unfinished(nodes, edges, feedback, "unused")), 0)


def test_retry_delay_doubles_up_to_an_hour() raises:
    var policy = RunPolicy(0, 1000, 500)
    assert_equal(policy.delay_after(1), 500)
    assert_equal(policy.delay_after(2), 1_000)
    assert_equal(policy.delay_after(5), 8_000)
    assert_equal(policy.delay_after(999), 3_600_000)
    # A first delay of two hours was asked for, so it is not shortened.
    assert_equal(RunPolicy(0, 3, 7_200_000).delay_after(2), 7_200_000)
    assert_equal(RunPolicy().delay_after(2), 0)


def test_run_policy_from_the_mojo_api_is_checked() raises:
    RunPolicy().check()
    with assert_raises(contains="cannot be negative"):
        RunPolicy(-1).check()
    with assert_raises(contains="cannot be negative"):
        RunPolicy(0, 3, -1).check()
    with assert_raises(contains="at least one attempt"):
        RunPolicy(0, 0).check()


def test_durations_are_printed_in_seconds() raises:
    assert_equal(format_ms(1_500), "1.5 s")
    assert_equal(format_ms(1), "0.001 s")
    assert_equal(format_ms(2_592_000_000), "2,592,000 s")


def main() raises:
    TestSuite.discover_tests[__functions_in_module()]().run()
