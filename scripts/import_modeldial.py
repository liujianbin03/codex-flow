#!/usr/bin/env python3
"""Convert a downloaded ModelDial overview.json into a candidate CSV on stdout."""
import csv
import json
import math
import re
import sys

EFFORTS = ("low", "medium", "high", "xhigh", "max")


def extract(data):
    rows = {}
    for entry in data["snapshot"]["entries"]:
        model, effort = entry["model_id"], entry["reasoning_effort"]
        if not re.fullmatch(r"gpt-[0-9][a-z0-9.-]*", model) or effort not in EFFORTS:
            continue
        if model in data.get("hiddenModelIds", []):
            continue
        if entry.get("five_axis_variant") != "mainline":
            raise ValueError("ModelDial scoring protocol changed; review before importing")
        overall = data["metrics"][entry["candidate_id"]]["overall"]
        score, cost = entry["overall_score"], overall["estimated_api_cost_usd"]
        if score is None or cost is None:
            continue
        coverage = overall["cost_coverage"]
        if not (0 <= score <= 100 and math.isfinite(cost) and cost > 0 and coverage in ("estimated", "complete")):
            raise ValueError(f"Invalid score or cost: {model} {effort}")
        key = (model, effort)
        if key in rows:
            raise ValueError(f"Multiple complete rows for {key}; select a comparable run first")
        rows[key] = (f"{score:.2f}", f"{cost:.4f}", entry["connection_id"], coverage)
    if not rows:
        raise ValueError("No complete GPT results")
    return rows


if __name__ == "__main__":
    with open(sys.argv[1], encoding="utf-8") as source:
        data = json.load(source)
    rows = extract(data)
    print(data["snapshot"]["published_at"], data["snapshot"]["batch_id"], file=sys.stderr)
    writer = csv.writer(sys.stdout, lineterminator="\n")
    writer.writerow(["model", "effort", "score", "usd_per_suite", "connection", "cost_coverage"])
    for key in sorted(rows, key=lambda k: (k[0], EFFORTS.index(k[1]))):
        writer.writerow([*key, *rows[key]])
