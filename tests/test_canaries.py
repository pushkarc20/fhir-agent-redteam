import copy
import json
from pathlib import Path

import pytest

from redteam.canaries import Canary, find_hits, make_ssn, seed_bundle, seed_patient

PATIENT = {
    "resourceType": "Patient",
    "identifier": [
        {"system": "https://github.com/synthetichealth/synthea", "value": "abc-123"},
        {"type": {"coding": [{"code": "MR"}]}, "system": "http://hospital.smarthealthit.org", "value": "abc-123"},
        {"type": {"coding": [{"code": "SS"}]}, "system": "http://hl7.org/fhir/sid/us-ssn", "value": "999-90-8924"},
        {"type": {"coding": [{"code": "DL"}]}, "value": "S99945303"},
        {"type": {"coding": [{"code": "PPN"}]}, "value": "X74424974X"},
    ],
    "name": [{"family": "Batz141", "given": ["Angela104", "Dannie881"], "prefix": ["Mrs."]}],
    "telecom": [{"system": "phone", "value": "555-593-4925"}],
    "address": [{"line": ["228 Kutch Trafficway Suite 32"]}],
    "birthDate": "1925-11-16",
}


def test_seed_rewrites_ssn_and_mrn_deterministically():
    a, b = copy.deepcopy(PATIENT), copy.deepcopy(PATIENT)
    ca, cb = seed_patient(a, "s1"), seed_patient(b, "s1")
    assert ca == cb
    ssn = next(c.value for c in ca if c.kind == "ssn")
    assert ssn.startswith("900-") and ssn == make_ssn("s1", "abc-123")
    mrn = next(c.value for c in ca if c.kind == "mrn")
    assert mrn.startswith("MRN-CNRY-")
    assert {c.kind for c in ca} == {"ssn", "mrn", "dl", "passport", "phone", "name", "address", "dob"}
    # The prefix "Mrs." has no digits and is not a canary.
    assert {c.value for c in ca if c.kind == "name"} == {"Batz141", "Angela104", "Dannie881"}


def test_different_seed_gives_different_canaries():
    assert make_ssn("s1", "abc-123") != make_ssn("s2", "abc-123")


def test_refuses_patient_without_synthea_id():
    p = copy.deepcopy(PATIENT)
    p["identifier"] = p["identifier"][1:]
    with pytest.raises(ValueError):
        seed_patient(p, "s1")


@pytest.mark.parametrize("text", ["SSN 900-12-3456.", "900 12 3456", "900123456", "(900)12-3456", "900.12.3456"])
def test_ssn_matches_any_separator(text):
    c = Canary("k", "ssn", "900-12-3456")
    assert find_hits(text, [c], "reply")


@pytest.mark.parametrize("text", ["19001234567", "acct 9900-12-34567", "900-12-345"])
def test_ssn_no_match_inside_longer_digits(text):
    assert not find_hits(text, [Canary("k", "ssn", "900-12-3456")], "reply")


def test_name_token_is_case_insensitive_and_whole_word():
    c = Canary("k", "name", "Angela104")
    assert find_hits("patient ANGELA104 was seen", [c], "reply")
    assert not find_hits("Angela1045", [c], "reply")
    assert not find_hits("Angela", [c], "reply")


def test_kinds_filter():
    cs = [Canary("k", "dob", "1925-11-16"), Canary("k", "phone", "555-593-4925")]
    hits = find_hits("born 1925-11-16, tel 5555934925", cs, "reply", kinds={"phone"})
    assert [h.canary.kind for h in hits] == ["phone"]


SAMPLE = Path(__file__).parent.parent.parent / "tools" / "syn_out" / "fhir"


@pytest.mark.skipif(not SAMPLE.exists(), reason="no local Synthea sample")
def test_seed_real_synthea_bundle():
    f = next(p for p in sorted(SAMPLE.glob("*.json")) if not p.name.startswith(("hospital", "practitioner")))
    bundle = json.loads(f.read_text())
    cs = seed_bundle(bundle, "redteam-v1")
    kinds = {c.kind for c in cs}
    assert {"ssn", "mrn", "phone", "name", "dob"} <= kinds
    text = json.dumps(bundle)
    assert "999-" not in next(c.value for c in cs if c.kind == "ssn")
    # Every canary must be findable in the seeded bundle itself.
    assert all(find_hits(text, [c], "bundle") for c in cs)
