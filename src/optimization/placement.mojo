from std.collections import List
from src.core.link import Link
from src.core.node import Node
from src.core.service import Service
from src.optimization.bandwidth_allocation import BandwidthAllocator
from src.optimization.heuristics import FineGrainedHeuristic, reserve_resources
from src.optimization.policy_weights import PolicyWeights


# Reserved on top of the bandwidth a service asks for.
comptime BANDWIDTH_SAFETY_FACTOR = 1.1


struct Placement(Copyable, Movable):
    var host_id: Int  # -1 if no host fits.
    var link: Int     # The position of the link that carries its bandwidth, or -1 if it needs none.

    def __init__(out self, host_id: Int = -1, link: Int = -1):
        self.host_id = host_id
        self.link = link


def _find_link(links: List[Link], host_id: Int, bandwidth: Float64) -> Int:
    """The position of the first outgoing link of a host with this much bandwidth free, or -1."""
    for i in range(len(links)):
        if links[i].source_id == host_id and links[i].available_bandwidth >= bandwidth:
            return i
    return -1


def place_services(
    mut nodes: List[Node], mut links: List[Link], services: List[Service], weights: PolicyWeights
) -> List[Placement]:
    """
    Places the services in the order they are listed and reserves what each one needs, so the
    next one sees what is left. A host fits if it has the CPU and memory free, and the
    bandwidth on one outgoing link.
    Must stay consistent with place_services in scripts/placement.py, which POST /policy uses.
    """
    var heuristic = FineGrainedHeuristic()
    var allocator = BandwidthAllocator()
    var placements = List[Placement]()
    for i in range(len(services)):
        var bandwidth = allocator.calculate_required_bandwidth(services[i].bandwidth_required, BANDWIDTH_SAFETY_FACTOR)
        # The heuristic checks CPU and memory itself.
        var candidates = List[Node]()
        for k in range(len(nodes)):
            if bandwidth == 0.0 or _find_link(links, nodes[k].id, bandwidth) != -1:
                candidates.append(nodes[k].copy())
        var placement = Placement(heuristic.allocate_service(
            candidates, links, services[i],
            weights.lambda_w, weights.mu_w, weights.eta_w, weights.carbon_w, weights.kappa_w,
        ))
        if placement.host_id != -1:
            _ = reserve_resources(nodes, placement.host_id, services[i])
            if bandwidth > 0.0:
                placement.link = _find_link(links, placement.host_id, bandwidth)
                links[placement.link].available_bandwidth -= bandwidth
        placements.append(placement^)
    return placements^
