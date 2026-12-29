#!/usr/bin/env python3
"""
Simulated multi-modal hazard sensor stream agent for Use Case 4.
With --json-out it samples a signal, configured by the node's json_input, and scores it for anomalies.
"""

import json
import math
import os
import random
import statistics
import sys

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))
from agent_io import parse_exchange_arguments, write_output  # noqa: E402

DEFAULTS = {"modality": "generic", "samples": 256, "noise": 0.2, "anomaly": 1.5, "seed": 0}


def read_settings(data):
    """The sensor's settings: the node's json_input over the defaults."""
    unknown = sorted(set(data or {}) - set(DEFAULTS))
    if unknown:
        raise SystemExit(f"Unknown sensor settings: {', '.join(unknown)}")
    settings = {**DEFAULTS, **(data or {})}
    if not 16 <= settings["samples"] <= 100_000 or settings["noise"] <= 0:
        raise SystemExit("A sensor needs 16 to 100000 samples and noise above 0")
    return settings


def sense(data):
    """
    The last quarter of the signal may hold an anomaly. The score says how far that window lies from
    the baseline before it, the confidence how clear the signal is over the noise.
    """
    settings = read_settings(data)
    rng = random.Random(settings["seed"])
    count = settings["samples"]
    onset = count - count // 4
    signal = [
        rng.gauss(0.0, settings["noise"]) + (settings["anomaly"] if i >= onset else 0.0) for i in range(count)
    ]
    baseline, window = signal[:onset], signal[onset:]
    spread = statistics.stdev(baseline)
    deviation = abs(statistics.fmean(window) - statistics.fmean(baseline)) / spread
    return {
        "agent": "multisource_sensor",
        "modality": settings["modality"],
        "samples": count,
        "deviation_sigma": round(deviation, 3),
        "anomaly_score": round(1.0 - math.exp(-deviation / 3.0), 4),
        "confidence": round(1.0 / (1.0 + spread), 4),
    }


def main():
    data, out_path, _ = parse_exchange_arguments("Hazard sensor agent")
    if out_path:
        write_output(out_path, sense(data))
        return

    role = sys.argv[1] if len(sys.argv) > 1 else "sensor_stream"
    payload = {
        "agent": "multisource_sensor",
        "role": role,
        "confidence": 0.94,
        "anomaly_score": 0.78,
        "payload_bytes": 4096,
    }
    print(json.dumps(payload, separators=(",", ":")))


if __name__ == "__main__":
    main()
