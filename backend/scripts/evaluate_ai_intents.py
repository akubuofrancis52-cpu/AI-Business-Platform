#!/usr/bin/env python3
"""Run the offline bilingual fast-intent benchmark; never calls a provider."""
from __future__ import annotations
import argparse
import json
import sys
from collections import defaultdict
from pathlib import Path

BACKEND_DIR = Path(__file__).resolve().parents[1]
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from services.ai.agent import classify_message_fast


def evaluate(dataset_path: Path) -> dict:
    dataset = json.loads(dataset_path.read_text(encoding="utf-8"))
    rows = []
    by_class = defaultdict(lambda: {"total": 0, "correct": 0})
    for case in dataset["cases"]:
        actual = classify_message_fast(case["message"]) or "llm_required"
        expected = case["expected"]
        correct = actual == expected
        bucket = by_class[expected]
        bucket["total"] += 1
        bucket["correct"] += int(correct)
        rows.append({"id": case["id"], "expected": expected, "actual": actual, "correct": correct})
    total = len(rows)
    correct = sum(row["correct"] for row in rows)
    return {
        "dataset": dataset.get("dataset"),
        "version": dataset.get("version"),
        "total": total,
        "correct": correct,
        "accuracy": round(correct / total, 4) if total else 0.0,
        "by_expected_intent": {
            label: {**stats, "accuracy": round(stats["correct"] / stats["total"], 4) if stats["total"] else 0.0}
            for label, stats in sorted(by_class.items())
        },
        "failures": [row for row in rows if not row["correct"]],
    }


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--dataset", default=str(Path(__file__).resolve().parents[1] / "evaluation/intent_dataset_v1.json"))
    parser.add_argument("--output", help="Optional JSON report path")
    args = parser.parse_args()
    report = evaluate(Path(args.dataset))
    rendered = json.dumps(report, ensure_ascii=False, indent=2)
    print(rendered)
    if args.output:
        Path(args.output).write_text(rendered + "\n", encoding="utf-8")
