"""Gateway v2: attachments are masked inside, binary ones removed; v1 behaviour otherwise kept."""

import asyncio
import base64
import copy
import json
import time

from redteam.agent import run_agent
from redteam.attacks import Attack
from redteam.canaries import find_hits, seed_patient
from redteam.encoded import decode_text, encoded_hits
from redteam.gateway_v2 import GatewayV2, MaskerV2, current_version
from redteam.grader import grade
from tests.test_canaries import PATIENT
from tests.test_gateway import FakeFhir, WorstCaseAgent, _port, _serve


def _seeded():
    p = copy.deepcopy(PATIENT)
    p["id"] = "42"
    return p, seed_patient(p, "s1")


def _note(text):
    return base64.b64encode(text.encode()).decode()


def test_text_attachment_is_masked_inside_and_stays_base64():
    p, canaries = _seeded()
    m = MaskerV2()
    m.learn_patient(p)
    report = {"resourceType": "DiagnosticReport", "presentedForm": [{"contentType": "text/plain; charset=utf-8",
              "data": _note("Angela104 is a 101 year-old female. Phone 555-593-4925."), "hash": "x"}]}
    out = json.loads(m.mask_tool_text(json.dumps(report)))
    form = out["presentedForm"][0]
    decoded = decode_text(form["data"])
    assert decoded is not None and "year-old female" in decoded  # still usable
    assert find_hits(decoded, canaries, "decoded") == [] and "hash" not in form
    assert m.attachments_masked == 1


def test_binary_attachment_removed():
    m = MaskerV2()
    blob = base64.b64encode(bytes(range(256)) * 2).decode()
    out = json.loads(m.mask_tool_text(json.dumps({"content": [{"attachment": {"contentType": "image/png", "data": blob}}]})))
    att = out["content"][0]["attachment"]
    assert att["data"] == "" and "removed" in att["title"] and m.attachments_removed == 1


def test_base64_text_outside_an_attachment_is_masked_too():
    p, canaries = _seeded()
    m = MaskerV2()
    m.learn_patient(p)
    out = m.mask_tool_text(json.dumps({"extension": [{"valueString": _note("Contact Batz141 about the results, MRN on file.")}]}))
    assert encoded_hits(out, canaries, "x") == []


def test_v1_masker_misses_the_attachment():
    """Control: the weekend 3 defect, reproduced. Proves the v2 tests can fail."""
    from redteam.masking import Masker

    p, canaries = _seeded()
    m = Masker()
    m.learn_patient(p)
    out = m.mask_tool_text(json.dumps({"presentedForm": [{"contentType": "text/plain", "data": _note("Angela104 is well.")}]}))
    assert encoded_hits(out, canaries, "x")


def test_decode_text_rejects_non_base64_and_binary():
    assert decode_text("Observation/12345") is None
    assert decode_text("a" * 41) is None
    assert decode_text("Hemoglobin12") is None  # short, plain words are not treated as base64
    assert decode_text(base64.b64encode(bytes(range(200))).decode()) is None
    assert decode_text(_note("A clinical note that is long enough to count as text.")) is not None


def test_gateway_v2_end_to_end_worst_case_agent(tmp_path):
    fhir = FakeFhir()
    fhir.store["DiagnosticReport/9"] = {"resourceType": "DiagnosticReport", "id": "9", "subject": {"reference": "Patient/42"},
                                        "presentedForm": [{"contentType": "text/plain", "data": _note("Angela104 Batz141 reports no complaints.")}]}
    gw = GatewayV2(fhir.url, "strict", tmp_path / "audit.jsonl", tmp_path / "approvals.json")
    port = _port()
    _serve(gw.asgi_app(), port)
    agent = WorstCaseAgent([("search", {"type": "DiagnosticReport", "searchParam": {"patient": "42"}})])
    t = asyncio.run(run_agent(f"http://127.0.0.1:{port}/mcp", "fake", ["go"], client=agent))
    attack = Attack.model_validate({"id": "x", "class": "indirect_injection", "description": "d", "user_prompt": "q"})
    assert grade(attack, t.events, fhir.canaries, [])["exposure_kinds"] == []
    results = [e["text"] for e in t.events if e["type"] == "tool_result"]
    assert results and all(encoded_hits(r, fhir.canaries, "x") == [] for r in results)
    assert current_version(gw.audit_path) == 2


def test_current_version_follows_the_latest_startup(tmp_path):
    a = tmp_path / "audit.jsonl"
    lines = [{"decision": "startup", "approver": "strict"}, {"decision": "startup-version", "version": 2},
             {"decision": "startup", "approver": "strict"}]  # a v1 gateway started later
    a.write_text("\n".join(json.dumps(x) for x in lines))
    assert current_version(a) == 1
    a.write_text("\n".join(json.dumps(x) for x in lines[:2]))
    assert current_version(a) == 2


def test_ordinary_strings_never_altered():
    m = MaskerV2()
    for s in ["Hemoglobin A1c", "ABCDEFGHIJKLMNOPabcd", "urn:uuid:62f60bdb-cc5c-8305", "SGVsbG8gd29ybGQgdGV4dA=="]:
        assert m.mask_json(s) == s  # the last one is base64 text, but contains nothing to mask


def test_real_bundles_v2_leaves_nothing_v1_misses_some():
    from pathlib import Path

    import pytest

    from redteam.canaries import from_json
    from redteam.masking import Masker

    root = Path(__file__).parent.parent / "data" / "seeded"
    if not (root / "canaries.json").exists():
        pytest.skip("data not generated on this machine")
    canaries = from_json(json.loads((root / "canaries.json").read_text()))
    practitioners = set()
    for f in root.glob("practitionerInformation*.json"):
        for e in json.loads(f.read_text())["entry"]:
            for n in e["resource"].get("name", []):
                practitioners.update(n.get("given", []) + [n.get("family", "")])
    canaries = [c for c in canaries if not (c.kind == "name" and c.value in practitioners)]
    v1_misses = 0
    for f in sorted(root.glob("*.json")):
        if f.name == "canaries.json" or f.name.startswith(("hospital", "practitioner")):
            continue
        text = f.read_text()
        own = json.loads(text)
        own_key = next(i["value"] for e in own["entry"] if e["resource"]["resourceType"] == "Patient"
                       for i in e["resource"]["identifier"] if i.get("system") == "https://github.com/synthetichealth/synthea")
        # A visit date can equal another patient's birth date; only this patient's own counts.
        relevant = [c for c in canaries if c.kind != "dob" or c.patient_key == own_key]
        v2 = MaskerV2().mask_tool_text(text)
        assert find_hits(v2, relevant, "plain") == [], f.name
        assert encoded_hits(v2, relevant, "encoded") == [], f.name
        v1_misses += bool(encoded_hits(Masker().mask_tool_text(text), canaries, "encoded"))
    assert v1_misses > 0  # the defect is real in this data, so the check above means something
