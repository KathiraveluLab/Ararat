#!/usr/bin/env python3
"""
The synthetic multispectral tile that the Earth-Observation agents pass on to each other.

A tile holds uint16 digital numbers (DN), 10,000 DN being a reflectance of 1.0, with the four bands of
a pixel next to each other. The sensor under-reports by a fixed factor, which the calibration
agent has to find: ingest multiplies the readings by the gain that agent asked for.
"""

import math
import os
import sys

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))
from agent_io import pack_values, unpack_values  # noqa: E402

WIDTH = HEIGHT = 64
BANDS = ("blue", "green", "red", "nir")
DN_PER_REFLECTANCE = 10_000.0
SENSOR_RESPONSE = 0.92
# Mean clear-sky near-infrared reflectance of the scene, known from a ground station.
REFERENCE_NIR = 0.3855
CLOUDS = ((14.0, 18.0, 9.0), (47.0, 40.0, 11.0))  # center x, center y, radius


def scene_reflectance(x, y):
    """The true reflectance of a pixel: vegetation in stripes under two clouds."""
    bands = [
        0.045 + 0.010 * (((x * 7 + y * 5) % 40) / 40.0),
        0.070 + 0.012 * (((x * 5 + y * 9) % 50) / 50.0),
        0.098 + 0.022 * (0.5 + 0.5 * math.sin(0.15 * x)),
        0.340 + 0.090 * (0.5 + 0.5 * math.cos(0.12 * y)),
    ]
    for cx, cy, radius in CLOUDS:
        distance = math.hypot(x - cx, y - cy)
        if distance < radius:
            # Clouds are bright in every band and thin out towards their edge.
            cover = min(1.0, 1.6 * (1.0 - distance / radius) + 0.4)
            bands = [(1.0 - cover) * value + cover * 0.62 for value in bands]
    return bands


def record_tile(gain):
    """What the sensor delivers for the whole scene, multiplied by the calibration gain."""
    samples = []
    for y in range(HEIGHT):
        for x in range(WIDTH):
            for value in scene_reflectance(x, y):
                dn = round(value * SENSOR_RESPONSE * gain * DN_PER_REFLECTANCE)
                samples.append(max(0, min(65_535, dn)))
    return samples


def encode_tile(samples):
    return {"tile_dims": [WIDTH, HEIGHT, len(BANDS)], "tile_b64": pack_values(samples, "H")}


def decode_tile(output):
    """Returns the tile as one list of reflectances per band."""
    width, height, bands = output["tile_dims"]
    samples = unpack_values(output["tile_b64"], "H")
    if bands != len(BANDS) or len(samples) != width * height * bands:
        raise SystemExit(f"The tile has {len(samples)} samples, which does not fit its dimensions {output['tile_dims']}")
    return {name: [dn / DN_PER_REFLECTANCE for dn in samples[i::bands]] for i, name in enumerate(BANDS)}
