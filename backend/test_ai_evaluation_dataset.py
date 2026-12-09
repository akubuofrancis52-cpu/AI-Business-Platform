import json
from pathlib import Path

from services.ai.agent import classify_message_fast

DATASET = Path(__file__).parent / "evaluation" / "intent_dataset_v1.json"


def test_versioned_bilingual_intent_dataset_has_stable_accuracy():
    dataset = json.loads(DATASET.read_text(encoding="utf-8"))
    assert dataset["version"] == 1
    assert len(dataset["cases"]) >= 35
    assert {"English", "French", "Mixed", "Ambiguous"} <= {
        case["language"] for case in dataset["cases"]
    }

    failures = []
    for case in dataset["cases"]:
        actual = classify_message_fast(case["message"]) or "llm_required"
        if actual != case["expected"]:
            failures.append({
                "id": case["id"],
                "expected": case["expected"],
                "actual": actual,
            })
    assert not failures, json.dumps(failures, ensure_ascii=False, indent=2)


def test_offline_evaluator_reports_per_intent_and_language_metrics():
    from scripts.evaluate_ai_intents import evaluate

    report = evaluate(DATASET)
    assert report["total"] >= 35
    assert report["accuracy"] == 1.0
    assert "order" in report["by_expected_intent"]
    assert report["failures"] == []
    assert report["by_language"]["English"]["accuracy"] == 1.0
    assert report["by_language"]["French"]["accuracy"] == 1.0
    assert report["by_language"]["Mixed"]["accuracy"] == 1.0
