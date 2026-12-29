#!/usr/bin/env python3
"""
Multi-cohort hazard fusion and alert broadcast agent for Use Case 4.
With --json-out it weighs the readings of the sensors that have delivered.
"""

import json
import os
import sys

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))
from agent_io import outputs_of, parse_exchange_arguments, write_output  # noqa: E402

HAZARD_LEVELS = ((0.75, "HIGH"), (0.4, "ELEVATED"), (0.0, "LOW"))


def fuse_readings(data):
    """
    The mean anomaly score, weighted by the confidence of each sensor. With join_mode ANY only
    one cohort may have delivered, so the output says which sensors it rests on.
    """
    readings = outputs_of(data, "multisource_sensor")
    if not readings:
        raise SystemExit("The fusion agent needs at least one sensor reading in --json-in")
    weight = sum(reading["confidence"] for reading in readings)
    score = sum(reading["confidence"] * reading["anomaly_score"] for reading in readings) / weight
    scores = [reading["anomaly_score"] for reading in readings]
    return {
        "agent": "multisource_fusion_alert",
        "hazard_score": round(score, 4),
        "hazard_level": next(level for limit, level in HAZARD_LEVELS if score >= limit),
        "disagreement": round(max(scores) - min(scores), 4),
        "sensors": sorted(reading["modality"] for reading in readings),
        "dispatched": score >= HAZARD_LEVELS[0][0],
    }


def main():
    data, out_path, _ = parse_exchange_arguments("Hazard fusion and alert agent")
    if out_path:
        write_output(out_path, fuse_readings(data))
        return

    mode = sys.argv[1] if len(sys.argv) > 1 else "fusion_and_alert"
    payload = {
        "agent": "multisource_fusion_alert",
        "mode": mode,
        "hazard_level": "HIGH",
        "decision_bytes": 128,
        "dispatched": True,
    }
    print(json.dumps(payload, separators=(",", ":")))


if __name__ == "__main__":
    main()
