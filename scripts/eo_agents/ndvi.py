#!/usr/bin/env python3
"""
Spectral Normalized Difference Vegetation Index (NDVI) branch:
computes mean and peak NDVI = (NIR - Red) / (NIR + Red) across 64x64 pixels.
With --json-out it computes the index of the tile it receives and hands over every pixel.
"""

import json
import math
import os
import sys

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))
from agent_io import output_of, pack_values, parse_exchange_arguments, write_output  # noqa: E402
from tile import decode_tile  # noqa: E402

NDVI_SCALE = 10_000  # NDVI lies between -1 and 1, so scaled values fit in 16 bits.


def compute_ndvi(data):
    """The index per pixel. The cloud mask is applied by the fusion agent, which receives both."""
    tile = output_of(data, "eo_ingest", "The NDVI agent")
    bands = decode_tile(tile)
    index = []
    for red, nir in zip(bands["red"], bands["nir"]):
        total = nir + red
        index.append((nir - red) / total if total > 0 else 0.0)
    return {
        "agent": "eo_ndvi",
        "mean_ndvi": round(sum(index) / len(index), 4),
        "max_ndvi": round(max(index), 4),
        "min_ndvi": round(min(index), 4),
        "gain_applied": tile["gain_applied"],
        "ndvi_scale": NDVI_SCALE,
        "ndvi_b64": pack_values([round(value * NDVI_SCALE) for value in index], "h"),
        "nir_b64": pack_values([round(value * NDVI_SCALE) for value in bands["nir"]], "H"),
    }


def main():
    data, out_path, _ = parse_exchange_arguments("NDVI agent")
    if out_path:
        write_output(out_path, compute_ndvi(data), hidden=("ndvi_b64", "nir_b64"))
        return

    ndvi_vals = []
    for y in range(64):
        for x in range(64):
            red = 980.0 + 220.0 * (0.5 + 0.5 * math.sin(0.15 * x))
            nir = 3400.0 + 900.0 * (0.5 + 0.5 * math.cos(0.12 * y))
            ndvi_vals.append((nir - red) / (nir + red))
    out = {
        "agent": "eo_ndvi",
        "mean_ndvi": round(sum(ndvi_vals) / len(ndvi_vals), 4),
        "max_ndvi": round(max(ndvi_vals), 4),
        "min_ndvi": round(min(ndvi_vals), 4),
    }
    print(json.dumps(out))


if __name__ == "__main__":
    main()
