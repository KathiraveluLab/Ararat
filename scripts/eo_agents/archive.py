#!/usr/bin/env python3
"""
Asynchronous STAC-style metadata archive branch triggered over an async thin edge.
Produces a compact SHA-256 catalog digest decoupled from the critical path.
With --json-out it catalogs the tile it receives, with the digest of the tile's bytes.
"""

import base64
import hashlib
import json
import os
import sys

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))
from agent_io import output_of, parse_exchange_arguments, write_output  # noqa: E402
from tile import BANDS  # noqa: E402


def catalog(data):
    """A catalog entry that lets a reader check a copy of the tile."""
    tile = output_of(data, "eo_ingest", "The archive agent")
    raw = base64.b64decode(tile["tile_b64"], validate=True)
    if len(raw) != tile["raw_bytes"]:
        raise SystemExit(f"The tile has {len(raw)} bytes, but {tile['raw_bytes']} were announced")
    width, height, _ = tile["tile_dims"]
    return {
        "agent": "eo_archive",
        "catalog_mode": "async_thin_edge",
        "stac_digest": hashlib.sha256(raw).hexdigest(),
        "stac_item": {
            "id": "sentinel-2a-T06VUN",
            "proj:code": "EPSG:32606",
            "proj:shape": [height, width],
            "file:size": len(raw),
            "gain_applied": tile["gain_applied"],
            "band_means_dn": dict(zip(BANDS, tile["band_means_dn"])),
        },
    }


def main():
    data, out_path, _ = parse_exchange_arguments("Tile archive agent")
    if out_path:
        write_output(out_path, catalog(data))
        return

    catalog_entry = "sentinel-2a|tile=T06VUN|bands=B02,B03,B04,B08|crs=EPSG:32606"
    digest = hashlib.sha256(catalog_entry.encode("utf-8")).hexdigest()[:16]
    out = {
        "agent": "eo_archive",
        "catalog_mode": "async_thin_edge",
        "stac_digest": digest,
    }
    print(json.dumps(out))


if __name__ == "__main__":
    main()
