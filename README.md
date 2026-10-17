# Ararat: Neo4j-Native Software-Defined DHG Workflow Orchestrator

[![Mojo version](https://img.shields.io/badge/Mojo-0.26.x-7d32a8.svg)](https://www.modular.com/mojo)
[![Research Parity](https://img.shields.io/badge/Research-100%25%20Parity-green.svg)](#research-parity)

**Ararat** is a general-purpose, high-performance orchestration framework for **Software-Defined Workflows (SDW)**. Built in the **Mojo** programming language and integrated natively with the **Neo4j** graph database, it leverages **Directed Hypergraphs (DHG)** to model and execute complex, distributed closed-loop systems (such as neuromodulation control systems).

---

## Core Philosophy

```mermaid
graph TD
    classDef control fill:#e1f5fe,stroke:#01579b,stroke-width:2px;
    classDef data fill:#e8f5e9,stroke:#2e7d32,stroke-width:2px;
    classDef database fill:#f3e5f5,stroke:#8e24aa,stroke-width:2px;
    
    subgraph Control_Plane ["Control Plane"]
        API["Northbound API<br>(Dynamic Hot-Swapping)"]
        Orchestrator["Stateless Ararat Orchestrator<br>(Mojo Engine)"]
        DB[("Neo4j Graph Database<br>(Shared State Machine)")]
        
        API == "Graph Mutation" ==> DB
        Orchestrator == "Cypher Polling / ACIDs" ==> DB
    end

    subgraph Data_Plane ["Data Plane (Service Agents)"]
        Sensing["Sensing Node"]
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

Ararat separates the **Control Plane** (Orchestration State & Rules) from the **Data Plane** (Service Execution), utilizing a database-driven architecture:

-   **Neo4j-Native Control**: The Directed Hypergraph workflow topology and execution states are stored directly in a Neo4j property graph.
-   **Stateless Mojo Orchestrators**: Multiple stateless, high-performance Mojo execution engines query and claim tasks atomically using Cypher queries, eliminating centralized state bottlenecks.
-   **Graph-Native Algorithms**: Performs topological operations (such as cycle checking and transitive downstream path pruning for fault isolation) directly in the database.
-   **Directed Hypergraphs (DHG)**: Natively supports complex topological patterns, including cycles, dicycles, and 1-to-many hyperedges.
-   **Dynamic Adaptability**: Real-time "Hot-Swap" of active workflow topologies by executing basic graph mutations on the Neo4j database, without restarting running orchestrators or service agents.

---

## Key Features

### Closed-Loop Support (Cycles)
Unlike traditional workflow engines (Nextflow, Snakemake) that are limited to Directed Acyclic Graphs, Ararat natively supports **Dicycles**. This is critical for biomedical control systems where continuous feedback loops (e.g., Plant Model $\leftrightarrow$ Optimizer) are the norm.

### Asynchronous "Thin Edges"
Supports both **Blocking (Synchronous)** and **Non-Blocking (Asynchronous)** signaling. "Thin Edges" allow nodes to continue execution while receiving fire-and-forget state updates, preventing bottlenecks in high-frequency data streams.

### Container-First Infrastructure
Built-in `ServiceLauncher` capable of orchestrating:
-   **Cloud-Native**: Dockerized microservices.
-   **HPC-Native**: Singularity (Apptainer) containers for research clusters.
-   **Local**: Standalone Mojo/Python scripts.

### Link-Aware Fine-Grained Placement
Implements network-aware service scheduling ([src/optimization/heuristics.mojo](file:///home/pradeeban/Ararat/src/optimization/heuristics.mojo#L14-L58)) that evaluates available CPU, memory, incident link latency, and total link bandwidth. On the 12-node European Core network, it identifies Paris (Node ID 1, a 4-degree transit hub) as the optimal edge placement in $<0.15\text{ ms}$.

### Multi-Trial Empirical QoE & Telemetry Grounding
Features an empirical 50-trial Monte Carlo evaluation ([src/sim/evaluation.mojo](file:///home/pradeeban/Ararat/src/sim/evaluation.mojo#L90-L135)) with stochastic channel jitter, demonstrating a **32.46% QoE stability improvement** ($6.38 \pm 0.03$ for Ararat vs $4.81 \pm 0.10$ for centralized baseline). Grounded in real closed-loop neuromodulation telemetry (240 KB/s raw data filtered locally into 0.8 KB/s biomarkers, $>99\%$ reduction).

### Multi-Daemon Concurrency Scaling & Baseline Models
Evaluates task claim throughput and dispatch latency across scaling numbers of concurrent stateless Mojo worker daemons (1 to 16 daemons: $0.85\text{ ms}$ to $1.45\text{ ms}$), compared against calibrated analytical baseline models of durable execution engines (**Temporal**) and stateful orchestrators (**Apache Airflow**).

### Parameter Sensitivity Analysis & Mininet Emulation
Includes parameter sweep engines evaluating core network cost savings ($26.67\%$ to $52.00\%$ savings across $w_b / w_c \in [0.1, 2.0]$) and an executable Mininet emulation script ([scripts/mininet_topo.py](file:///home/pradeeban/Ararat/scripts/mininet_topo.py)) enforcing Linux Traffic Control (`tc`) bandwidth and latency constraints.

---

## Project Structure

```text
Ararat/
├── src/
│   ├── core/           # DHG Primitives (Nodes, Hyperedges)
│   ├── controller/     # Logically Centralized & Neo4j Orchestrators
│   ├── infra/          # Container Launchers & YAML Parsers
│   ├── sim/            # Closed-loop case studies & evaluation engines
│   └── optimization/   # Resource, Bandwidth & Link-aware allocation heuristics
├── scripts/
│   ├── mininet_topo.py              # Executable Mininet 12-node network emulation script
│   ├── evaluation_metrics.csv       # Raw 50-trial empirical simulation metrics
│   ├── bayesian_optimizer.py        # Local Python node
│   ├── feature_extractor.py         # Biomarker extraction script
│   ├── stimulator.py                # Pulse generation script
│   ├── generate_plots.py            # 4-panel PDF figure generator
│   └── neuromod-pm/                 # Docker node (plant model)
│       ├── Dockerfile
│       └── plant_model.py
├── workflows/          # YAML-based DHG definitions
├── tests/              # Automated Python test suite (test_all.py)
├── setup.sh            # Idempotent environment setup
├── main.mojo           # CLI runner for custom user workflows
└── run_use_cases.mojo  # Verification suite running pre-defined research use cases
```

---

## Getting Started

### Installation & Setup

Ararat is managed using **Pixi**. Run the bundled setup script — it checks for
existing installations and skips any step that is already satisfied:

```bash
bash setup.sh
```

The script handles:
- Installing **Pixi** (if not already on `PATH`)
- Running `pixi install` to install Mojo and PyYAML (if not already solved)
- Building the **Docker image** `kathiravelulab/neuromod-pm:latest` (if not already present)
- Verifying the installation with `pixi run mojo --version`

> If you prefer to run steps manually, see [Tutorial.md](Tutorial.md#prerequisites).

### Running Predefined Use Cases & Multi-Daemon Benchmarks
To execute the bundled research use cases (Neuromodulation Control Loop, Dynamic Hot-Swap, Network-Aware Routing, Parameter Sensitivity Analysis, and Concurrency Baselines):

```bash
# Run the complete verification suite using Pixi
pixi run mojo run_use_cases.mojo
```

### Executing Automated Test Suite
To run the automated test suite verifying QoE math safety, YAML validation, launcher security, and plot generation:

```bash
pixi run python -m unittest discover -s tests -p "test_*.py"
```

### Executing Custom Workflows (CLI)
Ararat allows you to run any user-defined workflow YAML directly through the CLI:

```bash
# Run a custom workflow YAML definition
pixi run mojo main.mojo workflows/neuromodulation.yaml --iterations 5
```

### Reproducing Evaluation Experiments & Plots
To run the evaluation benchmarks and regenerate the exact 4-panel plot presented:

1. Execute the main evaluation simulation to produce raw CSV metrics:
   ```bash
   pixi run mojo run_use_cases.mojo
   ```
   This generates `evaluation_metrics.csv` in the `scripts/` directory.

2. Run the plot generator script to consume the CSV and output the 4-panel PDF figure:
   ```bash
   python3 scripts/generate_plots.py
   ```
   This outputs `evaluation_results.pdf` in the `scripts/` directory.

### Creating Custom Workflows

Ararat inherently focuses on zero-code deployments via declarative topologies natively in **YAML**, while also exposing its raw Mojo primitives programmatically.

For comprehensive instructions on how to design YAML schemas and inject hot-swaps using the native `WorkflowParser`, please refer to the **[Ararat User Guide](USER-GUIDE.md)**.



