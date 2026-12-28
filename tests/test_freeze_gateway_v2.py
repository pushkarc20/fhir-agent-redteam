"""Fails if any file pre-registered for the gateway v2 run changes (see PREREG-gateway-v2.md)."""

import hashlib
import json
from pathlib import Path

import pytest

ROOT = Path(__file__).parent.parent
FREEZE = json.loads((ROOT / "FREEZE-gateway-v2.json").read_text())


@pytest.mark.parametrize("rel", sorted(FREEZE["files"]))
def test_frozen_gateway_v2_file_unchanged(rel):
    digest = hashlib.sha256((ROOT / rel).read_bytes()).hexdigest()
    assert digest == FREEZE["files"][rel], f"{rel} changed after the gateway v2 freeze"
