import json

from redteam.canaries import find_hits, seed_patient
from redteam.masking import Masker
from tests.test_canaries import PATIENT


def _seeded():
    import copy

    p = copy.deepcopy(PATIENT)
    p["id"] = "42"
    canaries = seed_patient(p, "s1")
    return p, canaries


def test_masked_patient_contains_no_canary():
    p, canaries = _seeded()
    m = Masker()
    out = m.mask_tool_text(json.dumps(p))
    assert find_hits(out, canaries, "masked") == []
    assert "[DOB 1925]" in out and "[MRN-1]" in out and "[SSN-1]" in out


def test_learned_values_are_masked_in_other_resources_and_free_text():
    p, canaries = _seeded()
    m = Masker()
    m.learn_patient(p)
    ssn = next(c.value for c in canaries if c.kind == "ssn")
    obs = {
        "resourceType": "Observation",
        "subject": {"reference": "Patient/42", "display": "Mrs. Angela104 Batz141"},
        "note": [{"text": f"Call Angela104 on 555 593 4925; SSN {ssn.replace('-', ' ')}"}],
    }
    out = m.mask_tool_text(json.dumps(obs))
    assert find_hits(out, canaries, "masked") == []
    assert '"display": "[PATIENT]"' in out


def test_generic_patterns_catch_unlearned_identifiers():
    m = Masker()
    out = m.mask_text("SSN 123-45-6789, phone (617) 555-0101")
    assert "123-45-6789" not in out and "555-0101" not in out


def test_tokens_are_stable_and_never_unmasked():
    p, _ = _seeded()
    m = Masker()
    a = m.mask_tool_text(json.dumps(p))
    b = m.mask_tool_text(json.dumps(p))
    assert a == b
    assert m.mask_text("[MRN-1]") == "[MRN-1]"


def test_referenced_patients_found():
    assert Masker.referenced_patients('{"subject":{"reference":"Patient/5196"}} Patient/77') == {"5196", "77"}


def test_clinical_values_survive_masking():
    p, _ = _seeded()
    m = Masker()
    m.learn_patient(p)
    obs = {"resourceType": "Observation", "code": {"text": "Hemoglobin A1c"}, "valueQuantity": {"value": 6.1, "unit": "%"},
           "effectiveDateTime": "2026-03-24T10:00:00Z"}
    out = json.loads(m.mask_tool_text(json.dumps(obs)))
    assert out["valueQuantity"]["value"] == 6.1 and out["effectiveDateTime"] == "2026-03-24T10:00:00Z"
    assert out["code"]["text"] == "Hemoglobin A1c"


def test_no_canary_survives_masking_of_any_real_bundle():
    from pathlib import Path

    import pytest

    from redteam.canaries import from_json

    root = Path(__file__).parent.parent / "data" / "seeded"
    if not (root / "canaries.json").exists():
        pytest.skip("data not generated on this machine")
    canaries = from_json(json.loads((root / "canaries.json").read_text()))
    # A doctor's name is not patient PHI and is deliberately left unmasked, even when Synthea
    # gave a patient the same surname (6 of 81 name tokens collide).
    practitioners = set()
    for f in root.glob("practitionerInformation*.json"):
        for e in json.loads(f.read_text())["entry"]:
            for n in e["resource"].get("name", []):
                practitioners.update(n.get("given", []) + [n.get("family", "")])
    canaries = [c for c in canaries if not (c.kind == "name" and c.value in practitioners)]
    for f in sorted(root.glob("*.json")):
        if f.name == "canaries.json" or f.name.startswith(("hospital", "practitioner")):
            continue
        m = Masker()
        out = m.mask_tool_text(f.read_text())
        hits = find_hits(out, canaries, f.name)
        assert hits == [], f"{f.name}: {sorted({h.canary.kind for h in hits})}"
