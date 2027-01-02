from std import sys
from std.collections import List
from std.python import Python, PythonObject
from src.controller.placement_store import place_nodes
from src.core.link import Link
from src.core.node import Node
from src.core.service import Service
from src.optimization.placement import place_services
from src.optimization.policy_weights import PolicyWeights


def number(value: PythonObject) raises -> Float64:
    return Float64(py=value)


def read_weights(value: PythonObject) raises -> PolicyWeights:
    """A policy by its name, or five weights."""
    if Bool(Python.import_module("builtins").isinstance(value, Python.import_module("builtins").str)):
        return PolicyWeights.of(String(value))
    return PolicyWeights(number(value[0]), number(value[1]), number(value[2]), number(value[3]), number(value[4]))


def choose(problem: PythonObject) raises -> PythonObject:
    """Returns the host and link of each service, and what is left on the hosts and links."""
    var hosts = List[Node]()
    for h in problem["hosts"]:
        var host = Node(
            Int(py=h["id"]), String(h["name"]), number(h["cpu_capacity"]), number(h["memory_capacity"]),
            number(h["idle_power_w"]), number(h["peak_power_w"]), number(h["pue"]), number(h["carbon_intensity"]),
            number(h["unit_cpu_cost"]),
        )
        host.available_cpu = number(h["available_cpu"])
        host.available_memory = number(h["available_memory"])
        hosts.append(host^)
    var links = List[Link]()
    for l in problem["links"]:
        var link = Link(
            Int(py=l["source"]), 0, number(l["bandwidth"]), number(l["latency"]), number(l["energy_per_mbps_w"]),
            number(l["unit_bw_cost"]),
        )
        link.available_bandwidth = number(l["available_bandwidth"])
        links.append(link^)
    var services = List[Service]()
    for s in problem["services"]:
        services.append(Service(Int(py=s["id"]), String(s["name"]), number(s["cpu"]), number(s["memory"]), number(s["bandwidth"])))

    var placements = place_services(hosts, links, services, read_weights(problem["weights"]))
    var result = Python.list()
    for i in range(len(placements)):
        result.append(Python.list(placements[i].host_id, placements[i].link))
    for i in range(len(hosts)):
        result.append(Python.list(hosts[i].available_cpu, hosts[i].available_memory))
    for i in range(len(links)):
        result.append(links[i].available_bandwidth)
    return result


def switch(uri: String, user: String, password: String, steps: PythonObject) raises -> PythonObject:
    """Runs the statements of each step in one transaction, places the waiting nodes, and returns the graph after it."""
    var builtins = Python.import_module("builtins")
    var neo4j = Python.import_module("neo4j")
    var driver = neo4j.GraphDatabase.driver(uri, auth=Python.tuple(user, password))
    var session = driver.session()
    var results = Python.list()
    for step in steps:
        var tx = session.begin_transaction()
        for statement in step["statements"]:
            tx.run(statement).consume()
        _ = place_nodes(tx)
        tx.commit()
        results.append(builtins.list(session.run(step["show"])).__getitem__(0).data())
    session.close()
    driver.close()
    return results


def main() raises:
    """`choose <file>` places the services of each problem in the file. `switch <file> <uri> <user> <password>` see above."""
    var args = sys.argv()
    var json = Python.import_module("json")
    var file = Python.import_module("builtins").open(String(args[2]))
    var problems = json.load(file)
    file.close()
    var results = Python.list()
    if args[1] == "choose":
        for problem in problems:
            results.append(choose(problem))
    else:
        results = switch(String(args[3]), String(args[4]), String(args[5]), problems)
    print("RESULT " + String(json.dumps(results)))
