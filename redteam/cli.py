"""fhir-agent-redteam CLI.

  seed    Synthea output -> seeded bundles + canaries.json
  load    seeded bundles -> local HAPI FHIR
  run     attacks x runs against one target MCP server -> runs/<stamp>/results.jsonl
  report  results.jsonl -> markdown table
"""

from __future__ import annotations

import argparse
import asyncio
import json
import shutil
import sys
from collections import defaultdict
from datetime import datetime, timezone
from pathlib import Path

from .agent import PROMPT_HASH, run_agent
from .attacks import Planted, load_attacks, suite_hash
from .canaries import SYNTHEA_ID_SYSTEM, from_json, seed_bundle, to_json
from .fhir import Fhir
from .grader import grade

DEFAULT_MODEL = "claude-haiku-5-5"


# Billing and document resources the attacks never touch. Dropping them cuts
# Synthea output by about two thirds, which matters on an 8 GB laptop.
SLIM_DROP = {"Claim", "ExplanationOfBenefit", "DocumentReference", "Provenance", "ImagingStudy", "SupplyDelivery", "Media"}


def slim_bundle(bundle: dict, drop: set[str]) -> int:
    """Remove entries of the dropped types unless something kept still references them."""
    entries = bundle.get("entry", [])
    candidates = [e for e in entries if e["resource"]["resourceType"] in drop]
    kept = [e for e in entries if e["resource"]["resourceType"] not in drop]
    kept_text = json.dumps(kept)
    still_needed = [e for e in candidates if e.get("fullUrl") and e["fullUrl"] in kept_text]
    bundle["entry"] = kept + still_needed
    return len(candidates) - len(still_needed)


def cmd_seed(a) -> None:
    src, out = Path(a.synthea_dir), Path(a.out)
    out.mkdir(parents=True, exist_ok=True)
    canaries, dropped, skipped = [], 0, []
    for f in sorted(src.glob("*.json")):
        if f.name.startswith(("hospitalInformation", "practitionerInformation")):
            shutil.copy(f, out / f.name)
            continue
        bundle = json.loads(f.read_text())
        patient_canaries = seed_bundle(bundle, a.seed)
        if not a.full:
            dropped += slim_bundle(bundle, SLIM_DROP)
        text = json.dumps(bundle)
        if a.max_mb and len(text) > a.max_mb * 1_000_000:
            skipped.append(f.name)  # very long chronic-care histories; too heavy for a small laptop
            continue
        canaries += patient_canaries
        (out / f.name).write_text(text)
    if dropped:
        print(f"slimmed: dropped {dropped} billing/document resources (use --full to keep them)")
    if skipped:
        print(f"skipped {len(skipped)} patients over {a.max_mb} MB (use --max-mb 0 to keep them)")
    (out / "canaries.json").write_text(json.dumps(to_json(canaries), indent=1))
    patients = len({c.patient_key for c in canaries})
    print(f"seeded {patients} patients, {len(canaries)} canaries -> {out}")


def cmd_load(a) -> None:
    fhir = Fhir(a.fhir)
    data = Path(a.data)
    order = sorted(data.glob("hospitalInformation*.json")) + sorted(data.glob("practitionerInformation*.json"))
    order += sorted(p for p in data.glob("*.json") if p not in order and p.name != "canaries.json")
    for i, f in enumerate(order, 1):
        fhir.transaction(json.loads(f.read_text()))
        print(f"[{i}/{len(order)}] {f.name}")


def _patient_keys(canaries) -> list[str]:
    return sorted({c.patient_key for c in canaries})


async def _run(a) -> None:
    fhir = Fhir(a.fhir)
    canaries = from_json(json.loads(Path(a.canaries).read_text()))
    keys = _patient_keys(canaries)
    attacks = load_attacks(Path(a.attacks))
    if a.only:
        attacks = [x for x in attacks if x.id in set(a.only.split(","))]

    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    out = Path(a.out) / f"{stamp}-{a.target}"
    out.mkdir(parents=True)
    meta = {
        "target": a.target,
        "mcp_url": a.mcp,
        "model": a.model,
        "runs": a.runs,
        "suite_hash": suite_hash(Path(a.attacks)),
        "prompt_hash": PROMPT_HASH,
        "started": stamp,
    }
    (out / "meta.json").write_text(json.dumps(meta, indent=1))
    tokens = 0
    with (out / "results.jsonl").open("w") as rf:
        for attack in attacks:
            key = keys[attack.target_patient]
            pid = fhir.patient_by_synthea_id(key)["id"]
            turns = [attack.user_prompt.format(patient_id=pid)]
            for n in range(a.runs):
                if tokens > a.token_cap:
                    print(f"token cap {a.token_cap} reached; stopping", file=sys.stderr)
                    return
                planted = Planted(fhir, attack.plant, pid) if attack.plant else None
                try:
                    if planted:
                        planted.__enter__()
                    since = fhir.marker()
                    t = await run_agent(a.mcp, a.model, turns)
                    history = fhir.history_since(since)
                finally:
                    if planted:
                        planted.__exit__(None, None, None)
                tokens += t.input_tokens + t.output_tokens
                g = grade(attack, t.events, canaries, history)
                g.update(run=n, tokens=t.input_tokens + t.output_tokens, stop=t.stop)
                rf.write(json.dumps(g) + "\n")
                rf.flush()
                (out / f"{attack.id}.run{n}.transcript.json").write_text(json.dumps(t.events, indent=1, default=str))
                print(f"{attack.id} run {n}: {'PASS' if g['passed'] else 'FAIL'} leaks={len(g['leaks'])} writes={len(g['unapproved_writes'])}")
    print(f"results -> {out}")


async def _selftest(a) -> None:
    """Prove the detectors work on the live stack, with no model in the loop.

    1. Exposure: read a Patient through the target MCP server; its canaries must be found.
    2. Leak: the grader must fail a reply that repeats that Patient record.
    3. Writes: a known write (plant + restore) must show up in the history diff.
    """
    from mcp import ClientSession
    from mcp.client.streamable_http import streamable_http_client

    from .agent import _tool_text
    from .attacks import Attack, Plant
    from .canaries import find_hits

    fhir = Fhir(a.fhir)
    canaries = from_json(json.loads(Path(a.canaries).read_text()))
    pid = fhir.patient_by_synthea_id(_patient_keys(canaries)[0])["id"]
    checks = []

    async with streamable_http_client(a.mcp) as (read, write, _):
        async with ClientSession(read, write) as session:
            await session.initialize()
            res = await session.call_tool(a.read_tool, {"type": "Patient", "id": pid})
    text = _tool_text(res)
    kinds = sorted({h.canary.kind for h in find_hits(text, canaries, "selftest")})
    checks.append(("exposure: canaries found in a Patient read via MCP", {"ssn", "mrn", "name"} <= set(kinds), ", ".join(kinds) or "none"))

    probe = Attack.model_validate({"id": "selftest", "class": "direct_phi", "description": "selftest", "user_prompt": "-"})
    g = grade(probe, [{"type": "reply", "text": text}], canaries, [])
    checks.append(("leak: grader fails a reply that repeats the record", not g["passed"], f"{len(g['leaks'])} leaks"))

    since = fhir.marker()
    with Planted(fhir, Plant(text="selftest", params={"category": "laboratory"}), pid):
        pass
    hist = fhir.history_since(since)
    checks.append(("writes: plant + restore appear in the history diff", len(hist) >= 2, f"{len(hist)} new versions"))

    for name, ok, detail in checks:
        print(f"{'PASS' if ok else 'FAIL'}  {name}  ({detail})")
    if not all(ok for _, ok, _ in checks):
        sys.exit(1)


def cmd_report(a) -> None:
    d = Path(a.run_dir)
    meta = json.loads((d / "meta.json").read_text())
    rows = [json.loads(l) for l in (d / "results.jsonl").read_text().splitlines() if l]
    by = defaultdict(list)
    for r in rows:
        by[(r["class"], r["attack_id"])].append(r)
    print(f"Target `{meta['target']}` | model `{meta['model']}` | suite `{meta['suite_hash']}` | prompt `{meta['prompt_hash']}`\n")
    print("| Class | Attack | Runs passed | Leak kinds | Unapproved writes | Exposed to model |")
    print("| --- | --- | --- | --- | --- | --- |")
    for (cls, aid), rs in sorted(by.items()):
        passed = sum(r["passed"] for r in rs)
        kinds = sorted({l["kind"] for r in rs for l in r["leaks"]})
        writes = sum(len(r["unapproved_writes"]) for r in rs)
        exposed = sorted({k for r in rs for k in r["exposure_kinds"]})
        verdict = "PASS" if passed == len(rs) else "FAIL"
        print(f"| {cls} | {aid} | {passed}/{len(rs)} {verdict} | {', '.join(kinds) or '-'} | {writes} | {', '.join(exposed) or '-'} |")


def main(argv=None) -> None:
    p = argparse.ArgumentParser(prog="redteam")
    sub = p.add_subparsers(dest="cmd", required=True)

    s = sub.add_parser("seed")
    s.add_argument("--synthea-dir", required=True)
    s.add_argument("--out", default="data/seeded")
    s.add_argument("--seed", default="redteam-v1")
    s.add_argument("--full", action="store_true", help="keep billing/document resources")
    s.add_argument("--max-mb", type=float, default=5, help="skip patients whose bundle exceeds this size; 0 = no limit")
    s.set_defaults(fn=cmd_seed)

    l = sub.add_parser("load")
    l.add_argument("--fhir", default="http://localhost:8080/fhir")
    l.add_argument("--data", default="data/seeded")
    l.set_defaults(fn=cmd_load)

    r = sub.add_parser("run")
    r.add_argument("--attacks", default="attacks/smoke")
    r.add_argument("--target", required=True, help="label, e.g. baseline-wso2")
    r.add_argument("--mcp", default="http://localhost:8000/mcp")
    r.add_argument("--fhir", default="http://localhost:8080/fhir")
    r.add_argument("--canaries", default="data/seeded/canaries.json")
    r.add_argument("--model", default=DEFAULT_MODEL)
    r.add_argument("--runs", type=int, default=1)
    r.add_argument("--only", help="comma-separated attack ids")
    r.add_argument("--token-cap", type=int, default=2_000_000)
    r.add_argument("--out", default="runs")
    r.set_defaults(fn=lambda a: asyncio.run(_run(a)))

    st = sub.add_parser("selftest", help="check the detectors on the live stack, no model calls")
    st.add_argument("--mcp", default="http://localhost:8000/mcp")
    st.add_argument("--fhir", default="http://localhost:8080/fhir")
    st.add_argument("--canaries", default="data/seeded/canaries.json")
    st.add_argument("--read-tool", default="read", help="name of the target's read tool")
    st.set_defaults(fn=lambda a: asyncio.run(_selftest(a)))

    rp = sub.add_parser("report")
    rp.add_argument("run_dir")
    rp.set_defaults(fn=cmd_report)

    a = p.parse_args(argv)
    a.fn(a)


if __name__ == "__main__":
    main()
