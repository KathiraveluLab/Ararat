#!/usr/bin/env python3
"""
Synthetic 4-band 16-bit multispectral Earth-Observation tile ingest agent.
Generates a 64x64x4 uint16 tile (32,768 raw bytes) and prints summary telemetry.
With --json-out it hands the tile over, recorded with the gain that the calibration agent asked for.
"""

import json
import math
import os
import struct
import sys

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))
from agent_io import outputs_of, parse_exchange_arguments, write_output  # noqa: E402
from tile import BANDS, encode_tile, record_tile  # noqa: E402


def ingest(data):
    """Records a tile. In the first round nothing has been calibrated yet, so the gain is 1."""
    calibrations = outputs_of(data, "eo_calibrate")
    gain = float(calibrations[0]["gain_factor"]) if calibrations else 1.0
    if not 0.1 <= gain <= 10.0:
        raise SystemExit(f"The requested gain {gain} is outside 0.1 to 10")
    samples = record_tile(gain)
    pixels = len(samples) // len(BANDS)
    return {
        "agent": "eo_ingest",
        "gain_applied": gain,
        "raw_bytes": 2 * len(samples),
        "band_means_dn": [round(sum(samples[i::len(BANDS)]) / pixels, 2) for i in range(len(BANDS))],
        **encode_tile(samples),
    }


def main():
    data, out_path, _ = parse_exchange_arguments("Earth-Observation tile ingest agent")
    if out_path:
        write_output(out_path, ingest(data), hidden=("tile_b64",))
        return

    width, height = 64, 64
    num_bands = 4  # Blue, Green, Red, NIR
    buf = bytearray()
    sums = [0, 0, 0, 0]
    for y in range(height):
        for x in range(width):
            blue = 1100 + ((x * 7 + y * 5) % 400)
            green = 1450 + ((x * 5 + y * 9) % 500)
            red = 980 + int(220.0 * (0.5 + 0.5 * math.sin(0.15 * x)))
            nir = 3400 + int(900.0 * (0.5 + 0.5 * math.cos(0.12 * y)))
            vals = (blue, green, red, nir)
            for idx, v in enumerate(vals):
                sums[idx] += v
            buf.extend(struct.pack("<4H", *vals))

    n_px = width * height
    out = {
        "agent": "eo_ingest",
        "tile_dims": [width, height, num_bands],
        "raw_bytes": len(buf),
        "band_means_dn": [round(s / n_px, 2) for s in sums],
    }
    print(json.dumps(out))


if __name__ == "__main__":
    main()
