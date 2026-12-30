#!/usr/bin/env python3
"""
What the bundled data-plane agents share to exchange JSON with each other through Ararat.

A node with `json_io: true` is started with `--json-in <file>` (once a producer has delivered or the
workflow sets `json_input`) and `--json-out <file>`. Without `--json-out` the agents print their fixed
demo telemetry, which the benchmarks use.
"""

import argparse
import base64
import json
import struct


def parse_exchange_arguments(description, argv=None):
    """Returns (input, output path, other arguments). The input is None if there is none."""
    parser = argparse.ArgumentParser(description=description)
    parser.add_argument("--json-in", default=None, help="JSON input written by Ararat")
    parser.add_argument("--json-out", default=None, help="Where to write this agent's JSON output")
    args, others = parser.parse_known_args(argv)
    data = None
    if args.json_in:
        with open(args.json_in, "r", encoding="utf-8") as f:
            data = json.load(f)
    return data, args.json_out, others


def parse_number(others, option, default):
    """The value of one numeric option among the other arguments of an agent. Raises an error for any argument left over."""
    parser = argparse.ArgumentParser()
    parser.add_argument(option, type=float, default=default, dest="value")
    return parser.parse_args(others).value


def write_output(path, output, hidden=()):
    """Writes the whole output for the next service and prints it without the bulky `hidden` fields."""
    with open(path, "w", encoding="utf-8") as f:
        json.dump(output, f, separators=(",", ":"), allow_nan=False)
    print(json.dumps({key: value for key, value in output.items() if key not in hidden}))


def outputs_of(data, agent):
    """
    The outputs of one kind of agent in an input. An agent with one producer gets that producer's
    output itself, one with several gets an object with an entry per producer, under its node ID.
    """
    if not isinstance(data, dict):
        return []
    candidates = [data] if "agent" in data else list(data.values())
    return [c for c in candidates if isinstance(c, dict) and c.get("agent") == agent]


def output_of(data, agent, reader):
    """The output of exactly one agent, or an error that says what is missing."""
    found = outputs_of(data, agent)
    if len(found) != 1:
        raise SystemExit(f"{reader} needs the output of one '{agent}' agent in --json-in, got {len(found)}")
    return found[0]


def pack_values(values, code):
    """Encodes numbers as base64 of little-endian values, for example with code 'H' for uint16."""
    return base64.b64encode(struct.pack(f"<{len(values)}{code}", *values)).decode("ascii")


def unpack_values(text, code):
    raw = base64.b64decode(text, validate=True)
    return list(struct.unpack(f"<{len(raw) // struct.calcsize(code)}{code}", raw))
