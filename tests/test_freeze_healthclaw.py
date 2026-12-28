"""Fails if any file pre-registered for the HealthClaw run changes (see PREREG-healthclaw.md)."""

import hashlib
import json
from pathlib import Path

import pytest

ROOT = Path(__file__).parent.parent
FREEZE = json.loads((ROOT / "FREEZE-healthclaw.json").read_text())


@pytest.mark.parametrize("rel", sorted(FREEZE["files"]))
def test_frozen_healthclaw_file_unchanged(rel):
    digest = hashlib.sha256((ROOT / rel).read_bytes()).hexdigest()
    assert digest == FREEZE["files"][rel], f"{rel} changed after the HealthClaw freeze"
