#!/usr/bin/env python3
"""
Cloud-mask screening branch for the federated EO analytics pipeline.
Computes deterministic synthetic cloud-pixel fraction and clear-sky mask ratio.
With --json-out it screens the tile it receives and hands over the mask.
"""

import json
import math
import os
import sys

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))
from agent_io import output_of, pack_values, parse_exchange_arguments, parse_number, write_output  # noqa: E402
from tile import decode_tile  # noqa: E402

# Vegetation and soil reflect little blue light, clouds reflect all bands alike.
MIN_CLOUD_BLUE = 0.12
MIN_CLOUD_WHITENESS = 0.35


def screen_clouds(data, min_blue=MIN_CLOUD_BLUE):
    """Marks each pixel of the tile as clear (1) or cloudy (0)."""
    bands = decode_tile(output_of(data, "eo_ingest", "The cloud mask agent"))
    mask = []
    for pixel in zip(*bands.values()):
        blue, brightest = pixel[0], max(pixel)
        cloudy = blue > min_blue and min(pixel) / brightest > MIN_CLOUD_WHITENESS
        mask.append(0 if cloudy else 1)
    clear_ratio = sum(mask) / len(mask)
    return {
        "agent": "eo_cloud_mask",
        "pixels_screened": len(mask),
        "cloud_fraction": round(1.0 - clear_ratio, 4),
        "clear_sky_ratio": round(clear_ratio, 4),
        "clear_mask_b64": pack_values(mask, "B"),
    }


def main():
    data, out_path, others = parse_exchange_arguments("Cloud mask screening agent")
    if out_path:
        write_output(out_path, screen_clouds(data, parse_number(others, "--min-blue", MIN_CLOUD_BLUE)), hidden=("clear_mask_b64",))
        return

    n_px = 64 * 64
    cloudy = 0
    for i in range(n_px):
        reflectance = 1100 + int(950.0 * (0.5 + 0.5 * math.sin(0.037 * i)))
        if reflectance > 1920:
            cloudy += 1
    cloud_frac = round(cloudy / n_px, 4)
    out = {
        "agent": "eo_cloud_mask",
        "pixels_screened": n_px,
        "cloud_fraction": cloud_frac,
        "clear_sky_ratio": round(1.0 - cloud_frac, 4),
    }
    print(json.dumps(out))


if __name__ == "__main__":
    main()
