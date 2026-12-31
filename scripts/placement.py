"""
Chooses hosts for services like src/optimization/placement.mojo and heuristics.mojo do, for programs that have no
Mojo at hand such as the Northbound API. tests/test_policy_switch.py compares the two on random networks. The
operations are in the same order as there, because rounding can decide between two hosts that are almost equally good.
"""

from dataclasses import dataclass

BANDWIDTH_SAFETY_FACTOR = 1.1  # Reserved on top of the bandwidth a service asks for.
WEIGHTS = ("lambda_w", "mu_w", "eta_w", "carbon_w", "kappa_w")  # latency, bandwidth, energy, carbon, cost
# What each policy weighs unless others are asked for, in the order of WEIGHTS.
POLICY_WEIGHTS = {
    "LATENCY_FIRST": (0.5, 0.01, 0.0, 0.0, 0.0),
    "ENERGY_AWARE": (0.5, 0.01, 3.0, 0.0, 0.0),
    "CARBON_AWARE": (0.5, 0.01, 0.0, 10.0, 0.0),
    "COST_AWARE": (0.5, 0.01, 0.0, 0.0, 350.0),
    "BALANCED_GREEN": (0.5, 0.01, 2.5, 5.0, 120.0),
}
NO_SERVICES = ("SDN", "CLIENT")  # Kinds of network nodes that run none.


@dataclass
class Host:
    id: int
    name: str
    cpu_capacity: float
    memory_capacity: float
    available_cpu: float
    available_memory: float
    idle_power_w: float = 0.0
    peak_power_w: float = 0.0
    pue: float = 1.0
    carbon_intensity: float = 0.0
    unit_cpu_cost: float = 0.0


@dataclass
class Link:
    source: int
    bandwidth: float
    available_bandwidth: float
    latency: float
    energy_per_mbps_w: float = 0.0
    unit_bw_cost: float = 0.0


@dataclass(frozen=True)
class Service:
    id: int
    name: str
    cpu: float
    memory: float
    bandwidth: float


def _average(values, default=0.0):
    total = 0.0
    for value in values:  # Not sum(), which rounds differently.
        total += value
    return total / len(values) if values else default


def score(host, links, service, weights):
    """How well a host suits a service. `links` are the outgoing ones of the host."""
    latency, bandwidth, energy, carbon, cost = weights
    total_bandwidth = 0.0
    for link in links:
        total_bandwidth += link.bandwidth
    result = (
        host.available_cpu + host.available_memory / 10.0
        - latency * _average([link.latency for link in links], 1.0) + bandwidth * total_bandwidth
    )
    if energy == carbon == cost == 0.0:
        return result

    power = 0.0
    if host.cpu_capacity > 0.0:
        power = host.pue * (host.peak_power_w - host.idle_power_w) * (service.cpu / host.cpu_capacity)
        if not host.available_cpu < host.cpu_capacity:  # It would have to be woken up.
            power += host.pue * host.idle_power_w
        power += service.bandwidth * _average([link.energy_per_mbps_w for link in links])
    price = service.cpu * host.unit_cpu_cost + service.bandwidth * _average([link.unit_bw_cost for link in links])
    return result - energy * power - carbon * (power / 1000.0 * host.carbon_intensity) - cost * price


def place_services(hosts, links, services, weights):
    """
    Places the services in the order they are listed and reserves what each one needs, so the next one sees what is
    left. A host fits if it has the CPU and memory free, and the bandwidth on one outgoing link. Of hosts that are
    equally good, the first one is taken.
    Returns for each service the host and the position of the link that carries its bandwidth. Both can be None.
    """
    outgoing = {}
    for position, link in enumerate(links):
        outgoing.setdefault(link.source, []).append((position, link))
    placements = []
    for service in services:
        bandwidth = service.bandwidth * BANDWIDTH_SAFETY_FACTOR
        best = None
        for host in hosts:
            if host.name in NO_SERVICES or host.available_cpu < service.cpu or host.available_memory < service.memory:
                continue
            own = outgoing.get(host.id, [])
            position = next((i for i, link in own if link.available_bandwidth >= bandwidth), None)
            if bandwidth > 0.0 and position is None:
                continue
            value = score(host, [link for _, link in own], service, weights)
            if best is None or value > best[0]:
                best = value, host, position if bandwidth > 0.0 else None
        if best is None:
            placements.append((None, None))
            continue
        _, host, position = best
        host.available_cpu -= service.cpu
        host.available_memory -= service.memory
        if position is not None:
            links[position].available_bandwidth -= bandwidth
        placements.append((host, position))
    return placements
