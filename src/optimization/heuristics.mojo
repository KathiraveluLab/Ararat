from src.core.node import Node
from src.core.link import Link
from src.core.service import Service
from src.optimization.policy_weights import PolicyWeights
from std.collections import List

struct FineGrainedHeuristic:
    """
    Implements the Fine-Grained Heuristic for ARARAT.
    Targets polynomial-time execution for edge collaboration.
    """
    def __init__(out self):
        pass

    def score_node(
        self,
        node: Node,
        links: List[Link],
        lambda_w: Float64 = 0.5,
        mu_w: Float64 = 0.01
    ) -> Float64:
        """
        Computes the link-aware placement utility score S(n) for a candidate host.
        Uses outgoing directed links (link.source_id == node.id) so bi-directional spans
        are counted exactly once per span.
        """
        var incident_link_count: Int = 0
        var total_link_latency: Float64 = 0.0
        var total_link_bandwidth: Float64 = 0.0

        for j in range(len(links)):
            var link = links[j].copy()
            if link.source_id == node.id:
                incident_link_count += 1
                total_link_latency += link.latency
                total_link_bandwidth += link.bandwidth

        var avg_latency: Float64 = 1.0
        if incident_link_count > 0:
            avg_latency = total_link_latency / Float64(incident_link_count)

        var resource_capacity = node.available_cpu + (node.available_memory / 10.0)
        var latency_penalty = lambda_w * avg_latency
        var bandwidth_bonus = mu_w * total_link_bandwidth
        return resource_capacity - latency_penalty + bandwidth_bonus

    def marginal_power_w(
        self,
        node: Node,
        links: List[Link],
        service: Service
    ) -> Float64:
        """
        Computes marginal compute + transport power (W) for placing a service on candidate host.
        Waking an idle host incurs its PUE-scaled idle baseline plus dynamic utilization power,
        whereas colocating on an already-active host incurs only dynamic utilization + transport power.
        """
        if node.cpu_capacity <= 0.0:
            return 0.0
        var delta_util = service.cpu_required / node.cpu_capacity
        var dyn_w = node.pue * (node.peak_power_w - node.idle_power_w) * delta_util
        var compute_w = dyn_w
        if not node.is_active():
            compute_w += node.pue * node.idle_power_w

        var out_count: Int = 0
        var total_link_e: Float64 = 0.0
        for j in range(len(links)):
            var link = links[j].copy()
            if link.source_id == node.id:
                out_count += 1
                total_link_e += link.energy_per_mbps_w
        var avg_link_e: Float64 = 0.0
        if out_count > 0:
            avg_link_e = total_link_e / Float64(out_count)
        var net_w = service.bandwidth_required * avg_link_e
        return compute_w + net_w

    def marginal_carbon_g_hr(
        self,
        node: Node,
        links: List[Link],
        service: Service
    ) -> Float64:
        """Computes marginal operational carbon emission rate (gCO2e/h) for a candidate placement."""
        return (self.marginal_power_w(node, links, service) / 1000.0) * node.carbon_intensity

    def marginal_cost_hr(
        self,
        node: Node,
        links: List[Link],
        service: Service
    ) -> Float64:
        """Computes marginal hourly compute and network egress cost for a candidate placement."""
        var out_count: Int = 0
        var total_bw_cost: Float64 = 0.0
        for j in range(len(links)):
            var link = links[j].copy()
            if link.source_id == node.id:
                out_count += 1
                total_bw_cost += link.unit_bw_cost
        var avg_bw_cost: Float64 = 0.0
        if out_count > 0:
            avg_bw_cost = total_bw_cost / Float64(out_count)
        return (service.cpu_required * node.unit_cpu_cost) + (service.bandwidth_required * avg_bw_cost)

    def score_node_with_policy(
        self,
        node: Node,
        links: List[Link],
        service: Service,
        lambda_w: Float64 = 0.5,
        mu_w: Float64 = 0.01,
        eta_w: Float64 = 0.0,
        carbon_w: Float64 = 0.0,
        kappa_w: Float64 = 0.0
    ) -> Float64:
        """
        Multi-objective placement utility extending S(n) with energy, carbon, and cost penalties:
        S_policy(n, s) = S(n) - eta_w * dP - carbon_w * dG - kappa_w * dC.
        """
        var base = self.score_node(node, links, lambda_w, mu_w)
        if eta_w == 0.0 and carbon_w == 0.0 and kappa_w == 0.0:
            return base
        var p_pen = eta_w * self.marginal_power_w(node, links, service)
        var g_pen = carbon_w * self.marginal_carbon_g_hr(node, links, service)
        var c_pen = kappa_w * self.marginal_cost_hr(node, links, service)
        return base - p_pen - g_pen - c_pen

    def allocate_service(
        self, 
        nodes: List[Node], 
        links: List[Link], 
        service: Service,
        lambda_w: Float64 = 0.5,
        mu_w: Float64 = 0.01,
        eta_w: Float64 = 0.0,
        carbon_w: Float64 = 0.0,
        kappa_w: Float64 = 0.0
    ) -> Int:
        """
        Finds the optimal node for a given service request under latency, bandwidth,
        and optional energy, carbon, and cost policy penalties.
        """
        var optimal_node_id: Int = -1
        var highest_score: Float64 = 0.0
        
        for i in range(len(nodes)):
            var node = nodes[i].copy()
            if node.node_type != "SDN" and node.node_type != "CLIENT":
                if node.available_cpu >= service.cpu_required and node.available_memory >= service.memory_required:
                    var current_score = self.score_node_with_policy(
                        node, links, service, lambda_w, mu_w, eta_w, carbon_w, kappa_w
                    )
                    # Large weights can push the score of every host that fits far below zero.
                    if optimal_node_id == -1 or current_score > highest_score:
                        highest_score = current_score
                        optimal_node_id = node.id
        
        return optimal_node_id

    def allocate_service_by_policy(
        self,
        nodes: List[Node],
        links: List[Link],
        service: Service,
        policy_name: String
    ) -> Int:
        """
        Dispatches placement using one of Ararat's five named scheduling policies:
        LATENCY_FIRST, ENERGY_AWARE, CARBON_AWARE, COST_AWARE, or BALANCED_GREEN.
        """
        var w = PolicyWeights.of(policy_name)
        return self.allocate_service(nodes, links, service, w.lambda_w, w.mu_w, w.eta_w, w.carbon_w, w.kappa_w)

    def calculate_serving_time(mut self, transmission_time: Float64, processing_time: Float64) -> Float64:
        """
        Serving time is the sum of transmission and processing time.
        """
        return transmission_time + processing_time

def reserve_resources(mut nodes: List[Node], node_id: Int, service: Service) -> Bool:
    """
    Deducts CPU and memory required by a placed service from the target host node.
    """
    for i in range(len(nodes)):
        if nodes[i].id == node_id:
            if nodes[i].available_cpu >= service.cpu_required and nodes[i].available_memory >= service.memory_required:
                nodes[i].available_cpu -= service.cpu_required
                nodes[i].available_memory -= service.memory_required
                return True
            return False
    return False

struct CoarseGrainedHeuristic:
    """
    Implements the Coarse-Grained Heuristic for ARARAT.
    Provides a greedy, sub-optimal baseline for service placement.
    """
    def __init__(out self):
        pass

    def allocate_service(
        self, 
        nodes: List[Node], 
        service: Service
    ) -> Int:
        """
        Selects the node with the absolute highest available CPU capacity
        that satisfies both CPU and memory requirements.
        Ignores network distance and link costs.
        """
        var best_node_id: Int = -1
        var max_cpu: Float64 = -1.0
        
        for i in range(len(nodes)):
            var node = nodes[i].copy()
            if node.node_type != "SDN" and node.node_type != "CLIENT":
                if node.available_cpu >= service.cpu_required and node.available_memory >= service.memory_required:
                    if node.available_cpu > max_cpu:
                        max_cpu = node.available_cpu
                        best_node_id = node.id
        
        return best_node_id
