"""
Switches the placement policy of the workflow in Neo4j, and chooses new hosts for the nodes that wait to run.

A node that is running or done keeps its host, and what it has reserved there. If it runs once more, for the next
round of a loop or because its worker was lost, the orchestrator places it then. place_nodes in
src/controller/placement_store.mojo does that, by the same rules and with the same properties in Neo4j.
"""

import time

from scripts.placement import BANDWIDTH_SAFETY_FACTOR, POLICY_WEIGHTS, WEIGHTS, Host, Link, Service, place_services

# How often a switch is tried that Neo4j broke off because a worker held what it needed.
MAX_ATTEMPTS = 5
NOT_PLACED = "The workflow was not started with --place, so its nodes have no host."
OTHER_HOSTS = "The hosts were not saved by --place of this version. Start the workflow with --place again to move its nodes."


def policy_weights(policy, given=None):
    """The weights of a policy by name, with those that were given instead of its own."""
    given = given or {}
    return {
        name: float(given.get(name, default)) for name, default in zip(WEIGHTS, POLICY_WEIGHTS[policy], strict=True)
    }


def _read_hosts(tx):
    """The hosts and links with nothing reserved. Locks the hosts, always after the nodes and in ID order."""
    hosts = [Host(**row) for row in tx.run(
        "MATCH (h:NetworkNode) WITH h ORDER BY h.id SET h._placement_lock = true REMOVE h._placement_lock "
        "RETURN h.id AS id, h.name AS name, h.cpu_capacity AS cpu_capacity, h.memory_capacity AS memory_capacity, "
        "h.cpu_capacity AS available_cpu, h.memory_capacity AS available_memory, h.idle_power_w AS idle_power_w, "
        "h.peak_power_w AS peak_power_w, h.pue AS pue, h.carbon_intensity AS carbon_intensity, "
        "h.unit_cpu_cost AS unit_cpu_cost ORDER BY h.id"
    )]
    links = [Link(**row) for row in tx.run(
        "MATCH (a:NetworkNode)-[l:LINK]->(b:NetworkNode) "
        "RETURN a.id AS source, l.bandwidth AS bandwidth, l.bandwidth AS available_bandwidth, l.latency AS latency, "
        "l.energy_per_mbps_w AS energy_per_mbps_w, l.unit_bw_cost AS unit_bw_cost ORDER BY l.position"
    )]
    return hosts, links


def _subtract_kept(tx, ids, hosts, links):
    """Takes away what the nodes that keep their host reserve there."""
    by_id = {host.id: host for host in hosts}
    for row in tx.run(
        "MATCH (n:ServiceNode)-[m:MAPPED_TO]->(h:NetworkNode) WHERE NOT n.id IN $ids "
        "RETURN h.id AS host, m.cpu AS cpu, m.memory AS memory, m.bandwidth AS bandwidth, m.link AS link "
        "ORDER BY n.placement_order",
        ids=ids,
    ):
        host = by_id[row["host"]]
        host.available_cpu -= row["cpu"]
        host.available_memory -= row["memory"]
        if row["link"] is not None:
            links[row["link"]].available_bandwidth -= row["bandwidth"]


def _save(tx, policy, weights, services, placements, hosts, links):
    tx.run(
        "MATCH (n:ServiceNode)-[m:MAPPED_TO]->() WHERE n.id IN $ids DELETE m", ids=[service.id for service in services]
    ).consume()
    tx.run(
        "UNWIND $rows AS row MATCH (n:ServiceNode {id: row.id}) "
        "SET n.placement_policy = $policy, n.placement_weights = $weights, n.placement_host = row.host "
        "WITH n, row MATCH (h:NetworkNode {id: row.host_id}) "
        "CREATE (n)-[:MAPPED_TO {cpu: row.cpu, memory: row.memory, bandwidth: row.bandwidth, link: row.link}]->(h)",
        policy=policy, weights=weights,
        rows=[{
            "id": service.id, "cpu": service.cpu, "memory": service.memory,
            "bandwidth": service.bandwidth * BANDWIDTH_SAFETY_FACTOR, "link": link,
            "host": host and host.name, "host_id": host and host.id,
        } for service, (host, link) in zip(services, placements, strict=True)],
    ).consume()
    tx.run(
        "UNWIND $hosts AS row MATCH (h:NetworkNode {id: row.id}) "
        "SET h.available_cpu = row.cpu, h.available_memory = row.memory",
        hosts=[{"id": host.id, "cpu": host.available_cpu, "memory": host.available_memory} for host in hosts],
    ).consume()
    tx.run(
        "MATCH (:NetworkNode)-[l:LINK]->(:NetworkNode) SET l.available_bandwidth = $free[l.position]",
        free=[link.available_bandwidth for link in links],
    ).consume()


def _without_host(nodes):
    """All waiting nodes that no host has room for, also those that an earlier switch could not place."""
    return [
        {"node_id": node["id"], "name": node["name"]} for node in nodes
        if node["status"] == "PENDING" and node["cpu"] is not None and node["host"] is None
    ]


def _switch(tx, policy, weights):
    """Returns what the reply to POST /policy says about the nodes."""
    # Lock all nodes like a hot-swap does. Then no worker is in the middle of claiming or finishing one, and those
    # that come next see the new policy. Databases that were never placed lack these keys, hence n[...].
    nodes = [dict(row) for row in tx.run(
        "MATCH (n:ServiceNode) WITH n ORDER BY n.id "
        "SET n._placement_lock = true REMOVE n._placement_lock "
        "RETURN n.id AS id, n.name AS name, n.status AS status, n[$keys[0]] AS cpu, n[$keys[1]] AS memory, "
        "n[$keys[2]] AS bandwidth, n[$keys[3]] AS host, n[$keys[4]] AS policy, n[$keys[5]] AS weights, "
        "EXISTS { (n)-->(:NetworkNode) } AS has_host "
        "ORDER BY n[$keys[6]]",
        keys=["cpu", "memory", "bandwidth", "placement_host", "placement_policy", "placement_weights", "placement_order"],
    )]
    tx.run(
        "MERGE (p:ControlPolicy {id: 'active'}) "
        "SET p.policy = $policy, p.lambda_w = $lambda_w, p.mu_w = $mu_w, "
        "p.eta_w = $eta_w, p.carbon_w = $carbon_w, p.kappa_w = $kappa_w",
        policy=policy, **weights,
    ).consume()
    if not any(node.get("cpu") is not None for node in nodes):
        note = OTHER_HOSTS if any(node.get("has_host") for node in nodes) else NOT_PLACED
        return {"moved": [], "unplaced": [], "note": note}

    weights = list(weights.values())
    # Sending the same policy again moves nothing, although the nodes that ran by now would change the outcome.
    waiting = [
        node for node in nodes
        if node["status"] == "PENDING" and node["cpu"] is not None and (node["policy"], node["weights"]) != (policy, weights)
    ]
    if not waiting:
        return {"moved": [], "unplaced": _without_host(nodes)}
    services = [Service(*(node[key] for key in ("id", "name", "cpu", "memory", "bandwidth"))) for node in waiting]
    hosts, links = _read_hosts(tx)
    _subtract_kept(tx, [service.id for service in services], hosts, links)
    placements = place_services(hosts, links, services, weights)
    _save(tx, policy, weights, services, placements, hosts, links)
    moved = []
    for node, (host, _) in zip(waiting, placements, strict=True):
        old, node["host"] = node["host"], host and host.name
        if node["host"] != old:
            moved.append({"node_id": node["id"], "name": node["name"], "from": old, "to": node["host"]})
    return {"moved": moved, "unplaced": _without_host(nodes)}


def switch_policy(driver, policy, weights):
    """
    Stores the policy and moves the waiting nodes in one transaction. Returns which nodes moved, and which have no
    host now because none had room for them. Those still run, like with --place.
    """
    from neo4j.exceptions import TransientError

    for attempt in range(1, MAX_ATTEMPTS + 1):
        try:
            with driver.session() as session, session.begin_transaction() as tx:
                result = _switch(tx, policy, weights)
                tx.commit()
                return result
        except TransientError:  # Neo4j ends one of two transactions that wait for each other.
            if attempt == MAX_ATTEMPTS:
                raise
            time.sleep(0.05 * attempt)
