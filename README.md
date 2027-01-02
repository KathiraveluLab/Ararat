# Ararat 🏔️

**A Graph-Native Control Plane for Adaptive Scientific Workflow Orchestration**

**Ararat** is a graph-native orchestration framework for adaptive **Software-Defined Workflows (SDW)** across the compute continuum. Built in **Mojo** (`0.26.3`, via `pixi.lock`) and backed natively by **Neo4j** (`5.x`), Ararat decouples a stateless, database-resident control plane from containerized and local data-plane execution (Docker, Singularity/Apptainer, and local agents). Workflows are modeled as general many-to-many **Directed Hypergraphs (DHG)** ($H = (T, D)$) supporting directed feedback cycles, synchronous blocking and asynchronous non-blocking ("thin") edges, multi-source synchronization (`ALL`) and disjunctive cohort failover (`ANY`), and zero-downtime runtime hot-swapping over an authenticated Northbound HTTP API. Beyond closed-loop coordination, Ararat provides compiled multi-objective placement (`LATENCY_FIRST`, `ENERGY_AWARE`, `CARBON_AWARE`, `COST_AWARE`, and `BALANCED_GREEN`) alongside immutable SHA-256 execution provenance exported as FAIR-compliant Workflow Run RO-Crate 1.1 / W3C PROV bundles, demonstrated across closed-loop neuromodulation, edge-continuum analytics, federated carbon-aware Earth-Observation pipelines, and redundant multi-source sensor fusion.

---

## Core Architecture

```mermaid
graph TD
    classDef control fill:#e1f5fe,stroke:#01579b,stroke-width:2px;
    classDef data fill:#e8f5e9,stroke:#2e7d32,stroke-width:2px;
    classDef database fill:#f3e5f5,stroke:#8e24aa,stroke-width:2px;

    subgraph Control_Plane ["Control Plane"]
        API["Northbound API<br>(Dynamic Hot-Swapping)"]
        Orchestrator["Stateless Ararat Orchestrator<br>(Mojo + Neo4j Driver)"]
        DB[("Neo4j Graph Database<br>(Shared State Machine)")]

        API == "ACID Graph Mutation" ==> DB
        Orchestrator == "Lock-Recheck Cypher Claims" ==> DB
    end

    subgraph Data_Plane ["Data Plane (Service Agents)"]
        Sensing["Sensing / Plant Model"]
        Controller["Controller Node (CTL)"]
        Stimulator["Stimulator Node"]
        Logger[/"Data Logger"\]
    end

    Orchestrator -.->|"TRIGGER_EXECUTION"<br>Control Signals| Sensing
    Orchestrator -.->|Control Signals| Controller

    Sensing == "Sync DHG edge" ==> Controller
    Sensing -. "Async (Thin Edge)" .-> Logger
    Controller == "Sync DHG edge" ==> Stimulator
    Stimulator == "Feedback Loop" ==> Sensing

    class API,Orchestrator control;
    class Sensing,Controller,Stimulator,Logger data;
    class DB database;
```

Ararat decouples the **Control Plane** (graph-native orchestration state and routing) from the **Data Plane** (containerized and local service execution):

- **Neo4j-Native Control Plane**: Directed Hypergraph topologies (`:ServiceNode`, `:Hyperedge`, `:OUTFLOW`, `:INFLOW`) and physical host/link graphs (`:NetworkNode`, `:LINK`, `:MAPPED_TO`) reside directly in Neo4j.
- **Stateless Concurrent Workers**: Workers claim `PENDING` nodes atomically with renewable leases. Expired claims fail or replay once if the node opts in. `--workers 4` runs up to four independent services of one run at the same time. See [running services at the same time](docs/USER-GUIDE.md#running-independent-services-at-the-same-time) and [worker recovery](docs/USER-GUIDE.md#recovering-after-a-neo4j-worker-exits).
- **Graph Analysis of Any Depth**: Loops, and the nodes that a failure holds back, are found by searching the saved hypergraph, without a limit on the length of a path.
- **Directed Hypergraphs (DHG)**: Natively supports 1-to-many fan-out hyperedges and directed cycles (dicycles), distinguishing synchronous blocking edges from asynchronous thin edges.
- **Zero-Downtime Hot-Swapping**: Atomic Cypher transactions update `:Hyperedge` routes at runtime without restarting active workers or service processes.

---

## Key Features

### Closed-Loop Support (Dicycles)
Unlike DAG-restricted workflow engines, Ararat natively models cyclic feedback topologies and detects loop structures directly in Neo4j via bounded path queries. A loop can end by itself: `until: {field: residual, at_most: 0.001}` checks the output of every round, and `max_rounds` limits how many there are. See [Ending a loop](docs/USER-GUIDE.md#ending-a-loop).

### Asynchronous "Thin Edges"
Supports both **Synchronous (Blocking)** hyperedges (`CONFIRMED` ACK semantics) and **Asynchronous (Non-Blocking)** thin edges (`ASYNC_EMITTED`), preventing telemetry logging paths from stalling critical control loops.

### Data Passing Between Services
With `json_io: true`, a hyperedge carries the JSON output of its sources to its destinations, on both backends and on every platform. Feedback edges bring the previous round's output, so loops such as [workflows/neuromodulation_closed_loop.yaml](workflows/neuromodulation_closed_loop.yaml) compute on real data. Outputs can be checked against declared fields, survive `--resume` and lost workers, and can be traced back to their origin with [scripts/trace_data.py](scripts/trace_data.py). See [Passing data between services](docs/USER-GUIDE.md#passing-data-between-services).

### Reusing Results and Sweeping Parameters
A node with `reuse: true` takes its earlier result while its code, arguments, files and input are the same, so after a change only the affected services run again. `--explain` says in advance which ones and why. `--sweep threshold=0.1,0.2,0.3` runs every combination of parameter values and prints one table. Reused results keep their provenance: the record and the RO-Crate name the execution that computed them. See [Reusing results](docs/USER-GUIDE.md#reusing-results-that-are-still-valid) and [Comparing settings with a sweep](docs/USER-GUIDE.md#comparing-settings-with-a-sweep).

### Container-First Execution
`ServiceLauncher` ([src/infra/launcher.mojo](src/infra/launcher.mojo)) orchestrates:
- **Docker** containers (`docker run --rm ...`)
- **Singularity / Apptainer** HPC containers (`singularity run` / `apptainer run`, auto-resolved via `shutil.which`, recipe in [scripts/neuromod-pm/neuromod-pm.def](scripts/neuromod-pm/neuromod-pm.def))
- **Local** Python/script processes with argument-list execution (`shell=False`) and automatic retries.
- **Timeouts and retry delays** per node, on every platform. See [Timeouts and retries](docs/USER-GUIDE.md#timeouts-and-retries).

### Link-Aware, Energy-, Carbon-, and Cost-Aware Placement
[src/optimization/heuristics.mojo](src/optimization/heuristics.mojo) implements `FineGrainedHeuristic` ($O(|V| \cdot |E|)$ flat-link scan) evaluating available CPU, memory, incident link latency, and aggregate outgoing link bandwidth alongside PUE-scaled linear host power, regional grid carbon intensity ($g\mathrm{CO_2e/kWh}$), and compute/bandwidth pricing across five selectable policies (`LATENCY_FIRST`, `ENERGY_AWARE`, `CARBON_AWARE`, `COST_AWARE`, and `BALANCED_GREEN`) with resource deduction (`reserve_resources`), `BandwidthAllocator`, and `CoarseGrainedHeuristic`. Policies can be specified declaratively in YAML (`placement_policy`) or updated dynamically at runtime via the Northbound HTTP control plane (`GET /policy`, `POST /policy`), which [moves the waiting services](docs/USER-GUIDE.md#switching-the-policy-during-a-run). On the 12-node European Core topology ([src/sim/topology.mojo](src/sim/topology.mojo)), Paris (degree 4, 40 Gbps aggregate span bandwidth) scores `597.4` vs `397.4` for peripheral degree-2 nodes such as London under `LATENCY_FIRST`; across a 3-tier Edge, Fog, and Cloud compute continuum, sequential placement preserves Edge capacity before spilling into Fog and Cloud (`15.5 ms` vs `38.5 ms` for CPU-greedy scheduling).

### FAIR Provenance and Control-Plane Security
- **Immutable Neo4j Provenance & RO-Crate Export**: `Neo4jOrchestrator` records `(:ServiceNode)-[:EXECUTED]->(:ExecutionRecord)` lineage with UTC timestamps, worker IDs, hosts and the policies that chose them, and output SHA-256 digests across cyclic loops and hot-swaps. `GET /provenance` and [scripts/export_rocrate.py](scripts/export_rocrate.py) export RO-Crate 1.1 JSON-LD: runs follow the Provenance Run Crate 0.5 profile (W3C PROV), and offline exports from YAML, which hold no run, are Workflow RO-Crate 1.0, alongside FAIR4RS descriptors ([CITATION.cff](CITATION.cff), [codemeta.json](codemeta.json)).
- **Reproducible Run Bundles**: [scripts/run_bundle.py](scripts/run_bundle.py) packs a recorded run with its workflow, services, and JSON outputs into one RO-Crate archive, checks that nothing in it was changed, and compares two runs to find the first result that differs. See [Sharing and comparing runs](docs/USER-GUIDE.md#sharing-and-comparing-runs).
- **Hardened Control & Data Planes**: Mutating Northbound routes (`POST /hotswap`, `POST /policy`) enforce optional constant-time Bearer token authentication (`ARARAT_API_TOKEN` via `hmac.compare_digest`), complemented by YAML shell-metacharacter rejection, parameterized Cypher transactions, and `shell=False` container launches.

### Reproducible Live Benchmarks
`scripts/run_benchmarks.py`, `scripts/run_singularity_benchmark.py`, `scripts/run_continuum_benchmarks.py`, `scripts/run_resilience_benchmarks.py`, `scripts/run_policy_benchmarks.py`, and `scripts/run_fair_benchmarks.py` execute empirical evaluations against live **Neo4j 5.x**, **PostgreSQL 16**, **Docker**, **Singularity/Apptainer**, and compiled **Mojo 0.26.3** runtimes, measuring primitive latencies, 1-to-16 worker concurrency scaling (vs PostgreSQL row-lock polling, `SKIP LOCKED`, and append-only event replay), candidate window ablation ($W \in \{1, 4, 8, 16, 32, 64\}$), DHG graph-size scaling (`10..250` nodes), sync vs async thin-edge RTT tiers, measured 30 kHz LFP uplink scaling (`1..16` streams, `99.97%` filtration), 3-tier continuum placement spillover, $(\lambda, \mu)$ sensitivity, Energy-, Carbon-, and Cost-Aware policy consolidation and Pareto frontiers, fault-injection resilience, FAIR RO-Crate export, Bearer auth latency, trace-driven 50-trial QoE stability with 95% confidence intervals, and cost sensitivity across $w_b / w_c \in [0.1, 2.0]$.

---

## Project Structure

```text
Ararat/
├── src/
│   ├── core/           # DHG & Network Primitives (WorkflowNode, Hyperedge, Node, Link, Service)
│   ├── controller/     # Neo4jOrchestrator & in-memory AraratOrchestrator, runner, plans & sweeps
│   ├── infra/          # ServiceLauncher, JSON exchange, saved results & YAML WorkflowParser
│   ├── sim/            # Topology, QoE, and cost evaluation engines
│   └── optimization/   # FineGrainedHeuristic, CoarseGrainedHeuristic, BandwidthAllocator
├── scripts/
│   ├── run_benchmarks.py              # Live Neo4j & PostgreSQL core benchmark suite
│   ├── run_continuum_benchmarks.py    # Live compute continuum scaling & spillover suite
│   ├── run_continuum_live_testbed.py  # Live Neo4j round-trip, failover, cgroup, & fork-join suite
│   ├── run_resilience_benchmarks.py   # Fault-injection, Northbound HTTP, & (lambda, mu) suite
│   ├── run_policy_benchmarks.py       # Energy-, carbon-, & cost-aware policy + Pareto suite
│   ├── run_fair_benchmarks.py         # Live Neo4j RO-Crate provenance & Bearer auth benchmark
│   ├── run_usecase_carbon_eo.py       # Live Carbon-Aware & FAIR EO Fork-Join use case runner
│   ├── run_usecase_multisource.py     # Live Multi-Source (|T|>1, |D|>1) DHG & cohort failover runner
│   ├── compare_versions.py            # Compares the orchestrators and placement results of two versions
│   ├── paired_comparison.py           # The statistics behind it: exact signed-rank intervals
│   ├── version_probe.mojo             # The measurements, compiled against both versions
│   ├── bench_heuristic.mojo           # Compiled Mojo placement, spillover, & policy benchmark
│   ├── bench_eo_placement.mojo        # Compiled Mojo multi-policy placement for 6-service EO DAG/DHG
│   ├── northbound_api.py              # Northbound HTTP API (topology, hot-swap, policy, provenance)
│   ├── policy_switch.py               # Switches the placement policy and moves the waiting nodes
│   ├── placement.py                   # The placement heuristic for programs without Mojo
│   ├── trace_data.py                  # Traces a node's JSON output back through the executions it came from
│   ├── agent_io.py                    # JSON input and output shared by the bundled agents
│   ├── export_rocrate.py              # Offline / live FAIR Workflow Run RO-Crate JSON-LD exporter
│   ├── run_bundle.py                  # Pack, verify, and compare recorded runs
│   ├── mininet_topo.py                # Mininet 12-node network emulation (100 Mbps, 10 ms tc)
│   ├── evaluation_metrics.csv         # Empirical benchmark metrics exported for plotting
│   ├── generate_plots.py              # Core 4-panel evaluation figure generator
│   ├── generate_continuum_plots.py    # Compute continuum placement & control-plane figures
│   ├── generate_continuum_live_plot.py # Live failover, cgroup, & round-trip figure generator
│   ├── generate_resilience_plot.py    # Placement sensitivity & HTTP API figure generator
│   ├── generate_policy_plots.py       # Energy, carbon, & Pareto frontier figure generator
│   ├── generate_fair_eo_plot.py       # FAIR provenance & EO Use Case 3 figure generator
│   ├── bayesian_optimizer.py        # GP-UCB stimulation parameter optimizer
│   ├── feature_extractor.py         # LFP gamma-band biomarker extractor
│   ├── stimulator.py                # Pulse delivery agent
│   ├── eo_agents/                   # Carbon-Aware EO data-plane agents (ingest, cloud_mask, ndvi, archive, fusion, calibrate)
│   ├── multisource_agents/          # Multi-source hazard fusion & alert agents (sensor.py, fusion_alert.py)
│   └── neuromod-pm/                 # Dockerized neural plant model (python:3.12-slim + plant_model.py)
├── workflows/          # YAML-based DHG workflow definitions
├── docs/               # Tutorial (docs/Tutorial.md) and User Guide (docs/USER-GUIDE.md)
├── tests/              # Native Mojo unit tests (test_mojo_core.mojo) & Python integration suite
├── CITATION.cff        # FAIR4RS CFF 1.2.0 software citation descriptor
├── codemeta.json       # FAIR4RS CodeMeta 2.0 JSON-LD descriptor
├── main.mojo           # CLI runner supporting --backend memory|neo4j
└── run_use_cases.mojo  # End-to-end research use-case verification suite
```

---

## Getting Started

For step-by-step instructions on creating and running custom YAML workflows, see [docs/Tutorial.md](docs/Tutorial.md). For full YAML schema fields, programmatic Mojo APIs, and Northbound HTTP endpoints, see [docs/USER-GUIDE.md](docs/USER-GUIDE.md).

### Prerequisites and Setup
Ararat uses **Pixi** (targeting `linux-64` and Apple Silicon `osx-arm64` for Mojo) and **Docker** for Neo4j (`docker-compose.yml`).

```bash
bash setup.sh
```

### Running Live Neo4j and Empirical Benchmarks

1. Start Neo4j and PostgreSQL containers (or `docker compose up -d` for Neo4j):
   ```bash
   export NEO4J_PASSWORD=araratbench
   python3 scripts/run_benchmarks.py
   python3 scripts/run_continuum_benchmarks.py
   python3 scripts/run_continuum_live_testbed.py
   python3 scripts/run_resilience_benchmarks.py
   python3 scripts/run_policy_benchmarks.py
   python3 scripts/run_fair_benchmarks.py
   python3 scripts/run_usecase_carbon_eo.py
   python3 scripts/run_usecase_multisource.py
   ```
   These capture environment metadata and execute the full live benchmark suites, outputting `scripts/benchmark_results.json`, `scripts/continuum_results.json`, `scripts/continuum_live_results.json`, `scripts/resilience_results.json`, `scripts/policy_results.json`, `scripts/fair_results.json`, `scripts/usecase_eo_results.json`, `scripts/usecase_multisource_results.json`, and `scripts/evaluation_metrics.csv`.

2. Regenerate the evaluation figures:
   ```bash
   pixi run python scripts/generate_plots.py
   pixi run python scripts/generate_continuum_plots.py
   pixi run python scripts/generate_continuum_live_plot.py
   pixi run python scripts/generate_resilience_plot.py
   pixi run python scripts/generate_policy_plots.py
   pixi run python scripts/generate_fair_eo_plot.py
   ```

3. Compare the orchestrators of two versions, such as the last release and your branch. This needs an empty, disposable Neo4j:
   ```bash
   pixi run python scripts/compare_versions.py 0.0.2 HEAD
   ```
   It says which operations became slower or faster, and whether the placement results still match the published ones. See [Comparing two versions of Ararat](docs/USER-GUIDE.md#comparing-two-versions-of-ararat).

Open `scripts/benchmark-explorer/index.html` from a local checkout in a browser and choose `scripts/benchmark_results.json` to compare protocols offline.

### Running Use Cases, CLI, and Tests

```bash
# Run native Mojo unit tests
pixi run mojo run -I . tests/test_mojo_core.mojo

# Run Python integration and API tests
pixi run python -m unittest discover -s tests -p "test_*.py"

# Run research use-case suite
pixi run mojo run_use_cases.mojo

# Execute custom YAML workflow (in-memory or Neo4j backend)
pixi run mojo main.mojo workflows/neuromodulation.yaml --iterations 5 --backend memory
pixi run mojo main.mojo workflows/neuromodulation.yaml --iterations 5 --backend neo4j

# Stop at the first failed node instead of running the nodes that do not depend on it
pixi run mojo main.mojo workflows/neuromodulation.yaml --iterations 5 --backend neo4j --stop-on-failure

# Run up to four services at the same time
pixi run mojo main.mojo workflows/multisource_fusion.yaml --iterations 6 --backend neo4j --workers 4

# Say which services would run, and why
pixi run mojo main.mojo workflows/cloud_threshold_sweep.yaml --explain

# Compare parameter values. Services that a value does not affect run only once
pixi run mojo main.mojo workflows/cloud_threshold_sweep.yaml --iterations 1 --sweep min_cloud_blue=0.12,0.2,0.3
```

For YAML schema details and Mojo API examples, see [docs/USER-GUIDE.md](docs/USER-GUIDE.md).
