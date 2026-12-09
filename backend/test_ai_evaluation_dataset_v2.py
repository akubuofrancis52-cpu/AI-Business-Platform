import json
from pathlib import Path

DATASET = Path(__file__).parent / "evaluation" / "intent_dataset_v2.json"
VALID = {"chat", "off_topic", "order", "modify_order", "cancel_order", "menu_search", "restaurant_info", "recommendation", "feedback", "llm_required"}

def test_expanded_intent_dataset_is_balanced_and_well_formed():
    dataset = json.loads(DATASET.read_text(encoding="utf-8"))
    cases = dataset["cases"]
    assert dataset["version"] == 2
    assert len(cases) == 200
    assert {c["language"] for c in cases} == {"English", "French"}
    assert sum(c["language"] == "English" for c in cases) == 100
    assert sum(c["language"] == "French" for c in cases) == 100
    assert {c["expected"] for c in cases} == VALID
    assert len({c["id"] for c in cases}) == 200
    assert len({c["message"] for c in cases}) == 200
    assert all(c["message"].strip() for c in cases)
    assert all(c["expected"] in VALID for c in cases)
    assert all(c["language"] in {"English", "French"} for c in cases)
