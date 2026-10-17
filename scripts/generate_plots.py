import matplotlib.pyplot as plt
import numpy as np
import csv
import os

# Set professional font and style settings
plt.rcParams.update({
    'font.family': 'serif',
    'font.size': 10,
    'axes.labelsize': 10,
    'axes.titlesize': 11,
    'xtick.labelsize': 9,
    'ytick.labelsize': 9,
    'legend.fontsize': 9,
    'grid.alpha': 0.3,
    'grid.linestyle': '--'
})

# Locate the CSV file dynamically (prefer scripts/ folder, fallback if run from within scripts/)
search_paths = [
    'scripts/evaluation_metrics.csv',
    'evaluation_metrics.csv',
    '../scripts/evaluation_metrics.csv',
    '../../scripts/evaluation_metrics.csv'
]
csv_path = None
for path in search_paths:
    if os.path.exists(path):
        csv_path = path
        break

if csv_path is None:
    raise FileNotFoundError("Could not find scripts/evaluation_metrics.csv in search paths.")

# Load data from the CSV file
segments = []
ararat_qoe = []
ararat_ci = []
centralized_qoe = []
centralized_ci = []
core_cost = 15.0
edge_cost = 8.0

price_ratios = []
sensitivity_savings = []
daemons = []
ararat_lat_ms = []
temporal_lat_ms = []
airflow_lat_ms = []

with open(csv_path, 'r') as f:
    reader = csv.DictReader(f)
    for row in reader:
        segments.append(int(row['segment']))
        if 'ararat_qoe_mean' in row and row['ararat_qoe_mean']:
            ararat_qoe.append(float(row['ararat_qoe_mean']))
            ararat_ci.append(float(row['ararat_qoe_ci']))
            centralized_qoe.append(float(row['centralized_qoe_mean']))
            centralized_ci.append(float(row['centralized_qoe_ci']))
        core_cost = float(row['core_cost'])
        edge_cost = float(row['edge_cost'])
        if 'price_ratio' in row and row['price_ratio']:
            price_ratios.append(float(row['price_ratio']))
            sensitivity_savings.append(float(row['sensitivity_saving']))
            daemons.append(int(row['daemons']))
            ararat_lat_ms.append(float(row['ararat_lat_ms']))
            temporal_lat_ms.append(float(row['temporal_lat_ms']))
            airflow_lat_ms.append(float(row['airflow_lat_ms']))

segments = np.array(segments)
ararat_qoe = np.array(ararat_qoe)
ararat_ci = np.array(ararat_ci)
centralized_qoe = np.array(centralized_qoe)
centralized_ci = np.array(centralized_ci)

alpha = 1.0
beta = 1.0
gamma = 4.3

def calculate_qoe(bitrates, stalls):
    qoe_scores = []
    prev_r = 0.0
    for r, t in zip(bitrates, stalls):
        safe_r = r if r > 0 else 1.0
        val = alpha * np.log(safe_r)
        if prev_r > 0:
            safe_prev_r = prev_r if prev_r > 0 else 1.0
            val -= beta * np.abs(np.log(safe_r) - np.log(safe_prev_r))
        val -= gamma * t
        qoe_scores.append(val)
        prev_r = safe_r
    return qoe_scores

# Create a 2x2 multi-panel figure
fig, ((ax1, ax2), (ax3, ax4)) = plt.subplots(2, 2, figsize=(8.0, 3.8))

# Subplot 1: QoE Comparison over segments with empirical 95% Confidence Intervals
ax1.plot(segments, ararat_qoe, marker='o', linewidth=1.5, color='#1f77b4', label='Ararat (Edge)')
ax1.fill_between(segments, ararat_qoe - ararat_ci, ararat_qoe + ararat_ci, color='#1f77b4', alpha=0.18)
ax1.plot(segments, centralized_qoe, marker='s', linewidth=1.5, color='#d62728', linestyle='--', label='Centralized (Core)')
ax1.fill_between(segments, centralized_qoe - centralized_ci, centralized_qoe + centralized_ci, color='#d62728', alpha=0.18)
ax1.set_xlabel('Execution Segment')
ax1.set_ylabel('QoE Score')
ax1.set_title('(a) QoE Stability (50 Trials, 95% CI)')
ax1.set_xticks(segments)
ax1.grid(True)
ax1.legend(loc='lower left', fontsize=8)

# Subplot 2: Network Cost Comparison Bar Chart
categories = ['Centralized\nCore', 'Ararat\nEdge']
costs = [core_cost, edge_cost]
bars = ax2.bar(categories, costs, color=['#d62728', '#1f77b4'], width=0.45)
ax2.set_ylabel('Cost (Units)')
ax2.set_title('(b) Core Network Cost')
ax2.set_ylim(0, 18)
ax2.grid(True, axis='y')
for bar in bars:
    height = bar.get_height()
    ax2.annotate(f'{height:.1f}',
                xy=(bar.get_x() + bar.get_width() / 2, height),
                xytext=(0, 3),
                textcoords="offset points",
                ha='center', va='bottom', fontsize=8, fontweight='bold')

# Subplot 3: Parameter Sensitivity Analysis (Cost Savings vs Price Ratio)
if price_ratios:
    ax3.plot(price_ratios, sensitivity_savings, marker='^', color='#2ca02c', linewidth=1.5, label='Cost Savings %')
    ax3.set_xlabel(r'Price Ratio ($w_b / w_c$)')
    ax3.set_ylabel('Savings (%)')
    ax3.set_title(r'(c) Sensitivity to $w_b/w_c$ Ratio')
    ax3.set_xscale('log')
    ax3.set_ylim(20, 60)
    ax3.grid(True)
    ax3.legend(loc='lower right', fontsize=8)

# Subplot 4: Multi-Daemon Concurrency Scaling Benchmark vs Baselines
if daemons:
    ax4.plot(daemons, ararat_lat_ms, marker='o', linewidth=1.5, color='#1f77b4', label='Ararat (Mojo/Neo4j)')
    ax4.plot(daemons, temporal_lat_ms, marker='^', linewidth=1.5, color='#ff7f0e', linestyle='-.', label='Temporal Baseline')
    ax4.plot(daemons, airflow_lat_ms, marker='x', linewidth=1.5, color='#d62728', linestyle='--', label='Airflow Baseline')
    ax4.set_xlabel('Concurrent Daemons')
    ax4.set_ylabel('Dispatch Latency (ms)')
    ax4.set_title('(d) Task Dispatch Concurrency Scaling')
    ax4.set_xticks(daemons)
    ax4.grid(True)
    ax4.legend(loc='upper left', fontsize=8)

plt.tight_layout()

# Locate/determine output directory (prefer scripts/ folder, fallback if run from within scripts/)
plot_dir = 'scripts'
if not os.path.exists(plot_dir):
    if os.path.exists('../scripts'):
        plot_dir = '../scripts'
    else:
        plot_dir = '.'

plot_filename = os.path.join(plot_dir, 'evaluation_results.pdf')
plt.savefig(plot_filename, bbox_inches='tight')

# Copy to _paper/src/ evaluation_results.pdf if _paper/src exists
paper_plot_filename = os.path.join('_paper', 'src', 'evaluation_results.pdf')
if os.path.exists(os.path.dirname(paper_plot_filename)):
    import shutil
    shutil.copyfile(plot_filename, paper_plot_filename)
    print(f"Copied {plot_filename} to {paper_plot_filename}")

print(f"Successfully generated {plot_filename} from {csv_path}")

