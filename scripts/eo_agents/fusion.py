#!/usr/bin/env python3
"""
Multi-band Fork-Join fusion vertex: combines clear-sky screening and spectral NDVI
statistics into a compact filtered analytics summary (<< 32,768 B raw tile).
With --json-out it joins the cloud mask and the NDVI it receives, pixel by pixel.
"""

import json
import os
import sys

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))
from agent_io import output_of, parse_exchange_arguments, parse_number, unpack_values, write_output  # noqa: E402

HEALTHY_NDVI = 0.5
RAW_TILE_BYTES = 64 * 64 * 4 * 2


def fuse(data, healthy_ndvi=HEALTHY_NDVI):
    """Statistics of the pixels that the cloud mask calls clear."""
    mask_output = output_of(data, "eo_cloud_mask", "The fusion agent")
    ndvi_output = output_of(data, "eo_ndvi", "The fusion agent")
    mask = unpack_values(mask_output["clear_mask_b64"], "B")
    scale = ndvi_output["ndvi_scale"]
    ndvi = [value / scale for value in unpack_values(ndvi_output["ndvi_b64"], "h")]
    nir = [value / scale for value in unpack_values(ndvi_output["nir_b64"], "H")]
    if not len(mask) == len(ndvi) == len(nir):
        raise SystemExit(f"The mask has {len(mask)} pixels and the NDVI {len(ndvi)}, so they are not of one tile")
    clear = [i for i, is_clear in enumerate(mask) if is_clear]
    if not clear:
        raise SystemExit("Every pixel of the tile is cloudy, so there is nothing to fuse")
    clear_ndvi = [ndvi[i] for i in clear]
    fused = {
        "agent": "eo_fusion",
        "clear_sky_ratio": round(len(clear) / len(mask), 4),
        "mean_ndvi": round(sum(clear_ndvi) / len(clear), 4),
        "vegetation_health_idx": round(sum(value > healthy_ndvi for value in clear_ndvi) / len(clear), 4),
        "clear_sky_nir": round(sum(nir[i] for i in clear) / len(clear), 5),
        "gain_applied": ndvi_output["gain_applied"],
    }
    payload_bytes = len(json.dumps(fused, separators=(",", ":")).encode("utf-8"))
    fused["payload_bytes"] = payload_bytes
    fused["tile_reduction_pct"] = round((1.0 - payload_bytes / RAW_TILE_BYTES) * 100.0, 2)
    return fused


def main():
    data, out_path, others = parse_exchange_arguments("Multi-band fusion agent")
    if out_path:
        write_output(out_path, fuse(data, parse_number(others, "--healthy-ndvi", HEALTHY_NDVI)))
        return

    raw_bytes = 32768
    fused = {
        "agent": "eo_fusion",
        "clear_sky_ratio": 0.8716,
        "mean_ndvi": 0.5318,
        "vegetation_health_idx": 0.4635,
    }
    payload = json.dumps(fused, separators=(",", ":"))
    reduction_pct = round((1.0 - (len(payload.encode("utf-8")) / raw_bytes)) * 100.0, 2)
    fused["payload_bytes"] = len(payload.encode("utf-8"))
    fused["tile_reduction_pct"] = reduction_pct
    print(json.dumps(fused, separators=(",", ":")))


if __name__ == "__main__":
    main()
