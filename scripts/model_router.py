#!/usr/bin/env python3
"""Pick a measured GPT configuration for a Codex task. No benchmark network calls."""
import argparse
import csv
import json
import math
import os
import subprocess
from pathlib import Path

REFERENCES = Path(__file__).resolve().parent.parent / "references"
AUTO_EFFORTS = ("low", "medium", "high")
EFFORTS = (*AUTO_EFFORTS, "xhigh", "max", "ultra", "persistent")
# Gemini classifies the work remaining after planning. Missing context stays standard.
TASKS = {
    "simple": "mechanical edit or targeted lookup",
    "guided": "verified files, contracts, edge cases and acceptance checks, no unresolved risk",
    "standard": "routine autonomous implementation or broad research",
    "multi_step": "several local decisions and test iterations",
    "complex": "cross-module interactions, high risk, diagnosis or review (Astra medium)",
    "hard": "legacy alias for complex, also Astra medium",
}
TASK_CLASSES = tuple(TASKS)
PHASE_CLASSES = {
    "research": ("simple", "standard"),
    "review": ("complex", "hard"),
    "exec": TASK_CLASSES,
    "resume": TASK_CLASSES,
}
ASTRA = "gpt-6.3-astra"
# Independent floors for each suite. Guided falls back to routine execution.
FLOORS = {
    "aa-codex": {"simple": 34, "standard": 45, "multi_step": 47, "complex": 49},
    "modeldial": {"simple": 19, "standard": 50, "multi_step": 55, "complex": 60},
}
FALLBACK_CLASS = {"guided": "standard", "hard": "complex"}


def _measured(source, unit, eligible):
    """Return one complete observation per eligible configuration in this suite."""
    options = {}
    path = REFERENCES / f"{source}.csv"
    if not path.is_file():
        return options
    with path.open(encoding="utf-8", newline="") as f:
        for row in csv.DictReader(f):
            pair = (row["model"], row["effort"])
            if pair not in eligible or not row["score"] or not row[unit]:
                continue
            try:
                score, cost = float(row["score"]), float(row[unit])
            except ValueError:
                continue
            if not (0 <= score <= 100 and math.isfinite(cost) and cost > 0):
                continue
            result = dict(model=pair[0], effort=pair[1], source=source, score=score)
            result[unit] = cost
            if source == "modeldial":
                result.update(connection=row["connection"], cost_coverage=row["cost_coverage"])
            options[pair] = result
    return options


def select_route(task_class, available, model=None, effort=None, phase="exec"):
    """available is a set of visible (model, effort) pairs or None on catalog failure."""
    if task_class not in PHASE_CLASSES[phase]:
        raise ValueError(f"Invalid task_class for {phase}: {task_class}")
    route = {"task_class": task_class, "model": model, "effort": effort}
    if model or effort:
        route["pinned"] = {k: v for k, v in (("model", model), ("effort", effort)) if v}
    manual = bool(model and effort)
    if manual:
        available = {(model, effort)}
    policy = FALLBACK_CLASS.get(task_class, task_class)
    if policy == "complex":
        route["effort"] = effort or "medium"
        if not model and route["effort"] == "medium":
            # Respect the requested pair even when a catalog is stale or incomplete.
            # Never switch to Sol or a higher effort behind the caller's back.
            pair = (ASTRA, "medium")
            evidence = _measured("aa-codex", "usd_per_task", {pair}).get(pair, {})
            reason = "complex_execution"
            if available is None:
                reason = "catalog_unavailable"
            elif pair not in available:
                reason = "astra_medium_unavailable"
            return {**route, "model": ASTRA, **evidence, "reason": reason}
    if available is None:
        return dict(route, reason="catalog_unavailable")

    levels = (route["effort"],) if route["effort"] else AUTO_EFFORTS
    eligible = {(m, e) for m, e in available
                if m.startswith("gpt-") and (not model or m == model) and e in levels
                and (effort or not (m.endswith("-astra") and e == "high"))}
    fallback = None
    for source, unit in (("aa-codex", "usd_per_task"), ("modeldial", "usd_per_suite")):
        if not eligible:
            break
        options = _measured(source, unit, eligible)
        if not options:
            continue
        if manual:
            return dict(route, **options[model, effort], reason="manual")
        # Under a verified plan, require evidence from both suites, never a blended score.
        if source == "aa-codex" and task_class == "guided":
            pair = (ASTRA, "low")
            primary = options.get(pair)
            if primary and primary["score"] >= FLOORS[source]["simple"]:
                second = _measured("modeldial", "usd_per_suite", {pair}).get(pair)
                if second and second["score"] >= FLOORS["modeldial"]["complex"]:
                    return dict(route, **primary, reason="guided_execution",
                                modeldial_score=second["score"])
        floor = FLOORS[source][policy]
        qualified = [r for r in options.values() if r["score"] >= floor]
        if qualified:
            best = min(qualified, key=lambda r: (r[unit], -r["score"]))
            return dict(route, **best, target=floor, reason="cheapest_meeting_target")
        if not fallback:
            best = min(options.values(), key=lambda r: (-r["score"], r[unit]))
            fallback = dict(route, **best, target=floor, reason="below_target")
        # Never relabel a failed primary result using an easier secondary threshold.
        eligible.difference_update(options)
    return fallback or dict(route, reason="manual" if manual else "no_measured_pair")


def cli_catalog():
    try:
        result = subprocess.run(
            [os.environ.get("CODEX_BIN") or "codex", "debug", "models"],
            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            timeout=8, check=True,
        )
        return {
            (m["slug"], e["effort"])
            for m in json.loads(result.stdout)["models"] if m.get("visibility") == "list"
            for e in m["supported_reasoning_levels"]
        }
    except (OSError, subprocess.SubprocessError, ValueError, KeyError, TypeError, AttributeError):
        return None


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("task_class", choices=TASK_CLASSES, nargs="?", default="standard")
    parser.add_argument("--model")
    parser.add_argument("--effort", choices=EFFORTS)
    parser.add_argument("--phase", choices=tuple(PHASE_CLASSES), default="exec")
    parser.add_argument("--shell", action="store_true", help=argparse.SUPPRESS)
    args = parser.parse_args()
    if args.task_class not in PHASE_CLASSES[args.phase]:
        parser.error(f"Invalid task_class for {args.phase}: {args.task_class}")
    available = None if args.model and args.effort else cli_catalog()
    route = select_route(args.task_class, available, args.model, args.effort, args.phase)
    if args.shell:
        # Bash 3.2 reads the two arguments literally. Never evaluate generated shell code.
        for field in ("model", "effort"):
            value = route[field] or ""
            if "\n" in value or "\r" in value:
                parser.error(f"Invalid {field}")
            print(value)
    print(json.dumps(route, separators=(",", ":")))


if __name__ == "__main__":
    main()
