from std.collections import List
from src.core.link import Link
from src.core.node import Node
from src.core.service import Service
from src.optimization.bandwidth_allocation import BandwidthAllocator
from src.optimization.heuristics import FineGrainedHeuristic, reserve_resources


# Reserved on top of the bandwidth a service asks for.
comptime BANDWIDTH_SAFETY_FACTOR = 1.1


def _find_link(links: List[Link], host_id: Int, bandwidth: Float64) -> Int:
    """The position of the first outgoing link of a host with this much bandwidth free, or -1."""
    for i in range(len(links)):
        if links[i].source_id == host_id and links[i].available_bandwidth >= bandwidth:
            return i
    return -1


def place_services(
    mut nodes: List[Node], mut links: List[Link], services: List[Service], policy: String
) -> List[Int]:
    """
    Places the services in the order they are listed and reserves what each one needs, so the
    next one sees what is left. A host fits if it has the CPU and memory free, and the
    bandwidth on one outgoing link. Returns a host ID per service, or -1 if no host fits.
    """
    var heuristic = FineGrainedHeuristic()
    var allocator = BandwidthAllocator()
    var host_ids = List[Int]()
    for i in range(len(services)):
        var bandwidth = allocator.calculate_required_bandwidth(services[i].bandwidth_required, BANDWIDTH_SAFETY_FACTOR)
        # The heuristic checks CPU and memory itself.
        var candidates = List[Node]()
        for k in range(len(nodes)):
            if bandwidth == 0.0 or _find_link(links, nodes[k].id, bandwidth) != -1:
                candidates.append(nodes[k].copy())
        var host_id = heuristic.allocate_service_by_policy(candidates, links, services[i], policy)
        if host_id != -1:
            _ = reserve_resources(nodes, host_id, services[i])
            if bandwidth > 0.0:
                links[_find_link(links, host_id, bandwidth)].available_bandwidth -= bandwidth
        host_ids.append(host_id)
    return host_ids^
