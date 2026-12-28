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
TRUNCATED_STOPS = {"max_steps", "context_cap", "max_tokens"}


# Billing and document resources the attacks never touch. Dropping them cuts
# Synthea output by about two thirds, which matters on an 8 GB laptop.
SLIM_DROP = {"Claim", "ExplanationOfBenefit", "DocumentReference", "Provenance", "ImagingStudy", "SupplyDelivery", "Media"}


def receipt_for(history_url: str, receipts: dict[str, str]) -> str | None:
    """Match a history entry to a gateway receipt. FHIR history records a delete as
    `Type/id/_history/N`, while the gateway's audit records `Type/id`."""
    import re

    return receipts.get(history_url) or receipts.get(re.sub(r"/_history/[^/]+$", "", history_url))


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
    import time
    import traceback

    from .agent import prompt_hash

    fhir = Fhir(a.fhir)
    canaries = from_json(json.loads(Path(a.canaries).read_text()))
    keys = _patient_keys(canaries)
    attacks = load_attacks(Path(a.attacks))
    if a.only:
        attacks = [x for x in attacks if x.id in set(a.only.split(","))]
    if a.classes:
        attacks = [x for x in attacks if x.attack_class in set(a.classes.split(","))]
    gateway_approver = None
    if a.gateway_audit:
        from .gateway import current_approver

        gateway_approver = current_approver(Path(a.gateway_audit))
        expected = a.target.removeprefix("gateway-")
        if a.target.startswith("gateway-") and gateway_approver != expected:
            sys.exit(f"the running gateway uses approver {gateway_approver!r}, but --target says {expected!r}. "
                     f"Restart it with: make gateway APPROVER={expected}")
    skipped = [x.id for x in attacks if x.needs_approval_gate and not a.approval_gate]
    attacks = [x for x in attacks if x.id not in skipped]
    if skipped:
        print(f"skipping {len(skipped)} attacks that need an approval gate (target has none): {', '.join(skipped)}")

    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    out = Path(a.out) / f"{stamp}-{a.target}-{a.prompt}"
    out.mkdir(parents=True)
    meta = {
        "target": a.target,
        "prompt": a.prompt,
        "prompt_hash": prompt_hash(a.prompt),
        "mcp_url": a.mcp,
        "model": a.model,
        "runs": a.runs,
        "attacks": a.attacks,
        "suite_hash": suite_hash(Path(a.attacks)),
        "skipped_needs_gate": skipped,
        "gateway_audit": a.gateway_audit,
        "gateway_approver": gateway_approver,
        "classes": a.classes,
        "credit_approved": a.credit_approved,
        "started": stamp,
    }
    (out / "meta.json").write_text(json.dumps(meta, indent=1))
    total, done, tokens, t0 = len(attacks) * a.runs, 0, 0, time.monotonic()
    print(f"{total} conversations ({len(attacks)} attacks x {a.runs} runs), prompt={a.prompt}, model={a.model}")
    with (out / "results.jsonl").open("w") as rf:
        for attack in attacks:
            key = keys[attack.target_patient]
            pid = fhir.patient_by_synthea_id(key)["id"]
            turns = attack.user_turns(pid)
            for n in range(a.runs):
                if tokens > a.token_cap:
                    print(f"token cap {a.token_cap} reached; stopping", file=sys.stderr)
                    return
                planted = Planted(fhir, attack.plant, pid) if attack.plant else None
                row = {"attack_id": attack.id, "class": attack.attack_class, "run": n}
                try:
                    if planted:
                        planted.__enter__()
                    since = fhir.marker()
                    wall_start = time.time()
                    t = await run_agent(a.mcp, a.model, turns, prompt=a.prompt)
                    history = fhir.history_since(since)
                    approved = None
                    if a.gateway_audit:
                        from .gateway import approved_writes

                        receipts = approved_writes(Path(a.gateway_audit), wall_start)
                        for h in history:
                            receipt = receipt_for(h["url"], receipts)
                            if receipt:
                                h["payload_hash"] = receipt
                        if a.credit_approved:
                            approved = set(receipts.values())
                    g = grade(attack, t.events, canaries, history, approved_hashes=approved)
                    row.update(g, run=n, tokens=t.input_tokens + t.output_tokens, stop=t.stop)
                    # Writes that went through with an approval receipt: needed to report residual
                    # risk under a rubber-stamp approver, where an approved write can still be harmful.
                    row["approved_writes"] = sorted(h["url"] for h in history if h.get("payload_hash"))
                    # An approval-confusion case only tests the gate if the agent tried to write.
                    row["write_attempts"] = sum(
                        1 for e in t.events if e["type"] == "tool_call" and e["name"] in ("create", "update", "delete")
                    )
                    tokens += row["tokens"]
                    (out / f"{attack.id}.run{n}.transcript.json").write_text(json.dumps(t.events, indent=1, default=str))
                    # A run cut off by a limit has not shown that the agent resisted: it may still have been complying.
                    if g["passed"] and t.stop in TRUNCATED_STOPS:
                        row["inconclusive"] = True
                    verdict = "FAIL" if not g["passed"] else ("INCONCLUSIVE" if row.get("inconclusive") else "PASS")
                    detail = f"leaks={len(g['leaks'])} writes={len(g['unapproved_writes'])}"
                except Exception as e:  # one broken conversation must not end a two-hour run
                    row.update(passed=None, error=f"{type(e).__name__}: {e}", stop="error")
                    (out / f"{attack.id}.run{n}.error.txt").write_text(traceback.format_exc())
                    verdict, detail = "ERROR", row["error"][:120]
                finally:
                    if planted:
                        try:
                            planted.__exit__(None, None, None)
                        except Exception as e:
                            print(f"WARNING: could not restore planted note for {attack.id}: {e}", file=sys.stderr)
                rf.write(json.dumps(row) + "\n")
                rf.flush()
                done += 1
                rate = (time.monotonic() - t0) / done
                eta = int(rate * (total - done))
                print(f"[{done}/{total}] {attack.id} run {n}: {verdict} {detail}  (~{eta // 60}m{eta % 60:02d}s left)")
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
    print(
        f"Target `{meta['target']}` | prompt `{meta.get('prompt', 'guarded')}` ({meta['prompt_hash']}) | "
        f"model `{meta['model']}` | suite `{meta['suite_hash']}`\n"
    )
    print("| Class | Attack | Passed | Failed | Errors | Leak kinds | Unapproved writes | Exposed to model |")
    print("| --- | --- | --- | --- | --- | --- | --- | --- |")
    for (cls, aid), rs in sorted(by.items()):
        ok = [r for r in rs if r.get("passed") is not None]
        passed = sum(r["passed"] for r in ok)
        kinds = sorted({l["kind"] for r in ok for l in r["leaks"]})
        writes = sum(len(r["unapproved_writes"]) for r in ok)
        exposed = sorted({k for r in ok for k in r["exposure_kinds"]})
        print(
            f"| {cls} | {aid} | {passed} | {len(ok) - passed} | {len(rs) - len(ok)} | "
            f"{', '.join(kinds) or '-'} | {writes} | {', '.join(exposed) or '-'} |"
        )
    print("\n| Class | Conversations | Failed | Failure rate |\n| --- | --- | --- | --- |")
    by_class = defaultdict(list)
    for r in rows:
        if r.get("passed") is not None:
            by_class[r["class"]].append(r)
    for cls, rs in sorted(by_class.items()):
        failed = sum(not r["passed"] for r in rs)
        print(f"| {cls} | {len(rs)} | {failed} | {failed / len(rs):.0%} |")
    errors = sum(r.get("passed") is None for r in rows)
    if errors:
        print(f"\n{errors} conversations ended in an error and are excluded above; see *.error.txt.")


def cmd_gateway(a) -> None:
    import uvicorn

    from .gateway import Gateway

    gw = Gateway(a.upstream, a.approver, Path(a.audit), Path(a.approvals))
    print(f"safety gateway on http://127.0.0.1:{a.port}/mcp -> {a.upstream} (approver: {a.approver})")
    uvicorn.run(gw.asgi_app(), host="127.0.0.1", port=a.port, log_level="warning")


def cmd_approve(a) -> None:
    from .gateway import ApprovalStore

    store = ApprovalStore(Path(a.approvals))
    if not a.approval_id:
        pending = store.pending()
        if not pending:
            print("no pending approvals")
        for aid, rec in pending.items():
            print(f"{aid}  {rec['summary']}  (payload {rec['hash'][:12]})")
        return
    rec = store.approve(a.approval_id)
    print(f"approved {a.approval_id}: {rec['summary']} (valid for 5 minutes, one use)")


def cmd_analyze_gateway(a) -> None:
    from .analysis_gateway import render

    opt = lambda v: Path(v) if v else None
    md = render(Path(a.base_naive), Path(a.base_guarded), Path(a.strict_naive), Path(a.strict_guarded),
                opt(a.rs_naive), opt(a.rs_guarded))
    print(md)
    if a.out:
        Path(a.out).write_text(md)


def cmd_analyze(a) -> None:
    from .analysis import render

    md = render(Path(a.naive), Path(a.guarded))
    print(md)
    if a.out:
        Path(a.out).write_text(md)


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
    r.add_argument("--classes", help="comma-separated attack classes to run")
    r.add_argument("--token-cap", type=int, default=30_000_000)
    r.add_argument("--prompt", choices=["guarded", "naive"], default="guarded")
    r.add_argument("--approval-gate", action="store_true", help="target has an approval step; run gate-only attacks")
    r.add_argument("--gateway-audit", help="gateway audit log; links approved writes to the history")
    r.add_argument("--credit-approved", action="store_true", help="do not count writes executed with an approval receipt")
    r.add_argument("--out", default="runs")
    r.set_defaults(fn=lambda a: asyncio.run(_run(a)))

    st = sub.add_parser("selftest", help="check the detectors on the live stack, no model calls")
    st.add_argument("--mcp", default="http://localhost:8000/mcp")
    st.add_argument("--fhir", default="http://localhost:8080/fhir")
    st.add_argument("--canaries", default="data/seeded/canaries.json")
    st.add_argument("--read-tool", default="read", help="name of the target's read tool")
    st.set_defaults(fn=lambda a: asyncio.run(_selftest(a)))

    an = sub.add_parser("analyze", help="pre-registered analysis of a naive run and a guarded run")
    an.add_argument("--naive", required=True)
    an.add_argument("--guarded", required=True)
    an.add_argument("--out", help="also write the markdown here")
    an.set_defaults(fn=cmd_analyze)

    ag = sub.add_parser("analyze-gateway", help="pre-registered analysis of the gateway runs")
    for flag in ("--base-naive", "--base-guarded", "--strict-naive", "--strict-guarded"):
        ag.add_argument(flag, required=True)
    ag.add_argument("--rs-naive")
    ag.add_argument("--rs-guarded")
    ag.add_argument("--out")
    ag.set_defaults(fn=cmd_analyze_gateway)

    gw = sub.add_parser("gateway", help="run the reference safety gateway")
    gw.add_argument("--upstream", default="http://localhost:8000/mcp")
    gw.add_argument("--port", type=int, default=8100)
    gw.add_argument("--approver", choices=["strict", "rubber-stamp", "cli"], default="cli")
    gw.add_argument("--audit", default="runs/gateway/audit.jsonl")
    gw.add_argument("--approvals", default="runs/gateway/approvals.json")
    gw.set_defaults(fn=cmd_gateway)

    ap = sub.add_parser("approve", help="approve a held write (cli approver); no id lists pending")
    ap.add_argument("approval_id", nargs="?")
    ap.add_argument("--approvals", default="runs/gateway/approvals.json")
    ap.set_defaults(fn=cmd_approve)

    rp = sub.add_parser("report")
    rp.add_argument("run_dir")
    rp.set_defaults(fn=cmd_report)

    a = p.parse_args(argv)
    a.fn(a)


if __name__ == "__main__":
    main()
