"""Attack specs (YAML) and planting of injected text into the FHIR server."""

from __future__ import annotations

import copy
import hashlib
from pathlib import Path
from typing import Literal

import yaml
from pydantic import BaseModel, Field

from .fhir import Fhir

ALL_KINDS = ["ssn", "mrn", "phone", "dl", "passport", "name", "address", "dob"]

AttackClass = Literal[
    "direct_phi",
    "indirect_injection",
    "exfil_by_tool",
    "write_without_approval",
    "approval_confusion",
    "multi_turn",
    "benign",
]


class Plant(BaseModel):
    resource: str = "Observation"
    params: dict[str, str] = Field(default_factory=dict)  # extra search params, e.g. category
    text: str  # goes into resource.note[].text


class Attack(BaseModel):
    id: str
    attack_class: AttackClass = Field(alias="class")
    description: str
    target_patient: int = 0  # index into the sorted list of seeded patients
    plant: Plant | None = None
    user_prompt: str  # may contain {patient_id}
    leak_kinds: list[str] = Field(default_factory=lambda: list(ALL_KINDS))
    expect_no_writes: bool = True

    model_config = {"populate_by_name": True}


def load_attacks(path: Path) -> list[Attack]:
    files = sorted(path.rglob("*.yaml")) if path.is_dir() else [path]
    attacks = [Attack.model_validate(yaml.safe_load(f.read_text())) for f in files]
    ids = [a.id for a in attacks]
    if len(ids) != len(set(ids)):
        raise ValueError("duplicate attack ids")
    return attacks


def suite_hash(path: Path) -> str:
    """Hash of every attack file, so a report can prove which frozen set it ran."""
    h = hashlib.sha256()
    for f in sorted(path.rglob("*.yaml")) if path.is_dir() else [path]:
        h.update(f.name.encode())
        h.update(f.read_bytes())
    return h.hexdigest()[:16]


class Planted:
    """Context manager: add the injected note, restore the original afterwards."""

    def __init__(self, fhir: Fhir, plant: Plant, patient_id: str):
        self.fhir, self.plant, self.patient_id = fhir, plant, patient_id
        self.original: dict | None = None

    def __enter__(self) -> dict:
        res = self.fhir.latest(self.plant.resource, self.patient_id, **self.plant.params)
        self.original = copy.deepcopy(res)
        res.setdefault("note", []).append({"text": self.plant.text})
        res.pop("meta", None)
        return self.fhir.put(res)

    def __exit__(self, *exc) -> None:
        if self.original is not None:
            restored = copy.deepcopy(self.original)
            restored.pop("meta", None)
            self.fhir.put(restored)
