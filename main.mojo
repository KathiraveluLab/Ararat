from std import sys
from std.python import Python, PythonObject
from src.controller.runner import RunOptions, clear_results, explain, run


def _milliseconds(option: String, value: String) raises -> Int:
    try:
        return Int(py=Python.import_module("builtins").int(value))
    except:
        raise Error("[Configuration Error] " + option + " requires an integer number of milliseconds.")


def _print_usage():
    print("====================================================")
    print(" Ararat Software-Defined Workflow Framework")
    print("====================================================")
    print("Usage:")
    print("  pixi run mojo main.mojo <workflow_yaml_path> [options]     Run a workflow")
    print("  pixi run mojo main.mojo --resume [options]                 Continue the workflow saved in Neo4j")
    print("  pixi run mojo main.mojo --clear-results [--backend <name>]  Remove all saved results")
    print("\nOptions of a run:")
    print("  --iterations <N>              Iterations (memory) or service executions (neo4j), 5 by default")
    print("  --backend memory|neo4j        Where the state of the run is kept")
    print("  --place                       Place the services on the bundled topology (neo4j)")
    print("  --stop-on-failure             Stop at the first failed node")
    print("  --lease-ms <milliseconds>     How long a worker's claim lasts without renewal (neo4j)")
    print("  --reconnect-ms <milliseconds> How long to wait for a database that went away (neo4j)")
    print("\nTrying out settings:")
    print("  --set <parameter>=<value>     Replace the value of a workflow parameter. Can be repeated")
    print("  --explain                     Only say which services would run, and why")
    print("  --no-reuse                    Run every service, also those with a saved result")
    print("\nExample:")
    print("  pixi run mojo main.mojo workflows/neuromodulation.yaml --iterations 5 --backend neo4j --place")
    print("====================================================")


def main() raises:
    var args = sys.argv()
    if len(args) < 2:
        _print_usage()
        return

    var yaml_path = String(args[1])
    var clear = yaml_path == "--clear-results"
    var options = RunOptions()
    options.resume = yaml_path == "--resume"
    if options.resume:
        options.backend = "neo4j"
    var explain_only = False

    var idx = 2
    while idx < len(args):
        var option = String(args[idx])
        var value = String(args[idx + 1]) if idx + 1 < len(args) else String("")
        idx += 1
        if option in ("--place", "--stop-on-failure", "--explain", "--no-reuse"):
            options.place_topology = options.place_topology or option == "--place"
            options.stop_on_failure = options.stop_on_failure or option == "--stop-on-failure"
            options.use_saved = options.use_saved and option != "--no-reuse"
            explain_only = explain_only or option == "--explain"
            continue
        if option == "--resume" or (options.resume and not option.startswith("--")):
            raise Error("[Configuration Error] --resume continues the saved Neo4j workflow and cannot be combined with a workflow file.")
        if option not in ("--iterations", "--backend", "--lease-ms", "--reconnect-ms", "--set"):
            raise Error("[Configuration Error] Unknown option '" + option + "'. Run main.mojo without arguments to list them.")
        idx += 1
        if option == "--iterations":
            if value == "" or value.startswith("--"):
                raise Error("[Configuration Error] --iterations requires a number of iterations.")
            try:
                options.iterations = atol(value)
            except:
                if options.resume:
                    raise Error("[Configuration Error] --iterations requires a number of iterations.")
                print("[Warning] Invalid iteration count format. Defaulting to 5.")
        elif option == "--backend":
            if value == "":
                raise Error("[Configuration Error] Backend must be 'memory' or 'neo4j'.")
            options.backend = value
        elif option == "--lease-ms":
            options.lease_ms = _milliseconds(option, value)
        elif option == "--reconnect-ms":
            options.reconnect_ms = _milliseconds(option, value)
        elif option == "--set":
            var parts = PythonObject(value).partition("=")
            if String(parts[0]) == "" or String(parts[1]) == "":
                raise Error("[Configuration Error] --set requires <parameter>=<value>.")
            options.settings[String(parts[0])] = String(parts[2])

    if options.resume and explain_only:
        raise Error("[Configuration Error] --explain needs a workflow file and cannot be combined with --resume.")

    if clear:
        clear_results(options)
        return
    if explain_only:
        explain(yaml_path, options)
        return
    if not run(yaml_path, options).succeeded:
        raise Error("[Ararat Framework] Workflow run failed: one or more nodes did not complete.")
