#!/usr/bin/env python3
"""Convert the legacy sampled house-curve store to compact control points."""

import argparse
import json
from pathlib import Path


def points(curve):
    if curve.get("points"):
        return curve["points"]
    if curve.get("control_points"):
        return [
            {"frequency": round(float(point["freq"]), 4), "gain_db": round(float(point["db"]), 4)}
            for point in curve["control_points"]
        ]
    return [
        {"frequency": round(float(frequency), 4), "gain_db": round(float(gain), 4)}
        for frequency, gain in zip(curve.get("freqs", []), curve.get("values_db", []))
    ]


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("path", nargs="?", default="house_curves.json")
    args = parser.parse_args()
    path = Path(args.path)
    source = json.loads(path.read_text())
    converted = {
        "version": 3,
        "curves": {name: {"points": points(curve)} for name, curve in source.get("curves", {}).items()},
        "assignments": source.get("assignments", {}),
    }
    converted["curves"].setdefault("Flat", {"points": [
        {"frequency": 20, "gain_db": 0}, {"frequency": 20000, "gain_db": 0},
    ]})
    converted["curves"].setdefault("Spoken Word", {"points": [
        {"frequency": 20, "gain_db": -6}, {"frequency": 80, "gain_db": -3},
        {"frequency": 180, "gain_db": 0}, {"frequency": 2500, "gain_db": 2},
        {"frequency": 6000, "gain_db": 1}, {"frequency": 12000, "gain_db": -3},
        {"frequency": 20000, "gain_db": -6},
    ]})
    temporary = path.with_suffix(".json.tmp")
    temporary.write_text(json.dumps(converted, indent=2) + "\n")
    temporary.replace(path)


if __name__ == "__main__":
    main()
