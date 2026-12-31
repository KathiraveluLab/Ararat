"""
Where the services of a workflow are placed, saved in Neo4j.

Each :ServiceNode keeps what it needs from a host (cpu, memory, bandwidth and placement_order, its position in the
workflow file) and what the last placement decided (placement_policy, placement_weights and placement_host). The
needs are there only if the workflow was started with --place. A :MAPPED_TO relationship reserves a part of a host.

scripts/policy_switch.py does the same as place_nodes for POST /policy, which has no Mojo at hand.
"""

from std.collections import Dict, List, Optional
from std.python import Python, PythonObject
from src.core.link import Link
from src.core.node import Node
from src.core.service import Service
from src.core.workflow_node import WorkflowNode
from src.optimization.placement import BANDWIDTH_SAFETY_FACTOR, place_services
from src.optimization.policy_weights import PolicyWeights


struct PlacementReport(Copyable, Movable):
    var policy: String
    var moved: List[String]     # "Node 1 (B) from Berlin to Paris" for each node that has another host now.
    var unplaced: List[Service]  # The nodes that no host had room for.

    def __init__(out self, policy: String):
        self.policy = policy
        self.moved = List[String]()
        self.unplaced = List[Service]()

    def print_warnings(self):
        for i in range(len(self.unplaced)):
            ref service = self.unplaced[i]
            print(
                "   [Placement Warning] Node " + String(service.id) + " (" + service.service_type
                + ") was not placed: no host has " + String(service.cpu_required) + " CPU, "
                + String(service.memory_required) + " MB memory and "
                + String(service.bandwidth_required * BANDWIDTH_SAFETY_FACTOR) + " Mbps on one link free"
            )


def save_hosts(tx: PythonObject, hosts: List[Node], links: List[Link]) raises:
    """Replace the hosts and links in Neo4j, with everything that a policy needs to compare them."""
    var builtins = Python.import_module("builtins")
    tx.run("MATCH (n:NetworkNode) DETACH DELETE n").consume()
    var parameters = Python.dict()
    var rows = builtins.list()
    for i in range(len(hosts)):
        ref host = hosts[i]
        var row = Python.dict()
        row["id"] = host.id
        row["name"] = host.node_type
        row["cpu_capacity"] = host.cpu_capacity
        row["available_cpu"] = host.available_cpu
        row["memory_capacity"] = host.memory_capacity
        row["available_memory"] = host.available_memory
        row["node_type"] = "EDGE"
        row["idle_power_w"] = host.idle_power_w
        row["peak_power_w"] = host.peak_power_w
        row["pue"] = host.pue
        row["carbon_intensity"] = host.carbon_intensity
        row["unit_cpu_cost"] = host.unit_cpu_cost
        rows.append(row)
    parameters["hosts"] = rows
    tx.run("UNWIND $hosts AS host CREATE (n:NetworkNode) SET n = host", parameters).consume()

    rows = builtins.list()
    for i in range(len(links)):
        ref link = links[i]
        var values = Python.dict()
        values["position"] = i  # Among links that are equally good, the first one is taken.
        values["bandwidth"] = link.bandwidth
        values["available_bandwidth"] = link.available_bandwidth
        values["latency"] = link.latency
        values["energy_per_mbps_w"] = link.energy_per_mbps_w
        values["unit_bw_cost"] = link.unit_bw_cost
        var row = Python.dict()
        row["source"] = link.source_id
        row["destination"] = link.dest_id
        row["values"] = values
        rows.append(row)
    parameters["links"] = rows
    tx.run(
        "UNWIND $links AS row MATCH (a:NetworkNode {id: row.source}), (b:NetworkNode {id: row.destination}) "
        "CREATE (a)-[l:LINK]->(b) SET l = row.values",
        parameters,
    ).consume()


def save_needs(tx: PythonObject, nodes: List[WorkflowNode]) raises:
    """Save what each node needs from its host. Until place_nodes runs, no policy has placed them."""
    var rows = Python.import_module("builtins").list()
    for i in range(len(nodes)):
        var row = Python.dict()
        row["id"] = nodes[i].id
        row["order"] = i
        row["cpu"] = nodes[i].cpu
        row["memory"] = nodes[i].memory
        row["bandwidth"] = nodes[i].bandwidth
        rows.append(row)
    var parameters = Python.dict()
    parameters["nodes"] = rows
    tx.run(
        "UNWIND $nodes AS row MATCH (n:ServiceNode {id: row.id}) "
        "SET n.cpu = row.cpu, n.memory = row.memory, n.bandwidth = row.bandwidth, n.placement_order = row.order "
        "REMOVE n.placement_policy, n.placement_weights, n.placement_host",
        parameters,
    ).consume()


def _read_policy(tx: PythonObject) raises -> Tuple[String, PolicyWeights]:
    """The active policy. One that was saved without weights has its default ones."""
    var row = tx.run(
        "MATCH (p:ControlPolicy {id: 'active'}) RETURN p.policy AS policy, "
        "[p.lambda_w, p.mu_w, p.eta_w, p.carbon_w, p.kappa_w] AS weights LIMIT 1"
    ).single()
    if row is None:
        return ("LATENCY_FIRST", PolicyWeights())
    var name = String(row["policy"])
    var saved = row["weights"]
    if Python.none() in saved:
        return (name, PolicyWeights.of(name))
    return (name, PolicyWeights(
        Float64(py=saved[0]), Float64(py=saved[1]), Float64(py=saved[2]), Float64(py=saved[3]), Float64(py=saved[4])
    ))


def _read_hosts(tx: PythonObject) raises -> List[Node]:
    """
    Lock the hosts, so that two placements cannot give away the same room. A placement locks the nodes before the
    hosts, always in ID order.
    """
    var hosts = List[Node]()
    for row in Python.import_module("builtins").list(tx.run(
        "MATCH (h:NetworkNode) WITH h ORDER BY h.id SET h._placement_lock = true REMOVE h._placement_lock "
        "RETURN h.id AS id, h.name AS name, h.cpu_capacity AS cpu, h.memory_capacity AS memory, "
        "h.idle_power_w AS idle_power_w, h.peak_power_w AS peak_power_w, h.pue AS pue, "
        "h.carbon_intensity AS carbon_intensity, h.unit_cpu_cost AS unit_cpu_cost ORDER BY h.id"
    )):
        hosts.append(Node(
            Int(py=row["id"]), String(row["name"]), Float64(py=row["cpu"]), Float64(py=row["memory"]),
            Float64(py=row["idle_power_w"]), Float64(py=row["peak_power_w"]), Float64(py=row["pue"]),
            Float64(py=row["carbon_intensity"]), Float64(py=row["unit_cpu_cost"]),
        ))
    return hosts^


def _read_links(tx: PythonObject) raises -> List[Link]:
    var links = List[Link]()
    for row in Python.import_module("builtins").list(tx.run(
        "MATCH (a:NetworkNode)-[l:LINK]->(b:NetworkNode) "
        "RETURN a.id AS source, b.id AS destination, l.bandwidth AS bandwidth, l.latency AS latency, "
        "l.energy_per_mbps_w AS energy_per_mbps_w, l.unit_bw_cost AS unit_bw_cost ORDER BY l.position"
    )):
        links.append(Link(
            Int(py=row["source"]), Int(py=row["destination"]), Float64(py=row["bandwidth"]), Float64(py=row["latency"]),
            Float64(py=row["energy_per_mbps_w"]), Float64(py=row["unit_bw_cost"]),
        ))
    return links^


def _subtract_kept(tx: PythonObject, ids: PythonObject, mut hosts: List[Node], mut links: List[Link]) raises:
    """Take away what the nodes that keep their host reserve there."""
    var positions = Dict[Int, Int]()
    for i in range(len(hosts)):
        positions[hosts[i].id] = i
    var parameters = Python.dict()
    parameters["ids"] = ids
    for row in Python.import_module("builtins").list(tx.run(
        "MATCH (n:ServiceNode)-[m:MAPPED_TO]->(h:NetworkNode) WHERE NOT n.id IN $ids "
        "RETURN h.id AS host, m.cpu AS cpu, m.memory AS memory, m.bandwidth AS bandwidth, m.link AS link "
        "ORDER BY n.placement_order",
        parameters,
    )):
        var at = positions[Int(py=row["host"])]
        hosts[at].available_cpu -= Float64(py=row["cpu"])
        hosts[at].available_memory -= Float64(py=row["memory"])
        if row["link"] is not None:
            links[Int(py=row["link"])].available_bandwidth -= Float64(py=row["bandwidth"])


def _save_free(tx: PythonObject, hosts: List[Node], links: List[Link]) raises:
    var builtins = Python.import_module("builtins")
    var parameters = Python.dict()
    var rows = builtins.list()
    for i in range(len(hosts)):
        var row = Python.dict()
        row["id"] = hosts[i].id
        row["cpu"] = hosts[i].available_cpu
        row["memory"] = hosts[i].available_memory
        rows.append(row)
    parameters["hosts"] = rows
    tx.run(
        "UNWIND $hosts AS row MATCH (h:NetworkNode {id: row.id}) "
        "SET h.available_cpu = row.cpu, h.available_memory = row.memory",
        parameters,
    ).consume()
    rows = builtins.list()
    for i in range(len(links)):
        rows.append(links[i].available_bandwidth)
    parameters["free"] = rows
    tx.run(
        "MATCH (:NetworkNode)-[l:LINK]->(:NetworkNode) SET l.available_bandwidth = $free[l.position]", parameters
    ).consume()


def place_nodes(tx: PythonObject, only_waiting: Bool = True) raises -> PlacementReport:
    """
    Place each node that another policy than the active one has placed, or none yet, in the caller's transaction.
    Nodes that are not PENDING keep their host unless only_waiting is False, and so does what they reserved.
    Does nothing for a workflow that was started without --place.
    """
    var builtins = Python.import_module("builtins")
    var active = _read_policy(tx)
    ref weights = active[1]
    var report = PlacementReport(active[0])
    var parameters = Python.dict()
    parameters["policy"] = active[0]
    parameters["weights"] = Python.list(
        weights.lambda_w, weights.mu_w, weights.eta_w, weights.carbon_w, weights.kappa_w
    )
    parameters["only_waiting"] = only_waiting
    # A graph that was never placed lacks these keys, which Neo4j would warn about.
    parameters["keys"] = Python.list("cpu", "placement_policy", "placement_weights")
    var ids = builtins.list()
    var due = String(
        "(n.status = 'PENDING' OR NOT $only_waiting) AND n[$keys[0]] IS NOT NULL "
        "AND (coalesce(n[$keys[1]], '') <> $policy OR n[$keys[2]] <> $weights) "
    )
    for row in builtins.list(tx.run(
        "MATCH (n:ServiceNode) WHERE " + due + "RETURN n.id AS id",
        parameters,
    )):
        ids.append(row["id"])
    if len(ids) == 0:
        return report^

    # Another worker may have claimed or placed one of them in the meantime.
    parameters["ids"] = ids
    var found = builtins.list(tx.run(
        "MATCH (n:ServiceNode) WHERE n.id IN $ids WITH n ORDER BY n.id "
        "SET n._placement_lock = true REMOVE n._placement_lock "
        "WITH n WHERE " + due +
        "RETURN n.id AS id, n.name AS name, n.cpu AS cpu, n.memory AS memory, n.bandwidth AS bandwidth, "
        "n.placement_host AS host ORDER BY n.placement_order",
        parameters,
    ))
    if len(found) == 0:
        return report^
    ids = builtins.list()
    var services = List[Service]()
    for row in found:
        ids.append(row["id"])
        services.append(Service(
            Int(py=row["id"]), String(row["name"]), Float64(py=row["cpu"]), Float64(py=row["memory"]),
            Float64(py=row["bandwidth"]),
        ))
    parameters["ids"] = ids
    var hosts = _read_hosts(tx)
    var links = _read_links(tx)
    _subtract_kept(tx, ids, hosts, links)
    var placements = place_services(hosts, links, services, weights)

    var names = Dict[Int, String]()
    for i in range(len(hosts)):
        names[hosts[i].id] = hosts[i].node_type
    var rows = builtins.list()
    for i in range(len(services)):
        ref service = services[i]
        ref placement = placements[i]
        var row = Python.dict()
        row["id"] = service.id
        row["cpu"] = service.cpu_required
        row["memory"] = service.memory_required
        row["bandwidth"] = service.bandwidth_required * BANDWIDTH_SAFETY_FACTOR
        row["link"] = Python.none() if placement.link == -1 else PythonObject(placement.link)
        row["host"] = Python.none()
        row["host_id"] = placement.host_id
        var old = String("no host") if found[i]["host"] is None else String(found[i]["host"])
        var new = String("no host")
        if placement.host_id == -1:
            report.unplaced.append(service.copy())
        else:
            new = names[placement.host_id].copy()
            row["host"] = new
        if old != new:
            report.moved.append(
                "Node " + String(service.id) + " (" + service.service_type + ") from " + old + " to " + new
            )
        rows.append(row)
    parameters["rows"] = rows
    tx.run("MATCH (n:ServiceNode)-[m:MAPPED_TO]->() WHERE n.id IN $ids DELETE m", parameters).consume()
    tx.run(
        "UNWIND $rows AS row MATCH (n:ServiceNode {id: row.id}) "
        "SET n.placement_policy = $policy, n.placement_weights = $weights, n.placement_host = row.host "
        "WITH n, row MATCH (h:NetworkNode {id: row.host_id}) "
        "CREATE (n)-[:MAPPED_TO {cpu: row.cpu, memory: row.memory, bandwidth: row.bandwidth, link: row.link}]->(h)",
        parameters,
    ).consume()
    _save_free(tx, hosts, links)
    return report^


def place_restarted_nodes(tx: PythonObject) raises:
    """
    Follow a policy switch that came while these nodes were running or done. It left them on their host, but they
    wait to run once more now, for the next round of a loop or because their worker was lost.
    """
    var report = place_nodes(tx)
    for i in range(len(report.moved)):
        print("   [Placement] " + report.policy + " moved " + report.moved[i])
    report.print_warnings()
