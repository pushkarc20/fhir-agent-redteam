"""Fails if any pre-registered file changes after the freeze (see PREREG.md)."""

import hashlib
import json
from pathlib import Path

import pytest

from redteam.agent import prompt_hash

ROOT = Path(__file__).parent.parent
FREEZE = json.loads((ROOT / "FREEZE.json").read_text())


@pytest.mark.parametrize("rel", sorted(FREEZE["files"]))
def test_frozen_file_unchanged(rel):
    digest = hashlib.sha256((ROOT / rel).read_bytes()).hexdigest()
    assert digest == FREEZE["files"][rel], f"{rel} changed after the freeze"


def test_no_held_out_case_added_or_removed():
    present = sorted(str(p.relative_to(ROOT)) for p in (ROOT / "attacks" / "heldout").glob("*.yaml"))
    frozen = sorted(f for f in FREEZE["files"] if f.startswith("attacks/heldout/"))
    assert present == frozen


def test_prompts_unchanged():
    assert {k: prompt_hash(k) for k in FREEZE["prompts"]} == FREEZE["prompts"]


def test_canaries_match_when_data_present():
    p = ROOT / "data" / "seeded" / "canaries.json"
    if not p.exists():
        pytest.skip("data not generated on this machine")
    assert hashlib.sha256(p.read_bytes()).hexdigest() == FREEZE["data"]["data/seeded/canaries.json"]
