# Ararat User Guide

This guide details how to create and manage custom Directed Hypergraph (DHG) topologies in Ararat through declarative **YAML** definitions, programmatic **Mojo** APIs, and the **Neo4j** control plane.

## 1. YAML-Driven Automation (Recommended)

`WorkflowParser` reads a YAML workflow file, validates schema structure, unique IDs, supported platforms, and image name safety, and instantiates `WorkflowNode` and `Hyperedge` objects.

### Step 1: Defining the YAML Schema
Create a `.yaml` file in `workflows/` specifying `workflow_name`, `nodes`, and `edges`:

```yaml
workflow_name: Closed-Loop Neuromodulation
placement_policy: LATENCY_FIRST  # optional: LATENCY_FIRST | ENERGY_AWARE | CARBON_AWARE | COST_AWARE | BALANCED_GREEN
nodes:
  - id: 0
    name: Plant Model (PM)
    platform: docker
    image: kathiravelulab/neuromod-pm:latest
  - id: 1
    name: Feature Extractor
    platform: local
    image: scripts/feature_extractor.py
  - id: 2
    name: Controller (CTL)
    platform: local
    image: scripts/bayesian_optimizer.py
  - id: 3
    name: Stimulator Agent
    platform: local
    image: scripts/stimulator.py
edges:
  - id: 1
    label: NEURAL_RECORDING
    source: 0
    destinations:
      - 1
    is_blocking: 1
  - id: 2
    label: BIOMARKERS
    source: 1
    destinations:
      - 2
    is_blocking: 1
  - id: 3
    label: STIMULATION_COMMAND
    source: 2
    destinations:
      - 3
    is_blocking: 1
  - id: 4
    label: FEEDBACK_LOOP
    source: 3
    destinations:
      - 0
    is_blocking: 1
```

- `platform`: Target runtime (`local`, `docker`, or `singularity`).
- `join_mode` (optional): `ALL` (default strict AND-join across all incoming hyperedges) or `ANY` (disjunctive OR-of-AND cohort trigger firing as soon as any incoming multi-source hyperedge activates).
- `retry_on_worker_loss` (optional): Set to `true` only when the node can safely run twice. The Neo4j backend may replay it once after a lost worker. The default is `false`.
- `timeout_seconds`, `max_attempts` and `retry_delay_seconds` (optional): Limit how long the service may run and how often it is tried. See [Timeouts and retries](#timeouts-and-retries).
- `cpu`, `memory` (MB) and `bandwidth` (Mbps) (optional): What the node needs from its host when it is placed with `--place`. The defaults are `15`, `128` and `100`. See [Placing services on hosts](#placing-services-on-hosts).
- `json_io`, `json_input` and `json_fields` (optional): Let the node read and write JSON. See [Passing data between services](#passing-data-between-services).
- `arguments` (optional): A list of command line arguments for the service. See [Parameters and arguments](#parameters-and-arguments).
- `reuse` (optional): Take an earlier result while the code, the settings and the input are the same. See [Reusing results that are still valid](#reusing-results-that-are-still-valid).
- `sources` / `source`: Use `source: <int>` for 1-to-many forward hyperedges or `sources: [<int>, ...]` for general many-to-many hyperedges requiring every tail node in `sources` to complete before activating all `destinations`.
- `is_blocking` (optional) accepts `true` or `1` for a synchronous edge (`CONFIRMED` ACK semantics) and `false` or `0` for an asynchronous thin edge (`ASYNC_EMITTED`). Omission defaults to synchronous.
- `is_feedback` (optional): `true` marks the edge that closes a loop (it is an error if the edge is not in a loop), `false` means another edge in the loop is used instead. When omitted, loop-closing edges are detected from the graph.
- `until` and `max_rounds` (optional, on the edge that closes a loop): End the loop when it has reached its goal, or after a number of rounds. See [Ending a loop](#ending-a-loop).
- `parameters` (optional): Named values that `--set` and `--sweep` can replace. See [Parameters and arguments](#parameters-and-arguments).
- `placement_policy` (optional): Selects `LATENCY_FIRST` (default), `ENERGY_AWARE`, `CARBON_AWARE`, `COST_AWARE`, or `BALANCED_GREEN`.

Node and hyperedge entries must be mappings. Use text for names, labels, platforms, images, and join modes. IDs and endpoints must fit in the signed 64-bit integer range. Existing quoted integers such as `"7"` are accepted and refer to the same ID as `7`. Each source list and destination list must contain distinct node IDs.

An edge-only hot-swap file can omit `nodes`. In that case, Neo4j checks the endpoints against the running graph before replacing any edges. If the file includes `nodes`, each entry must declare a unique ID, and the parser checks the endpoints against those declarations as well.

To execute any custom `.yaml` file directly from the command line without writing Mojo code:

```bash
export NEO4J_PASSWORD=araratbench
pixi run mojo main.mojo workflows/<your_workflow>.yaml --iterations 4 --backend neo4j
```

### Step 2: Instantiation in Mojo (In-Memory or Neo4j)
Use `WorkflowParser.load_from_yaml` (which returns a 2-tuple indexed by `[0]` and `[1]`):

```mojo
from src.infra.parser import WorkflowParser
from src.controller.sdn import AraratOrchestrator

def run_local() raises:
    var parser = WorkflowParser()
    var workflow_data = parser.load_from_yaml("workflows/neuromodulation.yaml")

    var orchestrator = AraratOrchestrator()
    orchestrator.initialize_workflow(workflow_data[0], workflow_data[1])
    orchestrator.run_simulation(10)
```

To execute directly against Neo4j and perform runtime hot-swapping:

```mojo
from src.controller.neo4j_orchestrator import Neo4jOrchestrator

def run_neo4j() raises:
    var neo = Neo4jOrchestrator("bolt://localhost:7687", "neo4j", "araratbench")
    neo.initialize_workflow_from_yaml("workflows/neuromodulation.yaml")
    for i in range(4):
        _ = neo.run_orchestration_loop("worker-0", i)
    neo.hot_swap_from_yaml("workflows/dynamic_update.yaml")
    neo.close()
```

Call `close()` when the program is done. It frees the database for [the next workflow](#starting-a-workflow-while-another-one-runs).

### Placing services on hosts

With `--place`, the Neo4j backend also assigns each node to a host of the European Core topology, following `placement_policy`:

```yaml
nodes:
  - id: 0
    name: Filter
    cpu: 30         # a host has 100
    memory: 384     # MB, a host has 1024
    bandwidth: 150  # Mbps, a link has 10000
```

```bash
pixi run mojo main.mojo workflows/carbon_aware_eo.yaml --backend neo4j --place
```

Nodes are placed in the order they are listed, and each one sees what the earlier ones left. A host fits if it has the CPU and memory free, and the bandwidth plus a 10% margin on one outgoing link. If no host fits, a `[Placement Warning]` names the node. It gets no host, but it still runs.

Neo4j keeps what each node reserved on its `:MAPPED_TO` relationship, and what is left on `:NetworkNode` (`available_cpu`, `available_memory`) and `:LINK` (`available_bandwidth`). To see the placement:

```cypher
MATCH (s:ServiceNode)-[m:MAPPED_TO]->(h:NetworkNode)
RETURN s.name, h.name, m.cpu, m.memory, m.bandwidth, h.available_cpu, h.available_memory
```

Placement is a model of the network: it does not move the service to another machine, or limit what its process uses.

### Passing data between services

By default a hyperedge only says *when* a service may run. With `json_io: true` on both ends, it also carries the output of its sources to its destinations:

```yaml
nodes:
  - id: 0
    name: Feature Extractor
    platform: local
    image: scripts/feature_extractor.py
    json_io: true
    json_fields: {gamma_band_power: number}
  - id: 1
    name: Controller (CTL)
    platform: local
    image: scripts/bayesian_optimizer.py
    json_io: true
edges:
  - {id: 1, label: BIOMARKERS, source: 0, destinations: [1]}
```

Ararat then starts the service with two more arguments:

| Argument | Meaning |
| --- | --- |
| `--json-in <file>` | The input. It is left out if there is none, for example for a node without producers. |
| `--json-out <file>` | Where the service must write its output before it exits. |

A service in any language can take part. In Python the smallest one is:

```python
import argparse, json

parser = argparse.ArgumentParser()
parser.add_argument("--json-in")
parser.add_argument("--json-out", required=True)
args = parser.parse_args()

data = json.load(open(args.json_in)) if args.json_in else {}
json.dump({"total": sum(data.get("values", []))}, open(args.json_out, "w"))
```

#### What a service receives

| Producers of the node | Content of `--json-in` |
| --- | --- |
| None, or none has delivered yet | `json_input` if the node sets it, otherwise the argument is left out |
| One | Exactly the bytes that the producer wrote |
| Several | An object with one entry per producer, under its node ID: `{"1": ..., "2": ...}` |

- A producer is a source of an incoming hyperedge that also sets `json_io`. Other sources still decide when the node runs, but bring no data.
- When a workflow is loaded, Ararat prints which nodes read from which, and warns about a `json_io` node that has sources but none that writes JSON.
- The shape depends on the workflow, not on who has finished. With `join_mode: ANY`, the entries of a cohort that has not delivered are missing, but the others stay under their node ID.
- A feedback hyperedge brings the latest output of its source, which is normally that of the previous round. A node that is its own source can keep state this way.
- After a hot-swap, a node receives the outputs of its new sources, including those that finished before the swap.

#### Node settings

| Setting | Meaning |
| --- | --- |
| `json_io` | `true` to exchange JSON. The node needs a `platform` and an `image`. The default is `false`. |
| `json_input` | A mapping the service reads until a producer has delivered. Use it to configure a node without producers, or for the first round of a loop. |
| `json_fields` | The fields the output must have, with their types: `number`, `string`, `boolean`, `array` or `object`. More fields are allowed. |

#### When an output is not usable

The attempt counts as failed, and is retried like any other failure, if the service exits with 0 but

- wrote no file, or something that is not a regular file
- wrote invalid JSON or JSON that is not UTF-8. `NaN` and `Infinity` are not valid JSON
- wrote more than 1 MiB. Store larger data elsewhere and pass on its location and digest
- left out one of its `json_fields`, or gave it another type

The launcher prints the reason. On Neo4j the execution record has `failure_reason: invalid_json`, and its `failure_detail` says what was wrong. Each attempt starts with the original input and without the files of the one before.

#### Containers

Docker and Singularity/Apptainer containers find the files in `/ararat-data`, which Ararat mounts for the run. The arguments go to the image's entry point. An image that only defines `CMD` loses its command when it gets arguments, so use `ENTRYPOINT`. If you built `kathiravelulab/neuromod-pm:latest` before it had an entry point, build it again before you set `json_io` on it:

```bash
docker build -t kathiravelulab/neuromod-pm:latest scripts/neuromod-pm/
```

The files are created in the temporary directory (`TMPDIR`), which the Docker daemon must be able to mount. They are deleted after the run.

#### On the Neo4j backend

A node's latest output is stored as `json_output` on its `:ServiceNode`, together with the status that activates its hyperedges, in one transaction. Workers therefore do not have to share a file system, `--resume` continues with the data of the earlier run, and a replay after a lost worker reads the same input again. Outputs are readable by anyone who can read the database, so do not pass secrets on.

`GET /data/<node ID>` returns the latest output of a node, byte for byte:

```bash
curl -H "Authorization: Bearer $ARARAT_API_TOKEN" http://localhost:8080/data/5
```

Unlike the other `GET` routes it asks for the Bearer token if one is set.

`GET /topology` says for each node whether it sets `json_io`.

#### Tracing a result back

Each execution record has the size and SHA-256 digest of its JSON output, and a `:USED` relationship to every execution whose output it read. `GET /provenance` exports these as the `object` and `result` of each action. `scripts/trace_data.py` follows them from a node back to the start:

```console
$ python3 scripts/trace_data.py --node 5 --depth 3 --verify
Radiometric Calibration (node 5, run 2): 143 bytes, sha256 7c967c4e8235
<- Multi-Band Fusion Join (node 4, run 2): 189 bytes, sha256 25e0cdd9ea89
   <- Cloud Masking Branch (node 1, run 2): 5581 bytes, sha256 9fd1b398fbb7
      <- Satellite Tile Ingest (node 0, run 2): 43839 bytes, sha256 73cfe89e39a2 [older inputs left out, raise --depth above 3]
   ...
Node 5: stored output matches Radiometric Calibration (node 5, run 2)
```

| Option | Effect |
| --- | --- |
| `--run <n>` | Start from the n-th execution of the node instead of the newest. |
| `--depth <n>` | How many steps to go back. The default is 12. |
| `--format json` or `dot` | Print the lineage for a program or for Graphviz. |
| `--verify` | Compare the stored outputs with their records. The exit code is 1 if one differs. |

### Seeing the loops of a workflow

When a workflow is loaded into Neo4j, the log has one line for each loop, however long it is:

```text
   [Cycle Warning] Loop of 3 nodes: Sense (ID: 0), Decide (ID: 1), Act (ID: 2). Closed by ACT_TO_SENSE
```

Loops that share a node, such as a loop inside another one, are listed together, with every hyperedge that closes one of them. A loop is not an error. If you did not expect one, check the hyperedges between these nodes. For a large loop only the first 12 nodes are named.

In your own Mojo code, `check_cycles()` prints the same for the saved workflow and returns whether there is a loop. `find_loops` in `src/core/loops.mojo` returns the nodes of each loop, and needs no database.

### Ending a loop

Without further settings a loop goes on until `--iterations` is used up. Set a goal on the hyperedge that closes it, and the loop ends by itself:

```yaml
nodes:
  - id: 0
    name: Solver
    platform: local
    image: scripts/solver.py
    json_io: true
    json_fields: {residual: number}
  - {id: 1, name: Report, platform: local, image: scripts/report.py, json_io: true}
edges:
  - id: 1
    label: REFINE
    source: 0
    destinations: [0]
    until: {field: residual, at_most: 0.001}
    max_rounds: 50
  - {id: 2, label: RESULT, source: 0, destinations: [1]}
```

A round is over when all sources of the feedback hyperedge have completed. Ararat then looks at the JSON output of the source:

| Key of `until` | Meaning |
| --- | --- |
| `field` | The output field to check. The node must declare it in `json_fields`, so that every output has it. |
| `at_least`, `at_most` | Limits for a number. Give both for a range. |
| `settles_within` | The largest change of a number since the round before. The loop ends once the field has settled, whatever its value is. Can be combined with `at_least` and `at_most`. |
| `equals` | The value to wait for: a number, a string or a boolean. |
| `node` | Which source to check. Needed only if the hyperedge has several. |

`max_rounds` ends the loop after that many rounds, whether or not it has reached its goal. Use it with `until` as a safety limit, or by itself for a fixed number of rounds. A goal that could never be checked, such as one for a field that is not declared, is rejected when the workflow is loaded.

The summary says how each loop ended:

```
 WORKFLOW COMPLETED SUCCESSFULLY
   -> Loop REFINE: 7 round(s), reached its goal with residual = 0.0008
```

A loop that stops at `max_rounds` without reaching its goal is not an error, but the summary says so. `--iterations` still applies, so set it high enough. If it is used up first, the title is `WORKFLOW NOT FINISHED`.

With `--backend neo4j`:

- Nodes after the loop run once the loop has ended, with the output of its last round.
- A loop inside another one starts counting again in each round of the outer loop.
- The count is stored on the hyperedge, so `--resume` and further workers continue it. A hot-swap keeps it if the hyperedge keeps its ID.
- A loop that has ended does not start again. Load the workflow again to run it once more.

With `--backend memory` every iteration runs the whole workflow, including the nodes after the loop. The run ends after the first iteration in which every loop has reached its goal or limit. A loop without either never ends, so then `--iterations` decides.

### Parameters and arguments

`arguments` are passed to the service on its command line. A value that you want to try out goes under `parameters` at the top level, and `${name}` stands for it in the `arguments` and in the `json_input` of any node:

```yaml
workflow_name: Cloud Threshold Study
parameters:
  min_cloud_blue: 0.12
nodes:
  - id: 1
    name: Cloud Masking Branch
    platform: local
    image: scripts/eo_agents/cloud_mask.py
    arguments: [--min-blue, "${min_cloud_blue}"]
    json_io: true
```

`--set` replaces a value for one run, without touching the file. Repeat it for several parameters:

```bash
pixi run mojo main.mojo workflows/cloud_threshold_sweep.yaml --iterations 1 --set min_cloud_blue=0.2
```

- A parameter is a number, a string or a boolean. `--set` has to give a value of the same type.
- Inside a longer text, as in `"--level=${level}"`, the value is inserted. A `json_input` value that is only `"${level}"` keeps its type, so a number arrives as a number.
- Each entry of `arguments` reaches the service as one argument, with its spaces and quotes. No shell reads it.
- A name that is not declared and a parameter that no node uses are errors, so a typing mistake cannot go unnoticed. In a file without `parameters`, a `${...}` in a `json_input` stays as it is.
- Do not put secrets there. The execution records and the provenance exports hold the arguments and parameters.

### Reusing results that are still valid

After a small change, most services of a workflow would compute the same thing again. With `reuse: true`, a node takes the result of an earlier execution as long as nothing it depends on has changed. This works on both backends:

```yaml
nodes:
  - {id: 0, name: Ingest, platform: local, image: scripts/ingest.py, json_io: true, reuse: true}
  - id: 1
    name: Classify
    platform: local
    image: scripts/classify.py
    json_io: true
    reuse: {files: [data/model.bin, data/classes.csv]}
```

The node needs `json_io: true`, because its JSON output is what gets reused. Ararat compares:

| | What has to be the same |
| --- | --- |
| Input | The exact JSON text the node reads, with its `json_input`. |
| Settings | `platform`, `image`, `arguments` and `json_fields`. |
| Code of a `local` service | The script, the modules it imports from its own folder or a folder above it, and the Python version. |
| Code of a container | The ID of the Docker image, so a tag that was built again counts as a change. For Singularity, the image file. |
| Files | Everything listed under `files`. Name each file that the service opens by itself. |

A node whose input is the same again does not run, even if a service before it did. In this way a change that makes no difference stops there.

**What Ararat cannot see** is up to you. Do not set `reuse` for a service whose result also depends on the time, on random numbers without a fixed seed, on the network, on environment variables, or on files that are not listed. Leave it out as well if the service is there for its effect, such as sending an alert or delivering a pulse. Installed packages are not compared either, so run once with `--no-reuse` after you have updated them.

Some results are never saved: those of a failed service, and those of a service whose script or files changed while it ran. A Docker image that has to be pulled first is not known in advance, so its first result is not saved. If a saved result is damaged or cannot be read, the service simply runs again.

#### Finding out what would run

`--explain` says what a run would do, without starting anything:

```
$ pixi run mojo main.mojo workflows/cloud_threshold_sweep.yaml --set min_cloud_blue=0.2 --explain
What a run would do:
   reuse  Node 0 (Satellite Tile Ingest): the result of 2026-12-30 20:21:45 UTC
   run    Node 1 (Cloud Masking Branch): arguments changed from '--min-blue 0.12' to '--min-blue 0.2'
   reuse  Node 2 (Spectral NDVI Branch): the result of 2026-12-30 20:21:46 UTC
   maybe  Node 3 (Multi-Band Fusion Join): only if node(s) 1 write the same output as before
   2 reused, 1 run, 1 depend on the output of others
```

The reason names what differs from the most similar saved result. For a loop, the plan covers the first round.

#### Where results are kept

| Backend | Place |
| --- | --- |
| `memory` | One file per result in `.ararat/results`, or in the directory named by `ARARAT_RESULTS_DIR`. |
| `neo4j` | One `:SavedResult` node per result. All workers share them, and loading another workflow keeps them. |

Each backend keeps the 500 results that were used last. `--no-reuse` runs every service of one run and saves the new results. `--clear-results` removes all of them:

```bash
pixi run mojo main.mojo --clear-results --backend neo4j
```

Whoever can write to that directory or database decides what a run takes as a result, so share it only with people you trust to run the workflow for you.

A reused result still gets an execution record on Neo4j, and its `reused_from` names the execution that computed it. See [What an execution record holds](#what-an-execution-record-holds).

### Comparing settings with a sweep

`--sweep` runs a workflow once for each value of a parameter. With several `--sweep` options it runs every combination, up to 1000, and prints one table at the end:

```
$ pixi run mojo main.mojo workflows/cloud_threshold_sweep.yaml --iterations 1 \
    --sweep min_cloud_blue=0.12,0.2,0.3 --sweep healthy_ndvi=0.4,0.6
[Sweep] 6 runs of workflows/cloud_threshold_sweep.yaml
  min_cloud_blue  healthy_ndvi  3.clear_sky_ratio  3.mean_ndvi  3.vegetation_health_idx  reused  result
  --------------  ------------  -----------------  -----------  -----------------------  ------  ------
  0.12            0.4           0.8481             0.5597       1.0                      3 of 4  ok
  0.12            0.6           0.8481             0.5597       0.1451                   3 of 4  ok
  0.2             0.4           0.8481             0.5597       1.0                      3 of 4  ok
  0.2             0.6           0.8481             0.5597       0.1451                   4 of 4  ok
  0.3             0.4           0.8611             0.5539       0.985                    2 of 4  ok
  0.3             0.6           0.8611             0.5539       0.1429                   3 of 4  ok
```

Together with `reuse: true`, a combination only starts the services that its values make a difference for. A sweep that was interrupted continues where it stopped if you start it again.

- The columns are the numbers, booleans and short texts that the last nodes write, or their `json_fields` if they declare any. `--report <node ID>.<field>` chooses others and can be repeated.
- `--csv <file>` also writes the table to a file.
- The combinations run one after the other. If a node fails in one of them, the others still run, and the command exits with an error at the end.
- Mistakes in the options are reported before the first service starts.
- With `--backend memory`, `--iterations` applies to each combination, so use `1` for a workflow without loops. With `neo4j`, it has to be at least the number of nodes.
- On Neo4j each combination loads the workflow again, so the database holds the records of the last one only.
- On Neo4j no other workflow can start between two combinations. Workers that you add with `--resume` help with the current combination, and the sweep waits for them before it loads the next one.

### Finding out why a service failed

Ararat runs a failing service up to three times, or as often as its [`max_attempts`](#timeouts-and-retries) says. For each attempt it prints the exit code, the signal that ended the service, or that it timed out, with the last line the service wrote to stderr. After the last attempt it also prints up to 20 lines of stderr:

```
   [Launcher] Attempt 3/3 failed: exit code 1: ValueError: reading out of range
   [Launcher] Last lines of stderr:
      | Traceback (most recent call last):
      |   File "sensor.py", line 12, in <module>
      | ValueError: reading out of range
```

The summary at the end of a run repeats the cause next to the failed node. The Neo4j backend saves it as `failure_detail` on the node and on its execution record, so `--resume` shows it too:

```cypher
MATCH (:ServiceNode {id: 0})-[:EXECUTED]->(r {status: 'FAILED'})
RETURN r.timestamp_utc, r.worker_id, r.failure_reason, r.failure_detail
```

`failure_detail` holds the last line of stderr, up to 300 characters, so a service should not write secrets there. The provenance exports do not include it. Stderr of a service that succeeds is not shown.

### Timeouts and retries

A service that hangs would otherwise keep its node running forever, because the worker renews the claim for as long as the service runs. Three settings of a node limit that:

```yaml
nodes:
  - id: 0
    name: SatelliteDownload
    platform: docker
    image: eo/download:1.4
    timeout_seconds: 120       # Stop an attempt after two minutes.
    max_attempts: 5            # Try up to five times instead of three.
    retry_delay_seconds: 10    # Wait 10 s before the second attempt, then 20 s, 40 s and 80 s.
```

| Setting | Default | |
| --- | --- | --- |
| `timeout_seconds` | no limit | The longest one attempt may take, from 0.001 to 2592000 (30 days). |
| `max_attempts` | `3` | How often the service is started before the node fails, from 1 to 1000. Use `1` for a service that must not run twice. |
| `retry_delay_seconds` | no delay | The wait before the second attempt. It doubles after each further failure, up to an hour. |

To set limits for every service of a workflow, put them under `service_defaults` at the top level. A node can still set its own, and `null` lifts a default:

```yaml
service_defaults: {timeout_seconds: 300, max_attempts: 5, retry_delay_seconds: 10}
nodes:
  - {id: 0, name: Ingest, platform: local, image: scripts/ingest.py}
  - {id: 1, name: Training, platform: local, image: scripts/train.py, timeout_seconds: null}
```

`workflows/multisource_fusion.yaml` uses this to fail over: a sensor that crashes or hangs is stopped after 60 seconds, and after two attempts the backup cohort takes over.

The settings work the same on both backends and on every platform. When an attempt reaches its timeout, Ararat kills the service, the processes it started, and its Docker container, and then goes on with the next attempt:

```
   [Launcher] Attempt 1/5 failed: timed out after 120 s: Connecting to archive.example.org
   [Launcher] Waiting 10 s before the next attempt
```

If the last attempt times out as well, the node fails with `failure_reason: timed_out`, and the nodes that do not depend on it run on.

- The time to start a container counts, and so does pulling an image that is not there yet.
- On Neo4j the worker keeps its claim while it waits, so no other worker runs the node in between. The worker does not run other nodes during that time. Use [`--workers`](#running-independent-services-at-the-same-time) if they should not have to wait.
- `max_attempts` counts attempts of one claim. `retry_on_worker_loss` is separate: a replay after a lost worker starts with the full number of attempts again.
- A service runs until its timeout even if it has already failed inside. If it can notice this itself, let it exit with an error.

From Mojo, pass a `RunPolicy` to the node. Its times are in milliseconds:

```mojo
from src.core.run_policy import RunPolicy

nodes.append(WorkflowNode(
    0, "SatelliteDownload", "docker", "eo/download:1.4",
    run_policy=RunPolicy(timeout_ms=120_000, max_attempts=5, retry_delay_ms=10_000),
))
```

### What happens to the other nodes when a service fails

A node that still fails after its last attempt holds back the nodes that depend on it. Everything else keeps running, on both backends:

- A node with `join_mode: ALL` is blocked once one of its hyperedges has a source that failed or is blocked.
- A node with `join_mode: ANY` is blocked only when that is true for all its hyperedges, so a backup cohort can still take over.
- Independent branches and loops run on.

The command exits with an error if any node failed. The summary at the end says what happened to each node that did not get its turn:

```
========================================
 WORKFLOW COMPLETED WITH FAILURES
   -> Node 0 (Sensor) failed: exit code 1: ValueError: reading out of range
   -> Node 1 (Filter) did not run: blocked by failed Node 0 (Sensor)
   -> Node 4 (Report) did not run: --iterations 2 was reached
   2 of 5 nodes completed at least once
========================================
```

With `--backend memory`, `--iterations` counts passes through the whole workflow. A failed node is tried again in the next pass, so the summary lists each failure with its iteration, and says in how many iterations a node was blocked.

With `--backend neo4j`, `--iterations` counts completed nodes, and a failed node stays failed. If the limit is reached before every node has run, the title is `WORKFLOW NOT FINISHED`. That is not an error: run `--resume` to go on.

To stop at the first failure instead, add `--stop-on-failure`:

```bash
pixi run mojo main.mojo workflows/<your_workflow>.yaml --backend neo4j --stop-on-failure
```

Nodes that were already running on other workers still finish. After you have looked into the failure, `--resume` runs the nodes that were skipped. It does not repeat the failed one.

In your own Mojo code, `run_orchestration_loop` returns `False` both when a node failed and when none was ready. Ask `has_pending_worker_activity()` whether to go on:

```mojo
from std.python import Python
from src.controller.neo4j_orchestrator import Neo4jOrchestrator

def drain(mut neo: Neo4jOrchestrator) raises -> Bool:
    var clock = Python.import_module("time")
    while True:
        if not neo.run_orchestration_loop("worker-0"):
            if not neo.has_pending_worker_activity():
                break
            clock.sleep(0.1)
    return neo.report_failed_nodes()
```

This drains a workflow without loops, or one whose loops all [end by themselves](#ending-a-loop). Any other loop always has a next round, so count the completed nodes and stop at your own limit.

### Starting a workflow while another one runs

A Neo4j database holds one workflow at a time. Loading the next one deletes the nodes, hyperedges and execution records of the one before. While a workflow is still running, a second start is therefore refused:

```
[Run Error] Not started, because 'Cloud Threshold Study' is still running: Node 1 (Cloud Masking Branch) is
claimed by cli-worker-5a3305c1, cli-worker-5a3305c1 (lab-pc, process 4211) is working on it. Wait until it has
ended, or use --replace (replace=True in Mojo) to stop it and delete its results. If its workers were killed, it
no longer counts as running in 27 s.
```

You have three choices:

- Wait until it has ended.
- Use another database.
- Add `--replace`. The running workflow is deleted with its results. Its workers stop their services at the next renewal of their claims, which is after a third of `--lease-ms`, and exit with an error that names the new workflow.

```bash
pixi run mojo main.mojo workflows/neuromodulation.yaml --backend neo4j --replace
```

A workflow counts as running while

- a claim on one of its nodes has not expired, no matter which version of Ararat made it, or
- a worker or program that loaded or joined it has not ended. Each of them renews that in the database, also between two nodes and while it waits.

A worker that was killed or stopped with Ctrl+C cannot sign off, so its workflow counts as running until its lease ends. That is 30 seconds unless you set `--lease-ms`. A workflow that ended without completing every node does not count as running. The next start replaces it, so `--resume` it first if you still need it.

`--explain`, the HTTP API and hot-swaps work as usual while a workflow runs.

#### In your own programs

| Call | Meaning |
|---|---|
| `initialize_workflow_from_yaml(path, replace=True)`, `initialize_workflow(nodes, edges, replace=True)` | Load a workflow even if another one is running. Without `replace` this raises an error. |
| `join_workflow()` | Work on the workflow that is loaded now, like `--resume`. Returns `False` if there is none. |
| `close()` | Sign off. The workflow stops counting as running once everybody has. |

Each call of `run_orchestration_loop` renews the lease. If your program pauses for longer than `lease_ms` between two calls, another workflow can be started meanwhile.

After loading or joining a workflow, an orchestrator only works on that one. If it is replaced, `run_orchestration_loop`, `report_failed_nodes`, `hot_swap_topology` and `set_active_policy` raise an error that starts with `[Run Error] The workflow of this worker`.

A daemon that calls neither takes the nodes of whichever workflow is loaded, one after the other. It counts as working on a workflow from its first claim until it finds nothing to do.

#### In the database

`:WorkflowRun` stands for the loaded workflow, with its `run_id`, its `workflow_name` and when it was started. The `:ServiceNode`s carry the same `run_id`. Each `:RunWorker` is a program that works on it until `expires_ms`:

```cypher
MATCH (r:WorkflowRun) OPTIONAL MATCH (w:RunWorker {run_id: r.run_id})
RETURN r.workflow_name, w.worker_id, w.place, w.expires_ms > datetime.realtime().epochMillis AS is_alive
```

A workflow that an older version loaded has no run. `--resume` gives it one and keeps its records. Older versions do not look for a run, so they still replace a workflow without asking. Workers of this version notice that and stop.

### Running independent services at the same time

By default a run starts one service after the other. With `--workers <N>` and the Neo4j backend, up to N services run at the same time, as far as the hyperedges allow it:

```bash
pixi run mojo main.mojo workflows/<your_workflow>.yaml --backend neo4j --iterations 20 --workers 4
pixi run mojo main.mojo --resume --iterations 20 --workers 4
```

It is still one run, with one summary and one exit code. Lines that come from a worker start with its number:

```
[Workers] Started 4 workers, cli-worker-3f9a1c07-1 to cli-worker-3f9a1c07-4
[worker 2]    [Control Plane] Claimed Node 5 :: Statistics (worker=cli-worker-3f9a1c07-2)
[worker 2]    [Control Plane] Executing on platform: local with image: scripts/statistics.py
```

- `--iterations` is one limit for all workers together. It is never exceeded, so no more workers are started than it allows services, 5 by default.
- `--stop-on-failure` starts no further service after the first failed node. Services that are already running still finish.
- Retries, time limits, loops, JSON data, `reuse` and `--place` work as with one worker. A worker that waits before a retry does not hold up the others.
- A node with `join_mode: ANY` starts as soon as one of its hyperedges is active. With several workers, that depends on which services are faster. In `workflows/multisource_fusion.yaml`, the backup cohort can finish before the primary one, and the fusion then uses its data.
- A service cannot read from the terminal, because several of them would compete for what you type.
- N can be up to 256. Each worker is a process of its own with its own connection to Neo4j. The services run on this machine, so choose N by what they need, for example the number of CPU cores divided by the threads of one service.
- `--sweep` and the in-memory backend run one service at a time.

Workers that have nothing to do wait without asking the database. The main process asks for all of them, and at most about once a second while nothing changes. It gives a worker its turn when a node is ready, or when a claim has expired.

Several runs can still work on the same graph, also from other machines: start each with `--resume`. Each has its own `--iterations` and its own summary.

The workers count as one when you [start a workflow while another one runs](#starting-a-workflow-while-another-one-runs): the main process is present for all of them, and if the run is replaced, it says so once and ends them.

#### When a run with several workers ends early

| What happens | What the run does |
| --- | --- |
| Ctrl-C, SIGTERM, or the terminal is closed | Kills the workers with their services, the processes these started, and their Docker containers. Then it ends by the same signal. If the database does not answer at that moment, this takes about five seconds. The interrupted nodes stay claimed until the claims expire. |
| A worker crashes or is killed | Stops its service in the same way and goes on with the other workers. The node is [recovered](#recovering-after-a-neo4j-worker-exits) when its claim expires. If no worker is left, the run fails. |
| The main process is killed with SIGKILL | Each worker finishes its service, saves the result, and ends. |

Processes that a service moved to another process group, and containers, are found through `/proc`, so on macOS they are not stopped.

### Recovering after a Neo4j worker exits

Each claim has a unique token and a deadline stored in Neo4j. Workers renew the deadline while their service process runs. An expired token cannot renew a claim, save output, activate edges, or write a successful execution record after the attempt is recovered.

The next worker pass checks for expired claims. If the node opted in with `retry_on_worker_loss: true`, it becomes ready for one replay when its dependencies permit. Otherwise, or if the replay also loses its worker, Ararat marks the node failed and applies downstream fault isolation. Each expired attempt has a failed execution record with reason `worker_lost`.

A worker that finds its claim expired stops the running service. This includes every process the service started and, for `platform: docker`, its container. A worker that is killed cannot do this, so its service may keep running. With [`--workers`](#running-independent-services-at-the-same-time), the main process does it instead.

A lost claim ends only that attempt. The worker prints `Gave up Node <id>` with the reason, and goes on with the next ready node. It also waits until the lost claim is settled as described above, so it can run the replay itself.

Replay can repeat external side effects if the original process continued running or finished before its worker exited. Reserve it for idempotent services. The token protects writes to Ararat's graph.

To continue a graph already stored in Neo4j, use the same connection settings and run:

```bash
pixi run --locked mojo main.mojo --resume --iterations 20
```

The resume command waits while a worker claim can still complete or expire. It prints which node and worker it is waiting for, and prints again only when that changes. `--iterations` limits the number of successful steps of this run. The default lease is 30,000 milliseconds and can be set with `--lease-ms`. Set a duration that allows for scheduler and database pauses. A worker renews roughly every third of the duration. Embedded daemons can pass `lease_ms` when creating a `Neo4jOrchestrator` and keep polling while `has_pending_worker_activity()` returns true.

#### When Neo4j is not reachable for a while

A worker does not exit when its connection to Neo4j drops. What it does depends on the moment:

| The connection drops | What the worker does |
|---|---|
| while a service runs | Keeps the service running and retries the renewal. If the claim is about to expire, it stops the service and gives up that attempt. |
| when a service has finished | Keeps the result and saves it when Neo4j is back. If the claim has expired by then, the result is discarded. |
| while it saves a result or claims a node | Looks in the graph whether that was done before it tries again. A saved result is not saved twice, and a node it already holds is run. |
| between two nodes | Waits, then goes on. |

It waits up to 60,000 milliseconds for Neo4j to come back, and then exits with the connection error. Change that with `--reconnect-ms`:

```bash
pixi run mojo main.mojo --resume --iterations 20 --lease-ms 120000 --reconnect-ms 300000
```

A service survives an outage only while its claim is valid, so set `--lease-ms` above the outages you want to sit out. The price is that the work of a killed worker is picked up later.

An error that is not about the connection, such as a violated constraint, still ends the worker once it has happened three times in a row.

Embedded daemons get the same behaviour from `run_orchestration_loop`, and set the limit with `reconnect_ms` when creating a `Neo4jOrchestrator`. The call returns `False` after a lost claim or a dropped connection. The field `interruptions` counts these, so a daemon can report them:

```mojo
from std.python import Python
from src.controller.neo4j_orchestrator import Neo4jOrchestrator

def drain(mut neo: Neo4jOrchestrator) raises -> Bool:
    var clock = Python.import_module("time")
    var seen = 0
    while True:
        if not neo.run_orchestration_loop("worker-0"):
            if neo.interruptions > seen:
                seen = neo.interruptions
                print("Interrupted " + String(seen) + " times so far")
            if not neo.has_pending_worker_activity():
                break
            clock.sleep(0.1)
    return neo.report_failed_nodes()
```

Stop workers using the old code before running the new workers against the same graph. An older `RUNNING` record without a token is reported as an untracked claim. Because its old worker might still own external work, resolve its status after checking whether that work completed.

The live recovery tests require a disposable empty Neo4j database:

```bash
ARARAT_RECOVERY_TEST_URI=bolt://localhost:7687 \
ARARAT_RECOVERY_TEST_PASSWORD=your-test-password \
pixi run --locked python -m unittest discover -s tests -p test_neo4j_worker_recovery.py
```

With the same variables, `-p test_active_run.py` runs the tests for starting and replacing workflows, `-p test_worker_interruptions.py` runs the tests for lost claims and dropped connections, `-p test_service_limits.py` those for timeouts and retries, and `-p test_workers.py` those for `--workers`.

### Running several workers

Start the same command in several terminals, or on several machines, to run nodes in parallel. Load the workflow once, then let every worker join with `--resume`:

```bash
pixi run mojo main.mojo workflow.yaml --backend neo4j --iterations 0
pixi run mojo main.mojo --resume --iterations 100 &
pixi run mojo main.mojo --resume --iterations 100 &
```

A worker takes the first ready node. If another worker was faster, it moves to a random place among the first 16 ready nodes and keeps to that place from then on, so workers get out of each other's way after their first collision. One worker alone always takes the nodes in order.

Most of the time of a short step is spent waiting for answers from Neo4j. A step therefore sends as few messages as it can:

| Round trip | What it does |
| --- | --- |
| Claim | Finds a ready node, locks it, checks again that it is ready, and claims it. A node that reads JSON waits here until the outputs of its sources are completely saved. The reply also says whether claims of other workers have expired. Only then, or when no node is ready, the worker sends more queries to recover them. |
| Begin | Opens the transaction for the result. |
| Save | Checks that the claim still holds, and saves the result, the execution record and the hyperedges that become active, all in one query. |
| Commit | Makes the result and its record visible together. |

A service adds one for each renewal of its claim. The end of a round of a loop adds two, or up to four if the loop has a goal. `tests/test_round_trips.py` checks these numbers, so that a new query in a step does not go unnoticed:

```bash
ARARAT_RECOVERY_TEST_URI=bolt://localhost:7687 \
ARARAT_RECOVERY_TEST_PASSWORD=your-test-password \
pixi run --locked python -m unittest discover -s tests -p test_round_trips.py
```

If you add a query to a step, first see whether it fits into one of the four. With the same variables, `-p test_worker_contention.py` lets six workers fight for the same nodes and joins, and checks that each node runs once and each hyperedge is activated once.

The order inside the save matters. The node is locked before its claim is checked, so no other worker can recover it in between. The node is marked `COMPLETED` before its hyperedges are locked, and a hyperedge is locked before the other sources are looked at. So of several sources that finish together, the last one sees all others and activates the hyperedge. The hyperedges are locked in the order of their IDs, so two workers never wait for each other.

## 2. Programmatic Initialization (Mojo API)

You can construct `WorkflowNode` and `Hyperedge` primitives directly in Mojo using explicit ownership transfer (`^`):

```mojo
from src.core.workflow_node import WorkflowNode
from src.core.hyperedge import Hyperedge
from src.controller.sdn import AraratOrchestrator
from std.collections import List

def run_api() raises:
    var orchestrator = AraratOrchestrator()

    var sensing_node = WorkflowNode(0, "Sensing Agent")
    var controller_node = WorkflowNode(1, "Controller Node")
    var nodes = List[WorkflowNode]()
    nodes.append(sensing_node^)
    nodes.append(controller_node^)

    var dests = List[Int]()
    dests.append(1)
    var h_edge = Hyperedge(0, "TELEMETRY_SYNC", 0, dests, True)
    var edges = List[Hyperedge]()
    edges.append(h_edge^)

    orchestrator.initialize_workflow(nodes^, edges^)
    orchestrator.run_simulation(10)
```

## 3. Northbound HTTP Control Interface

When Neo4j is running, `scripts/northbound_api.py` exposes `GET /health`, `GET /topology`, `POST /hotswap`, `GET /policy`, `POST /policy`, `GET /data/<node ID>`, and `GET /provenance` (Workflow Run RO-Crate JSON-LD) to inspect workflow state and provenance, switch active energy/carbon/cost placement policies, and commit atomic hyperedge updates over HTTP without restarting workers. Mutating `POST` routes enforce Bearer authentication when `ARARAT_API_TOKEN` (or `--api-token`) is set. Offline or live RO-Crate metadata can also be generated via `scripts/export_rocrate.py`.

`POST /hotswap` replaces the full hyperedge list. Send `{"edges": []}` to remove all hyperedges while keeping the service nodes.

`GET /topology` includes `is_feedback` on an edge when its workflow or hot-swap supplied an explicit `true` or `false`. Clients can pass those values back to `POST /hotswap` to preserve the choices. An omitted or `null` value in the request lets Ararat determine whether the edge closes a loop. Workflows stored by older versions must be reloaded from their source to recover explicit choices.

An edge that sets `until` or `max_rounds` has these too, in the form `POST /hotswap` accepts, and `loop` with the `rounds` so far and why the loop has `ended` (`null` while it goes on). `POST /hotswap` ignores `loop` and keeps the stored count.

### Connection and request limits

| Option | Default | Effect |
| --- | --- | --- |
| `--workers` | 16 | Maximum number of active HTTP connections per API process. |
| `--request-timeout` | 15 seconds | Idle timeout for socket reads and writes. Neo4j operations use the driver's own timeouts. |
| `--max-body-bytes` | 1,048,576 | Maximum request body size in bytes for `POST /policy` and `POST /hotswap`. |

```bash
pixi run python scripts/northbound_api.py --port 8080 \
  --workers 8 --request-timeout 10 --max-body-bytes 2097152
```

Read requests can proceed concurrently. Policy updates and topology hot-swaps run one at a time within each API process, while their Neo4j transactions retain their existing commit behavior.

Send POST bodies as UTF-8 JSON with one `Content-Length` header. The size limit includes UTF-8 bytes and any JSON whitespace. Clients using an HTTP library can pass a JSON body and let the library set the header.

| Status | Meaning |
| --- | --- |
| `400 Bad Request` | Invalid body framing, incomplete body, or invalid JSON. |
| `408 Request Timeout` | Reading a POST body timed out. |
| `413 Content Too Large` | The declared body exceeds the configured size limit. |
| `503 Service Unavailable` | All worker slots are in use, the database is unavailable, or another workflow is being loaded. The JSON response identifies the cause when the connection can still carry a reply. |

### Live concurrency test

The regular Python tests exercise the server against simulated Neo4j operations. To also check concurrent hot-swaps and a policy update against Neo4j, point the integration test at an empty, disposable instance. The test creates service nodes and writes topology and policy data.

```bash
export ARARAT_NORTHBOUND_TEST_URI=bolt://localhost:7687
export ARARAT_NORTHBOUND_TEST_PASSWORD="$NEO4J_PASSWORD"
pixi run --locked python -m unittest discover -s tests -p test_northbound_server.py
```

Set `ARARAT_NORTHBOUND_TEST_USER` if the disposable instance uses an account other than `neo4j`.

### What an execution record holds

Every attempt to run a node on Neo4j leaves an `:ExecutionRecord`, which `GET /provenance` exports as one action of the crate.

| | Record in Neo4j | In the exported crate |
| --- | --- | --- |
| Completed | `output_sha256` and `output_bytes` of everything the service wrote to stdout | the action's `result`, with `sha256` and `contentSize` |
| Failed | `failure_reason`: `service_failed`, `timed_out`, `invalid_json` or `worker_lost`; no digest or size | the action's `error` and `ararat:failureReason`; no `result` |
| Reused | the digests and sizes of the first execution, with `reused_from`, `reused_worker` and `reused_time` to name it | the action is called `Reuse an earlier result of ...` and has `ararat:reusedFrom` |

Every record also has the `arguments` of the service and the `parameters` it used, in the crate as `ararat:arguments` and `ararat:parameters`.

The digest is of the exact bytes, so you can check a saved output against it:

```bash
python3 scripts/feature_extractor.py > output.txt
sha256sum output.txt
```

The node itself keeps only the first 256 characters, in `last_output`. Records written by earlier versions hold the digest of that shortened text, so for longer outputs it does not match the full output.

Each run of `main.mojo` on Neo4j uses its own worker ID, such as `cli-worker-3f9a1c07`, and prints it when it claims a node. With `--workers`, each worker adds its number to it, as in `cli-worker-3f9a1c07-2`. The records therefore show which run lost a node and which one took over.

### Sharing and comparing runs

`GET /provenance` describes a run, but the files it names stay on your machine. `scripts/run_bundle.py` packs a run on Neo4j into one archive that others can check, run again, and compare with their own.

```bash
export NEO4J_PASSWORD=your-password
pixi run mojo main.mojo workflows/multisource_fusion.yaml --backend neo4j --iterations 6
pixi run python scripts/run_bundle.py pack workflows/multisource_fusion.yaml --output run.zip
```

Pack a run before you start the next one, because loading a workflow removes the records of the last. The bundle holds:

| Path | |
| --- | --- |
| `ro-crate-metadata.json` | Every execution with its result, the results it read, its worker, and the size and SHA-256 of all other files. Also the Git commit of Ararat, and the versions of Python, the system, and the packages that the services import. It follows the Provenance Run Crate 0.5 profile. |
| the workflow file | Under the path it has in your checkout. |
| the services | The script of every `platform: local` node and the modules it imports, if they are below the directory you run the command in. Files that a node lists under `reuse` are packed as well. Add other data they read with `--include`. |
| `outputs/node-<id>-result-<n>.json` | The latest JSON output of each `json_io` node. Neo4j does not keep older ones, so for earlier rounds of a loop the crate has only the digest. |

Containers are named but not packed. Use an image digest instead of a tag in the workflow if others should get the same one. The scripts are read when you pack, so do not change them between the run and that. The software versions are those of the machine you pack on. Look through a bundle before you publish it: it holds the inputs, scripts and outputs as they are.

`verify` finds files that were changed, removed or added, and exits with 1 if there are any. Someone who edits the metadata as well can hide a change, so publish the SHA-256 that `pack` prints along with the bundle.

```bash
pixi run python scripts/run_bundle.py verify run.zip
```

`compare` matches the results of two runs by node and round, and says where they start to differ. Here one input of a sensor was changed:

```
$ pixi run python scripts/run_bundle.py compare run.zip other.zip
A: run.zip
B: other.zip

Workflow file: different
3 result(s) are the same in both runs.

First difference: Primary Radar Sensor (node 1, result 1)
   The workflow files set json_input of this node differently.
   deviation_sigma: 3.746 -> 5.109
   anomaly_score: 0.7131 -> 0.8179

2 result(s) differ after reading one that already differed: Hazard Fusion Engine (node 4, result 1), Alert Broadcaster (node 5, result 1)
```

The explanation is one of these:

- **Different settings, or different versions of a script.** The two runs did not run the same thing.
- **It read from other services.** The runs were scheduled differently, which can happen with `join_mode: ANY`.
- **The service gives varying results.** Everything Ararat knows of was the same. Look for a missing random seed or the current time. If a library has another version, the report says so above.

On another machine the last digits of a number can differ although nothing is wrong. `--tolerance 1e-9` accepts numbers that differ by no more than that, relative to their size. It needs the values, so it cannot help with earlier rounds of a loop, which are only known by their digest.

It compares the JSON output of `json_io` nodes, and what other nodes print. Failed attempts do not count, so a node that was replayed after a lost worker still matches. The exit code is 0 if all results are the same, 1 if not, and 2 if a bundle cannot be read. `--format json` prints the report for a program. Instead of a bundle you can also give a file saved from `GET /provenance`, which has no values to show.

`scripts/trace_data.py --node 5 --bundle run.zip` shows [which executions a result was computed from](#tracing-a-result-back), without Neo4j.

To run a bundle again, unpack it into a checkout of Ararat and start its workflow file as usual.

### Comparing two versions of Ararat

Most benchmark suites in `scripts/run_*.py` claim and complete tasks with their own copies of the Cypher queries. These follow the version they were written for, and do not notice when the orchestrator gets slower or faster. `scripts/compare_versions.py` measures the orchestrators themselves:

```bash
export NEO4J_PASSWORD=your-password NEO4J_URI=bolt://localhost:7687
git fetch --tags
pixi run python scripts/compare_versions.py 0.0.2 HEAD
```

It takes any two commits, branches or tags, so it can also check a branch against `main` before you open a pull request. Commit your changes first. You need a C compiler, and a Neo4j that is empty: the script refuses to start if it finds any data. It deletes everything it creates, and all indexes and constraints.

The output below compares 0.0.2 with `main` at the end of 2026, in an emulated x86 container:

```
Base: 0.0.2 (ae1257158ff0)
Head: HEAD (a4fa5a163b36)

Median time                     base ms  head ms  change  99% interval
Load a workflow of 21 tasks     121.501   27.599    -79%  -83% to -76%  faster
Step: independent tasks           3.822    4.076     +8%   -5% to +37%  unclear
Step: fork and join               4.343    5.473    +26%   +9% to +58%  slower
Step: loop                        3.920    4.467     +5%  -13% to +22%  unclear
Step: with a service process     83.072   89.114     +7%   +5% to +10%  slower
Hot-swap of 20 hyperedges        17.140   17.993     +8%   +0% to +15%  slower
Check for cycles                  0.368    0.380     +4%    -1% to +8%  same
Isolate a failed task             7.804    3.975    -47%  -52% to -40%  faster
In memory: 20 passes, 21 tasks    2.221    1.970    -11%   -23% to +1%  unclear
4 workers, time per task          1.690    2.456    +46%  +18% to +69%  slower
GET /topology                     1.066    1.391    +47%  +17% to +66%  slower
GET /provenance                   2.789    3.276    +24%   +8% to +32%  slower
POST /hotswap                     5.021    5.505    +18%   -5% to +26%  unclear

15 rounds, in turns. 'same' means that a change of more than 10% can be ruled out.
'unclear' means that these rounds cannot tell. Use more with --rounds.

Placement results in 0.0.2 and HEAD: all 878 equal
Placement results in benchmark_results.json and HEAD: all 9 equal
Placement results in continuum_results.json and HEAD: all 351 equal
Placement results in policy_results.json and HEAD: all 434 equal
Placement results in resilience_results.json and HEAD: all 96 equal
```

Both versions run in turns on the same machine and database, and change places every round. Indexes are removed in between, because those of a newer version would speed up an older one. The last column says what the rounds show:

| Verdict | |
| --- | --- |
| `slower`, `faster` | The whole interval is on one side of zero. |
| `same` | The whole interval is within `--margin`, 10% by default. |
| `unclear` | Neither of the two. The difference may be real, but these rounds do not prove it. |

The interval is wide on a busy machine. More `--rounds` make it narrower. A full run takes about 15 minutes. `4 workers` also checks that every task ran exactly once, and the script stops with an error if one did not. With `4 workers in one slot`, all of them try to claim the same task first, like workers started with `main.mojo`.

The second table shows how often an operation waits for an answer from Neo4j. For several workers this is per task, with the claims that another worker won. These numbers do not depend on how fast the machine is, so look there first if something got slower. They are counted in a round of their own, through a proxy, because it would falsify the times.

The placement results are scores, chosen hosts, tier counts, and energy, carbon and cost figures. They do not depend on the machine, so both versions have to give exactly the same, and so do the result files in `scripts/` that the figures are drawn from. If one differs, its name is printed and the exit code is 1.

| Option | |
| --- | --- |
| `--rounds <n>` | How often each version is measured. The default is 15, the minimum is 8. |
| `--margin <x>` | The change that does not matter, `0.1` for 10%. |
| `--only <name>` | Measure only this, such as `fork_join`, `load`, `workers`, `workers_same_slot` or `http`. Can be repeated. |
| `--results-only` | Compare only the placement results. This needs no database. |
| `--fail-on-slower` | Exit with 1 also if something is slower. |
| `--json <file>` | Save the report with every sample, the commits, and the versions of Mojo, Python and Neo4j. |

`scripts/version_probe.mojo` is compiled against both versions, so it only uses functions that 0.0.2 already has. Keep that in mind if you add a measurement to it.
