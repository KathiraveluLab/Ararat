# Ararat Tutorial: Running Workflows

This tutorial walks through running the bundled workflow definitions (`workflows/neuromodulation.yaml` and `workflows/dynamic_update.yaml`) and verifying both the in-memory and Neo4j-backed orchestration modes.

---

## Prerequisites

Run the bundled setup script from the project root. It is idempotent and skips any step that is already satisfied:

```bash
bash setup.sh
```

The script handles:

| Step | What it checks |
| :--- | :--- |
| Install Pixi | `command -v pixi` |
| `pixi install` (Mojo + Python deps) | `pixi run mojo --version` |
| Build Docker image `kathiravelulab/neuromod-pm:latest` | `docker image inspect` |

Verify the data-plane scripts and container definition exist after setup:

```text
scripts/
├── bayesian_optimizer.py    # Local GP-UCB stimulation optimizer
├── feature_extractor.py     # Edge LFP gamma-band biomarker extractor
├── stimulator.py            # Stimulation pulse generator
├── northbound_api.py        # Northbound HTTP API for live topology inspection & hot-swap
└── neuromod-pm/
    ├── Dockerfile           # Python 3.12-slim image running plant_model.py
    └── plant_model.py       # 30 kHz 4-channel LFP neural plant model
```

---

## Creating Your Own YAML Workflow

Ararat workflows are authored declaratively as **YAML 1.2** files stored under `workflows/` (or any custom path ending in `.yaml`/`.yml`). You do not need to write Mojo orchestration code to compose services, loops, or placement policies.

1. **Create a `.yaml` file** (for example, `workflows/my_workflow.yaml`) defining `workflow_name`, optional `placement_policy`, `nodes`, and `edges`:

   ```yaml
   workflow_name: Custom Closed-Loop Pipeline
   placement_policy: ENERGY_AWARE  # optional: LATENCY_FIRST | ENERGY_AWARE | CARBON_AWARE | COST_AWARE | BALANCED_GREEN
   nodes:
     - id: 0
       name: Sensor Ingest
       platform: local             # local | docker | singularity
       image: scripts/feature_extractor.py
     - id: 1
       name: Optimizer
       platform: local
       image: scripts/bayesian_optimizer.py
   edges:
     - id: 1
       label: FORWARD_STREAM
       source: 0
       destinations: [1]
       is_blocking: 1              # 1 = synchronous ACK (CONFIRMED), 0 = asynchronous thin edge (ASYNC_EMITTED)
     - id: 2
       label: FEEDBACK_LOOP
       source: 1
       destinations: [0]           # closes the loop, so it is detected as feedback (ACTIVE bootstrap)
       is_blocking: 1
   ```

2. **Respect validation & safety rules enforced by `WorkflowParser`:**
   - Node and hyperedge `id` values must be unique numeric integers.
   - `platform` must be one of `local`, `docker`, `singularity`, or empty.
   - `image` strings are screened against shell metacharacters (`;`, `&`, `|`, `` ` ``, `$`, `(`, `)`, `<`, `>`, `\n`, `\r`) and executed via `shell=False` argument vectors.
   - `join_mode` (optional on nodes, defaults to `ALL`): set `ALL` for strict AND-join across incoming hyperedges, or `ANY` for disjunctive OR-of-AND cohort activation across multi-source hyperedges.
   - `sources` vs. `source` on hyperedges: supply `source: <id>` for 1-to-many forward hyperedges or `sources: [<id1>, <id2>, ...]` for general many-to-many directed hyperedges ($H = (T, D)$, $|T| \ge 1, |D| \ge 1$).
   - `is_feedback` (optional on hyperedges): set `true` on the edge that closes a loop to choose where the loop starts. When omitted, it is detected from the graph, so node IDs can be in any order.
   - `until` and `max_rounds` (optional on the edge that closes a loop): end the loop at a goal or after a number of rounds.
   - `cpu`, `memory` and `bandwidth` (optional on nodes): what the node needs from its host with `--place`. See [Placing services on hosts](USER-GUIDE.md#placing-services-on-hosts).
   - `placement_policy` (optional, defaults to `LATENCY_FIRST`) is persisted into Neo4j (`:ControlPolicy`) when initializing the workflow.

3. **Run your custom workflow via the CLI:**

   ```bash
   export NEO4J_PASSWORD=araratbench
   pixi run mojo main.mojo workflows/my_workflow.yaml --iterations 4 --backend neo4j
   ```

---

## Bundled Workflow Overview

| YAML file | Purpose |
| :--- | :--- |
| `workflows/neuromodulation.yaml` | Closed-loop 4-node neuromodulation workflow with synchronous hyperedges |
| `workflows/neuromodulation_closed_loop.yaml` | The same loop without Docker, in which each service computes on the output of the one before it (`json_io: true`) |
| `workflows/dynamic_update.yaml` | Hot-swap update converting the neural recording edge to asynchronous (`is_blocking: 0`) |
| `workflows/carbon_aware_eo.yaml` | 6-node Fork-Join, Async, and Cyclic Earth-Observation workflow declaring `placement_policy: CARBON_AWARE` |
| `workflows/cloud_threshold_sweep.yaml` | Fork-join Earth-Observation study with two `parameters`, in which every node reuses results that are still valid |
| `workflows/multisource_fusion.yaml` | 6-node general many-to-many DHG (`sources: [0, 1]` and `[2, 3]` -> `[4, 5]`) with `join_mode: ANY` cohort failover |

### Node Definitions in `neuromodulation.yaml`

```yaml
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
```

- **`platform: docker`**: `ServiceLauncher` executes `docker run --rm <image>`.
- **`platform: local`**: `ServiceLauncher` executes `python3 <image>`.

---

## Running via CLI (`main.mojo`)

You can execute any YAML workflow using either the in-memory orchestrator or the live Neo4j state machine:

```bash
# In-memory orchestrator
pixi run mojo main.mojo workflows/neuromodulation.yaml --iterations 4 --backend memory

# Live Neo4j-backed orchestrator (with Neo4j running via docker-compose.yml)
export NEO4J_PASSWORD=araratbench
pixi run mojo main.mojo workflows/neuromodulation.yaml --iterations 4 --backend neo4j
```

When using `--backend neo4j`, `Neo4jOrchestrator` detects cycle-closing feedback edges (using the optional `is_feedback` flag, or a DFS over the workflow graph when it is omitted) and bootstraps them as `ACTIVE` (`is_feedback=true`), preventing startup deadlock so all 4 closed-loop nodes claim, execute, and loop cleanly.

With `--backend memory`, each iteration runs every node at most once, following the same rules: a node waits for its incoming hyperedges (all of them for `ALL`, one for `ANY`), a hyperedge activates once all its sources complete, and nodes downstream of a failed node are reported as blocked instead of running. Feedback edges carry one iteration into the next.

---

## Closing the Loop with Data

In `neuromodulation.yaml` the hyperedges only decide the order of the services. In `neuromodulation_closed_loop.yaml` every node also sets `json_io: true`, so each service computes on what the one before it wrote:

```bash
pixi run mojo main.mojo workflows/neuromodulation_closed_loop.yaml --iterations 20 --backend memory
```

1. The plant model starts with the stimulation in its `json_input` and writes a 30 kHz recording.
2. The feature extractor reads the recording and writes its gamma-band power.
3. The optimizer reads that power and picks a new frequency and amplitude.
4. The stimulator writes the pulses it delivers, and the plant model reads them in the next iteration.

The feedback hyperedge sets `until: {field: delivered_frequency_hz, settles_within: 0.5}`, so the loop ends when two rounds in a row stimulate at almost the same frequency. That takes a handful of rounds, and the summary says how many.

The log says what each node reads:

```text
   [Data] Node 0 reads the starting input of the workflow
   [Data] Node 1 reads the JSON output of node(s) 0
```

`carbon_aware_eo.yaml` shows a loop that settles. The simulated sensor reads 8% too low. The calibration node compares the cloud-free pixels with a ground reference and sends a gain back to the ingest node. It reports `ADJUSTING` in the first iteration and `CALIBRATED` in the second. Its feedback hyperedge sets `until: {field: feedback_status, equals: CALIBRATED}`, so the run ends there, although `--iterations` allows more:

```bash
pixi run mojo main.mojo workflows/carbon_aware_eo.yaml --iterations 50 --backend memory | grep -E "eo_calibrate|Loop"
```

See [Ending a loop](USER-GUIDE.md#ending-a-loop) for goals with numbers and for loops inside loops.

`multisource_fusion.yaml` runs one script as four different sensors, each configured by its `json_input`. The fusion nodes weigh the readings of the sensors that have delivered.

To pass data between your own services, see [Passing data between services](USER-GUIDE.md#passing-data-between-services).

---

## Trying Out Settings

`cloud_threshold_sweep.yaml` asks how two thresholds change the vegetation index of a satellite tile. Run every combination of a few values:

```bash
pixi run mojo main.mojo workflows/cloud_threshold_sweep.yaml --iterations 1 \
    --sweep min_cloud_blue=0.12,0.2,0.3 --sweep healthy_ndvi=0.4,0.6
```

The table at the end has one row for each combination. Its `reused` column shows that most services did not have to run again: the tile and its NDVI do not depend on the thresholds, and the values 0.12 and 0.2 lead to the same cloud mask.

Now change something, for example `MIN_CLOUD_WHITENESS` in `scripts/eo_agents/cloud_mask.py`, and ask what that affects before you run it:

```bash
pixi run mojo main.mojo workflows/cloud_threshold_sweep.yaml --explain
```

[Reusing results that are still valid](USER-GUIDE.md#reusing-results-that-are-still-valid) says what Ararat compares, and for which services you should not use `reuse`.

---

## Running the Full Use-Case Suite (`run_use_cases.mojo`)

```bash
pixi run mojo run_use_cases.mojo
```

`run_use_cases.mojo` executes five integrated demonstrations in sequence:
1. **Programmatic Simulation (`run_neuromodulation_sim`)**: 20 closed-loop iterations defined directly with `WorkflowNode` and `Hyperedge` primitives.
2. **YAML-Driven Simulation (`run_yaml_driven_sim`)**: Loads `workflows/neuromodulation.yaml` via `WorkflowParser` and runs via `run_workflow` in `src/controller/runner.mojo`.
3. **Dynamic Hot-Swap (`run_hot_swap_sim`)**: Runs phase 1 synchronously, loads `workflows/dynamic_update.yaml`, calls `update_topology()`, and runs phase 2 with asynchronous thin-edge signaling (`THIN_EDGE_RECORDING`).
4. **Neo4j-Native Simulation (`run_neo4j_sim`)**: Connects to Neo4j, loads the 12-node European Core topology, runs `FineGrainedHeuristic` + `BandwidthAllocator`, reports the dicycles, executes atomic task claims, hot-swaps edges atomically, and triggers downstream fault pruning.
5. **Performance and QoE Evaluation (`run_evaluation_sim`)**: Evaluates 50-trial QoE stability, measured 30 kHz LFP filtration (`>99%`), and `w_b/w_c` cost sensitivity.

---

## Northbound HTTP Control Interface & FAIR Provenance Export

Start the Northbound API while Neo4j is running (optionally enabling Bearer token authentication on mutating `POST` routes):

```bash
export NEO4J_PASSWORD=araratbench
export ARARAT_API_TOKEN=change-me   # optional; omit for local unauthenticated dev mode
pixi run python scripts/northbound_api.py --port 8080
```

Supported HTTP endpoints:
- `GET /health` and `GET /topology`: inspect API health, auth state, and live `:ServiceNode` / `:Hyperedge` states.
- `GET /policy` and `POST /policy`: inspect or atomically switch the active placement policy (`LATENCY_FIRST`, `ENERGY_AWARE`, `CARBON_AWARE`, `COST_AWARE`, `BALANCED_GREEN`). In a workflow started with `--place`, a switch also moves the nodes that have not started, and the reply lists them.
- `GET /data/<node ID>`: read the latest JSON output of a node with `json_io: true` (needs the Bearer token if one is set).
- `POST /hotswap`: atomically replace active `:Hyperedge` routing inside Neo4j without restarting running workers.
- `GET /provenance`: export the live Workflow Run RO-Crate 1.1 JSON-LD / W3C PROV provenance bundle built from immutable `:ExecutionRecord` vertices (`scripts/export_rocrate.py` also exports it live via `--neo4j`, or offline from YAML via `--yaml`, which describes the workflow without a run as a Workflow RO-Crate).
