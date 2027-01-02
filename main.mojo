from std import sys
from std.collections import List
from std.python import Python, PythonObject
from src.controller.runner import RunOptions, clear_results, explain, run
from src.controller.sweep import ReportField, SweepAxis, run_sweep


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
    print("  --replace                     Start even if another workflow is still running, and stop that one (neo4j)")
    print("  --stop-on-failure             Stop at the first failed node")
    print("  --workers <N>                 Run up to N services at the same time (neo4j), 1 by default")
    print("  --lease-ms <milliseconds>     How long a worker's claim lasts without renewal (neo4j)")
    print("  --reconnect-ms <milliseconds> How long to wait for a database that went away (neo4j)")
    print("\nTrying out settings:")
    print("  --set <parameter>=<value>     Replace the value of a workflow parameter. Can be repeated")
    print("  --explain                     Only say which services would run, and why")
    print("  --no-reuse                    Run every service, also those with a saved result")
    print("  --sweep <parameter>=<a>,<b>   Run once for each value. Repeat it for all combinations")
    print("  --report <node ID>.<field>    A column for the table of a sweep. Can be repeated")
    print("  --csv <file>                  Also write the table of a sweep to a file")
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
    var axes = List[SweepAxis]()
    var report = List[ReportField]()
    var csv_path = String("")

    var idx = 2
    while idx < len(args):
        var option = String(args[idx])
        var value = String(args[idx + 1]) if idx + 1 < len(args) else String("")
        idx += 1
        if option in ("--place", "--stop-on-failure", "--explain", "--no-reuse", "--replace"):
            options.place_topology = options.place_topology or option == "--place"
            options.stop_on_failure = options.stop_on_failure or option == "--stop-on-failure"
            options.use_saved = options.use_saved and option != "--no-reuse"
            options.replace = options.replace or option == "--replace"
            explain_only = explain_only or option == "--explain"
            continue
        if option == "--resume" or (options.resume and not option.startswith("--")):
            raise Error("[Configuration Error] --resume continues the saved Neo4j workflow and cannot be combined with a workflow file.")
        if option not in ("--iterations", "--backend", "--workers", "--lease-ms", "--reconnect-ms", "--set", "--sweep", "--report", "--csv"):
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
        elif option == "--workers":
            try:
                options.workers = Int(py=Python.import_module("builtins").int(value))
            except:
                raise Error("[Configuration Error] --workers requires a number of workers.")
        elif option == "--lease-ms":
            options.lease_ms = _milliseconds(option, value)
        elif option == "--reconnect-ms":
            options.reconnect_ms = _milliseconds(option, value)
        elif option == "--set":
            var parts = PythonObject(value).partition("=")
            if String(parts[0]) == "" or String(parts[1]) == "":
                raise Error("[Configuration Error] --set requires <parameter>=<value>.")
            options.settings[String(parts[0])] = String(parts[2])
        elif option == "--sweep":
            axes.append(SweepAxis(value))
        elif option == "--report":
            report.append(ReportField(value))
        elif value == "" or value.startswith("--"):
            raise Error("[Configuration Error] --csv requires the name of a file.")
        else:
            csv_path = value

    if len(axes) == 0 and (len(report) > 0 or csv_path != ""):
        raise Error("[Configuration Error] --report and --csv need --sweep.")
    if (options.resume or explain_only) and len(axes) > 0:
        raise Error("[Configuration Error] --sweep cannot be combined with --resume or --explain.")
    if options.workers > 1 and len(axes) > 0:
        raise Error("[Configuration Error] --workers cannot be combined with --sweep yet.")
    if options.resume and explain_only:
        raise Error("[Configuration Error] --explain needs a workflow file and cannot be combined with --resume.")

    if clear:
        clear_results(options)
        return
    if explain_only:
        explain(yaml_path, options)
        return
    if len(axes) > 0:
        if not run_sweep(yaml_path, options, axes, report, csv_path):
            raise Error("[Ararat Framework] Workflow run failed for at least one combination of the sweep.")
        return
    if not run(yaml_path, options).succeeded:
        raise Error("[Ararat Framework] Workflow run failed: one or more nodes did not complete.")
