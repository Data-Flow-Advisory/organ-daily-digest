#!/usr/bin/env python3
"""Example usage of the daily-digest dispatch decision organ.

Demonstrates feeding a set of digest subscriptions + a reference instant and
getting back the dispatch decision (which subscriptions are due to send now,
which are skipped and why).
"""
import json
import sys
from pathlib import Path

# Add parent directory to path for organ import
sys.path.insert(0, str(Path(__file__).parent.parent))

from organ import decide  # noqa: E402

# All sample states are authored relative to this fixed instant so the demo
# output is stable. 2026-06-11 09:30 UTC.
NOW = "2026-06-11T09:30:00+00:00"


def main():
    for title, fname in (
        ("ALL DUE", "all_due_state.json"),
        ("NONE DUE", "none_due_state.json"),
        ("MIXED FLEET", "mixed_state.json"),
    ):
        print("=" * 60)
        print(f"EXAMPLE: {title}")
        print("=" * 60)
        with open(Path(__file__).parent / fname) as f:
            state = json.load(f)
        result = decide(state, {"now_utc": NOW})
        print_decision(result)
        print()

    print("=" * 60)
    print("EXAMPLE: EMPTY STATE (fail-safe)")
    print("=" * 60)
    print_decision(decide({}, {"now_utc": NOW}))


def print_decision(result: dict) -> None:
    output = result["output"]
    print(f"\nOverall: {output['overall'].upper()}")
    print(f"Confidence: {result['self_metric']['confidence']:.0%}")
    print(f"Anchored to: {output['now_utc']}")
    print(f"\n{result['rationale']}")

    summary = output["summary"]
    print(
        f"\nSummary: due={summary['due']} skipped={summary['skipped']} "
        f"subscriptions={summary['subscriptions']} malformed={summary['malformed']}"
    )

    if output["due"]:
        print("\nDue now:")
        for d in output["due"]:
            print(f"  - #{d['id']} {d['scope']} → {d['recipient_email']} "
                  f"({d['reason']})")
    if output["skipped"]:
        print("\nSkipped:")
        for d in output["skipped"]:
            print(f"  - #{d['id']} {d['scope']} ({d['reason']})")


if __name__ == "__main__":
    main()
