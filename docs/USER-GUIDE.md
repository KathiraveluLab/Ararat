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
- `sources` / `source`: Use `source: <int>` for 1-to-many forward hyperedges or `sources: [<int>, ...]` for general many-to-many hyperedges requiring every tail node in `sources` to complete before activating all `destinations`.
- `is_blocking` (optional) accepts `true` or `1` for a synchronous edge (`CONFIRMED` ACK semantics) and `false` or `0` for an asynchronous thin edge (`ASYNC_EMITTED`). Omission defaults to synchronous.
- `is_feedback` (optional): `true` marks the edge that closes a loop (it is an error if the edge is not in a loop), `false` means another edge in the loop is used instead. When omitted, loop-closing edges are detected from the graph.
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

### Finding out why a service failed

Ararat runs a failing service up to three times. For each attempt it prints the exit code, or the signal that ended the service, with the last line the service wrote to stderr. After the last attempt it also prints up to 20 lines of stderr:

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

### What happens to the other nodes when a service fails

A node that still fails after three attempts holds back the nodes that depend on it. Everything else keeps running, on both backends:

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

This drains a workflow without loops. A loop always has a next round, so count the completed nodes and stop at your own limit.

### Recovering after a Neo4j worker exits

Each claim has a unique token and a deadline stored in Neo4j. Workers renew the deadline while their service process runs. An expired token cannot renew a claim, save output, activate edges, or write a successful execution record after the attempt is recovered.

The next worker pass checks for expired claims. If the node opted in with `retry_on_worker_loss: true`, it becomes ready for one replay when its dependencies permit. Otherwise, or if the replay also loses its worker, Ararat marks the node failed and applies downstream fault isolation. Each expired attempt has a failed execution record with reason `worker_lost`.

A worker that finds its claim expired stops the running service before it exits. This includes every process the service started and, for `platform: docker`, its container. A worker that is killed cannot do this, so its service may keep running.

Replay can repeat external side effects if the original process continued running or finished before its worker exited. Reserve it for idempotent services. The token protects writes to Ararat's graph.

To continue a graph already stored in Neo4j, use the same connection settings and run:

```bash
pixi run --locked mojo main.mojo --resume --iterations 20
```

The resume command waits while a worker claim can still complete or expire. It prints which node and worker it is waiting for, and prints again only when that changes. `--iterations` limits the number of successful steps this process performs. The default lease is 30,000 milliseconds and can be set with `--lease-ms`. Set a duration that allows for scheduler and database pauses. A worker renews roughly every third of the duration. Embedded daemons can pass `lease_ms` when creating a `Neo4jOrchestrator` and keep polling while `has_pending_worker_activity()` returns true.

Stop workers using the old code before running the new workers against the same graph. An older `RUNNING` record without a token is reported as an untracked claim. Because its old worker might still own external work, resolve its status after checking whether that work completed.

The live recovery tests require a disposable empty Neo4j database:

```bash
ARARAT_RECOVERY_TEST_URI=bolt://localhost:7687 \
ARARAT_RECOVERY_TEST_PASSWORD=your-test-password \
pixi run --locked python -m unittest discover -s tests -p test_neo4j_worker_recovery.py
```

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

When Neo4j is running, `scripts/northbound_api.py` exposes `GET /health`, `GET /topology`, `POST /hotswap`, `GET /policy`, `POST /policy`, and `GET /provenance` (Workflow Run RO-Crate JSON-LD) to inspect workflow state and provenance, switch active energy/carbon/cost placement policies, and commit atomic hyperedge updates over HTTP without restarting workers. Mutating `POST` routes enforce Bearer authentication when `ARARAT_API_TOKEN` (or `--api-token`) is set. Offline or live RO-Crate metadata can also be generated via `scripts/export_rocrate.py`.

`POST /hotswap` replaces the full hyperedge list. Send `{"edges": []}` to remove all hyperedges while keeping the service nodes.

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
| `503 Service Unavailable` | All worker slots are in use or the database is unavailable. The JSON response identifies the cause when the connection can still carry a reply. |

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
| Failed | `failure_reason`: `service_failed` or `worker_lost`; no digest or size | the action's `error` and `ararat:failureReason`; no `result` |

The digest is of the exact bytes, so you can check a saved output against it:

```bash
python3 scripts/feature_extractor.py > output.txt
sha256sum output.txt
```

The node itself keeps only the first 256 characters, in `last_output`. Records written by earlier versions hold the digest of that shortened text, so for longer outputs it does not match the full output.

Each run of `main.mojo` on Neo4j uses its own worker ID, such as `cli-worker-3f9a1c07`, and prints it when it claims a node. The records therefore show which run lost a node and which one took over.
