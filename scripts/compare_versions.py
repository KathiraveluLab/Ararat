#!/usr/bin/env python3
"""
Compares two versions of Ararat on this machine: `compare_versions.py 0.0.2 HEAD`.

Most benchmark suites in this directory claim tasks with their own copy of the query, so they cannot show what a change
of the orchestrator costs. This script compiles version_probe.mojo against the sources of both versions and times the
orchestrators themselves, in turns, on the same Neo4j, and counts how often they wait for it. It also checks that the
placement results, which do not depend on the machine, are the same in both versions and in the published result files.

Needs mojo (use `pixi run`) and an empty, disposable Neo4j in NEO4J_URI. It removes everything it puts there, and all
indexes and constraints.
"""

import argparse
from dataclasses import asdict
import json
import os
from pathlib import Path
import platform
import shutil
import statistics
import subprocess
import sys
from tempfile import TemporaryDirectory
import threading
import time
from unittest.mock import patch
import urllib.request

ROOT = Path(__file__).resolve().parents[1]
if __name__ == "__main__":
    sys.path[0] = str(ROOT)
from scripts.paired_comparison import compare, min_rounds  # noqa: E402
from scripts.round_trips import RoundTrips  # noqa: E402

PROBE = Path(__file__).with_name("version_probe.mojo")
# Name in the report, workload of the probe, repeats in one round.
WORKLOADS = [
    ("Load a workflow of 21 tasks", "load", 8),
    ("Step: independent tasks", "independent", 80),
    ("Step: fork and join", "fork_join", 20),
    ("Step: loop", "loop", 80),
    ("Step: with a service process", "service", 8),
    ("Hot-swap of 20 hyperedges", "hot_swap", 30),
    ("Check for cycles", "cycle_check", 100),
    ("Isolate a failed task", "isolate_failure", 40),
    ("In memory: 20 passes, 21 tasks", "memory", 15),
]
WORKERS, WORKER_TASKS = 4, 160
WORKER_WORKLOADS = {
    "workers": f"{WORKERS} workers, time per task",
    "workers_same_slot": f"{WORKERS} workers in one slot, per task",
}
HTTP_REPEATS = 40
# Where the published files keep the results of bench_heuristic.mojo, and what they are called in its output.
PUBLISHED = {
    "benchmark_results.json": {"microbenchmarks.mojo_placement_heuristic": ""},
    "continuum_results.json": {"mojo_continuum": ""},
    "policy_results.json": {
        "eu12_paris_score": "eu12_paris_score", "eu12_london_score": "eu12_london_score",
        "continuum_mean_ms_baseline": "continuum_spillover.fg_final_mean_lat_ms",
        "continuum_policy_comparison": "policy_comparison", "european_carbon": "european_carbon",
        "pareto_sweep": "pareto_sweep",
    },
    "resilience_results.json": {"weight_sensitivity": "weight_sensitivity"},
}


class CompareError(Exception):
    """Something the user has to fix. Shown without a traceback."""


def run(command, **options):
    process = subprocess.run([str(part) for part in command], capture_output=True, text=True, **options)
    if process.returncode:
        raise CompareError(f"{Path(str(command[0])).name} failed: {(process.stderr or process.stdout).strip()[-2000:]}")
    return process.stdout


class Version:
    """The sources of one commit in their own directory, with the programs compiled from them."""

    def __init__(self, ref, directory):
        self.ref = ref
        try:
            self.commit = run(["git", "rev-parse", "--verify", "--quiet", f"{ref}^{{commit}}"], cwd=ROOT).strip()
        except CompareError:
            raise CompareError(f"'{ref}' is not a commit, branch or tag here. For a release, run: git fetch --tags") from None
        self.directory = directory
        directory.mkdir()
        archive = directory.with_suffix(".tar")
        run(["git", "archive", "--output", archive, self.commit], cwd=ROOT)
        run(["tar", "-xf", archive, "-C", directory])
        self.probe = self.build("probe", PROBE)

    def build(self, name, source):
        program = self.directory.with_name(f"{self.directory.name}-{name}")
        try:
            run(["mojo", "build", "-I", self.directory, source, "-o", program], cwd=self.directory)
        except CompareError as error:
            raise CompareError(f"{self.ref} does not compile with {Path(source).name}. {error}") from None
        return program

    def samples(self, workload, repeats, service=""):
        """When each repeat began and ended, in nanoseconds."""
        output = self.directory.with_name("samples")
        run([self.probe, workload, repeats, output, service], cwd=self.directory)
        return [tuple(map(int, line.split())) for line in output.read_text().splitlines()]


class Database:
    """The disposable Neo4j. Refuses to touch one that already holds something."""

    def __init__(self):
        from neo4j import GraphDatabase

        uri = os.environ.setdefault("NEO4J_URI", "bolt://localhost:7687")
        user = os.environ.setdefault("NEO4J_USER", "neo4j")
        if not os.getenv("NEO4J_PASSWORD"):
            raise CompareError("Set NEO4J_PASSWORD, and NEO4J_URI if the database is not at bolt://localhost:7687.")
        self.driver = GraphDatabase.driver(uri, auth=(user, os.environ["NEO4J_PASSWORD"]), notifications_min_severity="OFF")
        try:
            if self.query("MATCH (n) RETURN 1 AS found LIMIT 1"):
                raise CompareError(f"The database at {uri} is not empty. Use a disposable one, because this script deletes everything.")
            self.version = self.query("CALL dbms.components() YIELD versions RETURN versions[0] AS version")[0]["version"]
        except BaseException:
            self.driver.close()
            raise

    def query(self, cypher, **parameters):
        with self.driver.session() as session:
            return session.run(cypher, parameters).data()

    def indexes(self):
        """name -> name of the constraint it belongs to, or None. Without those that every Neo4j database has."""
        rows = self.query("SHOW INDEXES YIELD name, type, owningConstraint")
        return {row["name"]: row["owningConstraint"] for row in rows if row["type"] != "LOOKUP"}

    def reset(self):
        """Also removes all indexes, because those of a newer version would speed up an older one."""
        self.query("MATCH (n) DETACH DELETE n")
        for name, constraint in self.indexes().items():
            self.query(f"DROP CONSTRAINT `{constraint}`" if constraint else f"DROP INDEX `{name}`")

    def close(self):
        try:
            self.reset()
        finally:
            self.driver.close()


def time_workers(version, database, same_slot):
    """
    When several workers began and ended to work on independent tasks. Checks that no task ran twice or got lost. With
    the same slot, all of them try to claim the same task first, like workers started with main.mojo.
    """
    version.samples("prepare", WORKER_TASKS)
    files = [version.directory.with_name(f"worker-{slot}") for slot in range(WORKERS)]
    workers = [
        subprocess.Popen(
            [version.probe, "drain", "0" if same_slot else str(slot), file, f"probe-{slot}"], cwd=version.directory,
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
        ) for slot, file in enumerate(files)
    ]
    try:
        for worker in workers:
            while (line := worker.stdout.readline()) != "READY\n":
                if not line:
                    raise CompareError(f"A worker of {version.ref} ended before it was ready.")
        outputs = [""] * WORKERS

        def finish(slot):
            outputs[slot] = workers[slot].communicate("go\n", timeout=300)[0]

        threads = [threading.Thread(target=finish, args=(slot,)) for slot in range(WORKERS)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        for worker, output in zip(workers, outputs):
            if worker.returncode:
                raise CompareError(f"A worker of {version.ref} failed: {output.strip()[-1500:]}")
    finally:
        for worker in workers:
            if worker.poll() is None:
                worker.kill()
            worker.wait()
    began, ended, completed = zip(*(map(int, file.read_text().split()) for file in files))
    check_records(version, database, sum(completed))
    return min(began), max(ended)


def check_records(version, database, completed):
    record = database.query("MATCH (r:ExecutionRecord) RETURN count(r) AS runs, count(DISTINCT r.node_id) AS tasks")[0]
    if (completed, record["runs"], record["tasks"]) != (WORKER_TASKS,) * 3:
        raise CompareError(
            f"{version.ref} ran {completed} of {WORKER_TASKS} tasks with {WORKERS} workers and left {record['runs']} records "
            f"for {record['tasks']} of them. Each task has to run exactly once."
        )


def serve_and_time(directory, repeats):
    """Runs in its own process, so that it imports the HTTP API of that version. Prints when each request began and ended."""
    sys.path.insert(0, directory)
    from http.server import HTTPServer
    from neo4j import GraphDatabase
    from scripts import northbound_api

    if not Path(northbound_api.__file__).is_relative_to(directory):
        raise CompareError(f"Imported {northbound_api.__file__} instead of the version in {directory}")
    edges = [{"id": i, "label": f"EDGE {i}", "source": i, "destinations": [(i + 1) % 4], "is_blocking": True} for i in range(4)]
    requests = {"GET /topology": None, "GET /provenance": None, "POST /hotswap": json.dumps({"edges": edges}).encode()}
    times = {name: [] for name in requests}
    auth = (os.environ["NEO4J_USER"], os.environ["NEO4J_PASSWORD"])
    with GraphDatabase.driver(os.environ["NEO4J_URI"], auth=auth, notifications_min_severity="OFF") as driver:
        server = HTTPServer(("127.0.0.1", 0), northbound_api.make_handler(driver))
        threading.Thread(target=server.serve_forever, daemon=True).start()
        for _ in range(repeats):
            for name, body in requests.items():
                request = urllib.request.Request(
                    f"http://127.0.0.1:{server.server_address[1]}{name.split()[1]}", data=body,
                    headers={"Content-Type": "application/json"},
                )
                started = time.perf_counter_ns()
                with urllib.request.urlopen(request, timeout=30) as response:
                    response.read()
                times[name].append((started, time.perf_counter_ns()))
        server.shutdown()
    print(json.dumps(times))


def time_http(version):
    version.samples("loop", 40)  # Leaves a workflow with 40 execution records to report on.
    output = run([sys.executable, Path(__file__).resolve(), "--serve", version.directory, HTTP_REPEATS], cwd=version.directory)
    return json.loads(output.strip().splitlines()[-1])


def measure(version, database, workload, repeats, service):
    """name -> when each operation began and ended, and how many tasks it did."""
    database.reset()
    if workload in WORKER_WORKLOADS:
        return {WORKER_WORKLOADS[workload]: ([time_workers(version, database, workload == "workers_same_slot")], WORKER_TASKS)}
    if workload == "http":
        return {name: (spans, 1) for name, spans in time_http(version).items()}
    name = next(name for name, key, _ in WORKLOADS if key == workload)
    return {name: (version.samples(workload, repeats, service), 1)}


def one_round(version, database, workload, repeats, service):
    """The median of each measurement of a workload: name -> milliseconds. A median, because the first few warm up."""
    return {name: statistics.median((ended - began) / 1e6 / tasks for began, ended in spans)
            for name, (spans, tasks) in measure(version, database, workload, repeats, service).items()}


def count_round_trips(version, database, workload, repeats, service):
    """The same, but name -> round trips to Neo4j. The times would be wrong here, because a proxy counts the trips."""
    with RoundTrips(os.environ["NEO4J_URI"]) as trips, patch.dict(os.environ, NEO4J_URI=trips.uri):
        return {name: statistics.median(trips.between(*span) / tasks for span in spans)
                for name, (spans, tasks) in measure(version, database, workload, repeats, service).items()}


def time_versions(base, head, database, rounds, only, progress):
    """
    name -> (times of base, times of head), one entry per round, and name -> (round trips of base, of head). The round
    trips are counted in an extra round at the start, which also warms up the database.
    """
    service = base.directory.with_name("service.py")
    service.write_text("print('done')\n")
    jobs = [(key, repeats) for _, key, repeats in WORKLOADS] + [(key, 0) for key in (*WORKER_WORKLOADS, "http")]
    if only:
        jobs = [job for job in jobs if job[0] in only]
    times, trips = {}, {}
    for number in range(rounds + 1):
        for position, (workload, repeats) in enumerate(jobs):
            progress(f"{f'Round {number} of {rounds}' if number else 'Counting round trips'}: {workload}")
            # Change places every time, so that being second is no advantage.
            order = (0, 1) if (number + position) % 2 == 0 else (1, 0)
            for side in order:
                values = (one_round if number else count_round_trips)((base, head)[side], database, workload, repeats, service)
                for name, value in values.items():
                    if number:
                        times.setdefault(name, ([], []))[side].append(value)
                    else:
                        trips.setdefault(name, [0, 0])[side] = value
    return times, trips


def flatten(value, path=""):
    """path -> number, text or boolean."""
    if isinstance(value, dict):
        items = value.items()
    elif isinstance(value, list):
        items = enumerate(value)
    else:
        return {path: value}
    return {key: leaf for name, item in items for key, leaf in flatten(item, f"{path}.{name}".strip(".")).items()}


def placement_results(version):
    """What bench_heuristic.mojo of that version prints, without its timings: those differ between two runs."""
    program = version.build("placement", version.directory / "scripts" / "bench_heuristic.mojo")
    runs = [flatten(json.loads(run([program], cwd=version.directory).strip().splitlines()[-1])) for _ in range(3)]
    return {path: value for path, value in runs[0].items() if all(other.get(path) == value for other in runs[1:])}


def published_results(directory):
    """The same results in the files that the figures are drawn from: file -> path in the output -> value."""
    found = {}
    for name, sections in PUBLISHED.items():
        file = Path(directory) / "scripts" / name
        if not file.is_file():
            continue
        values = flatten(json.loads(file.read_text(encoding="utf-8")))
        found[name] = {
            (target + path[len(section):]).strip("."): value for section, target in sections.items()
            for path, value in values.items() if path == section or path.startswith(section + ".")
        }
    return found


def is_equal(a, b):
    """Numbers may differ in the last digits, where the order of additions matters."""
    if all(isinstance(value, (int, float)) and not isinstance(value, bool) for value in (a, b)):
        return abs(a - b) <= 1e-9 * max(abs(a), abs(b), 1)
    return a == b


def differences(expected, actual):
    """Lines for the values that both have but that are not equal, and how many both have."""
    common = [path for path in expected if path in actual]
    return [f"{path}: {expected[path]} -> {actual[path]}" for path in common if not is_equal(expected[path], actual[path])], len(common)


def check_results(base, head):
    """title -> (differences, values compared)"""
    old, new = placement_results(base), placement_results(head)
    checks = {f"{base.ref} and {head.ref}": differences(old, new)}
    for name, values in published_results(head.directory).items():
        checks[f"{name} and {head.ref}"] = differences(values, new)
    return checks


def format_table(rows):
    """Lines with the first and the sixth column on the left, and the others on the right."""
    widths = [max(map(len, column)) for column in zip(*rows)]
    return ["  ".join(
        cell.ljust(width) if i in (0, 5) else cell.rjust(width) for i, (cell, width) in enumerate(zip(row, widths))
    ).rstrip() for row in rows]


def format_report(report):
    base, head = report["base"], report["head"]
    lines = [f"Base: {base['ref']} ({base['commit'][:12]})", f"Head: {head['ref']} ({head['commit'][:12]})", ""]
    if report["times"]:
        rows = [("Median time", "base ms", "head ms", "change", "99% interval", "")]
        for name, row in report["times"].items():
            change, low, high = (f"{(row[key] - 1) * 100:+.0f}%" for key in ("ratio", "low", "high"))
            rows.append((name, f"{row['base']:.3f}", f"{row['head']:.3f}", change, f"{low} to {high}", row["verdict"]))
        lines += format_table(rows)
        lines += ["", f"{report['rounds']} rounds, in turns. 'same' means that a change of more than "
                      f"{report['margin']:.0%} can be ruled out."]
        if any(row["verdict"] == "unclear" for row in report["times"].values()):
            lines.append("'unclear' means that these rounds cannot tell. Use more with --rounds.")
        lines.append("")
    trips = {name: row for name, row in report["round_trips"].items() if any(row.values())}  # Not those without Neo4j.
    if trips:
        rows = [("Round trips to Neo4j", "base", "head")]
        lines += format_table(rows + [(name, f"{row['base']:.3g}", f"{row['head']:.3g}") for name, row in trips.items()]) + [""]
    for title, check in report["results"].items():
        state = f"{len(check['different'])} of {check['compared']} differ" if check["different"] else f"all {check['compared']} equal"
        lines.append(f"Placement results in {title}: {state}")
        lines += [f"   {line}" for line in check["different"][:10]]
        if len(check["different"]) > 10:
            lines.append(f"   ... and {len(check['different']) - 10} more")
    return "\n".join(lines).rstrip() + "\n"


def build_report(base, head, times, trips, checks, rounds, margin, neo4j_version):
    return {
        "base": {"ref": base.ref, "commit": base.commit}, "head": {"ref": head.ref, "commit": head.commit},
        "environment": {
            "system": platform.platform(), "cpus": os.cpu_count(), "python": platform.python_version(),
            "mojo": run(["mojo", "--version"]).strip(), "neo4j": neo4j_version,
        },
        "rounds": rounds, "margin": margin,
        "times": {name: {**asdict(compare(*pair, margin)), "samples": {"base": pair[0], "head": pair[1]}}
                  for name, pair in times.items()},
        "round_trips": {name: {"base": pair[0], "head": pair[1]} for name, pair in trips.items()},
        "results": {title: {"compared": count, "different": lines} for title, (lines, count) in checks.items()},
    }


def parse_arguments(argv):
    names = [key for _, key, _ in WORKLOADS] + [*WORKER_WORKLOADS, "http"]
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("base", help="commit, branch or tag to compare with, such as 0.0.2")
    parser.add_argument("head", nargs="?", default="HEAD", help="the other one (default: HEAD)")
    parser.add_argument("--rounds", type=int, default=15, help="how often to measure each version (default: 15)")
    parser.add_argument("--margin", type=float, default=0.1, help="the change that does not matter (default: 0.1 for 10%%)")
    parser.add_argument("--only", action="append", choices=names, help="measure only this. Can be repeated")
    parser.add_argument("--results-only", action="store_true", help="skip the timings. Needs no database")
    parser.add_argument("--json", metavar="FILE", help="also write everything, with all samples, to a file")
    parser.add_argument("--fail-on-slower", action="store_true", help="exit with 1 also if something is slower")
    arguments = parser.parse_args(argv)
    if arguments.rounds < min_rounds():
        parser.error(f"--rounds must be at least {min_rounds()}: fewer cannot support a 99% interval")
    if not 0 < arguments.margin < 10:
        parser.error("--margin must be between 0 and 10")
    return arguments


def main(argv=None):
    argv = sys.argv[1:] if argv is None else argv
    if argv[:1] == ["--serve"]:
        serve_and_time(argv[1], int(argv[2]))
        return 0
    arguments = parse_arguments(argv)

    def progress(text):
        print(f"[Compare] {text}", file=sys.stderr, flush=True)

    database = None
    try:
        if shutil.which("mojo") is None:
            raise CompareError("mojo was not found. Start this script with: pixi run python scripts/compare_versions.py")
        if not arguments.results_only:
            database = Database()
        with TemporaryDirectory(prefix="ararat-compare-") as scratch:
            versions = []
            for side, ref in (("base", arguments.base), ("head", arguments.head)):
                progress(f"Compiling {ref}")
                versions.append(Version(ref, Path(scratch).resolve() / side))
            progress("Checking the placement results")
            checks = check_results(*versions)
            times, trips = {}, {}
            if database:
                times, trips = time_versions(*versions, database, arguments.rounds, arguments.only, progress)
        report = build_report(
            *versions, times, trips, checks, arguments.rounds, arguments.margin, database.version if database else None)
    except CompareError as error:
        print(f"Error: {error}", file=sys.stderr)
        return 2
    finally:
        if database:
            database.close()
    print(format_report(report), end="")
    if arguments.json:
        Path(arguments.json).write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    differs = any(check["different"] for check in report["results"].values())
    slower = any(row["verdict"] == "slower" for row in report["times"].values())
    return int(differs or (arguments.fail_on_slower and slower))


if __name__ == "__main__":
    sys.exit(main())
