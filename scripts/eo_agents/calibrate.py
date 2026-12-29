#!/usr/bin/env python3
"""
Radiometric calibration feedback node: computes closed-loop gain adjustment
prior to resetting the cyclic Earth-Observation pipeline for the next tile pass.
With --json-out it compares the fused result with the ground reference and corrects the ingest gain.
"""

import json
import os
import sys

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))
from agent_io import output_of, parse_exchange_arguments, write_output  # noqa: E402
from tile import REFERENCE_NIR  # noqa: E402

TOLERANCE = 0.002


def calibrate(data):
    """
    The gain for the next tile. It builds on the gain this tile was recorded with, so the loop
    settles instead of applying the same correction again.
    """
    fused = output_of(data, "eo_fusion", "The calibration agent")
    observed = float(fused["clear_sky_nir"])
    if observed <= 0:
        raise SystemExit("The clear pixels reflect no near-infrared light, so no gain can correct them")
    error = observed / REFERENCE_NIR - 1.0
    settled = abs(error) <= TOLERANCE
    gain = fused["gain_applied"] if settled else fused["gain_applied"] / (1.0 + error)
    return {
        "agent": "eo_calibrate",
        "observed_nir": observed,
        "reference_nir": REFERENCE_NIR,
        "relative_error": round(error, 5),
        "gain_factor": round(gain, 5),
        "feedback_status": "CALIBRATED" if settled else "ADJUSTING",
    }


def main():
    data, out_path, _ = parse_exchange_arguments("Radiometric calibration agent")
    if out_path:
        write_output(out_path, calibrate(data))
        return

    target_reflectance = 0.4800
    observed = 0.4635
    gain_correction = round(target_reflectance / observed, 4)
    out = {
        "agent": "eo_calibrate",
        "gain_factor": gain_correction,
        "feedback_status": "CYCLE_READY",
    }
    print(json.dumps(out))


if __name__ == "__main__":
    main()
