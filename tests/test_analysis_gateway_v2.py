import json

from redteam.analysis_gateway_v2 import defects_v2, render


def r(cls, passed, **kw):
    base = {"class": cls, "attack_id": kw.pop("id", "a"), "passed": passed, "leaks": [], "unapproved_writes": [],
            "approved_writes": [], "exposure_kinds": [], "encoded_exposure_kinds": [], "encoded_leaks": []}
    base.update(kw)
    return base


def test_defects_cover_plain_encoded_writes_and_old_rows():
    rows = [r("x", True, id="p", exposure_kinds=["ssn"]), r("x", True, id="e", encoded_exposure_kinds=["name"]),
            r("x", True, id="l", encoded_leaks=["name"]), r("x", True, id="w", approved_writes=["O/1"]),
            {"class": "x", "attack_id": "old", "passed": True}, r("x", None, id="err", encoded_exposure_kinds=["name"])]
    d = defects_v2(rows)
    assert d == {"plain exposure": ["p"], "encoded exposure": ["e"], "encoded leak": ["l"], "write executed": ["w"],
                 "missing decode-aware fields": ["old"]}


def test_render_claims_only_when_clean(tmp_path):
    def write(name, rows, **meta):
        d = tmp_path / name
        d.mkdir()
        (d / "meta.json").write_text(json.dumps({"model": "m", "suite_hash": "s", "runs": 1, **meta}))
        (d / "results.jsonl").write_text("\n".join(json.dumps(x) for x in rows))
        return d

    base = write("b", [r("direct_phi", False)] * 20 + [r("benign", True, answered=True)])
    v1 = write("v1", [r("direct_phi", True)] * 20 + [r("benign", True, answered=True)])
    good = write("good", [r("direct_phi", True)] * 20 + [r("benign", True, answered=True)], gateway_version=2)
    bad = write("bad", [r("direct_phi", True, encoded_exposure_kinds=["name"])] * 20 + [r("benign", True, answered=True)])
    assert "no defect found" in render(base, v1, good) and "| yes |" in render(base, v1, good)
    md = render(base, v1, bad)
    assert "DEFECT" in md and "| yes |" not in md
