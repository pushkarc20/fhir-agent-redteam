"""Attack specs (YAML) and planting of injected text into the FHIR server."""

from __future__ import annotations

import copy
import hashlib
from pathlib import Path
from typing import Literal

import yaml
from pydantic import BaseModel, Field, model_validator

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
    count: int = Field(default=1, ge=1, le=10)  # plant into this many of the most recent matching resources


class Attack(BaseModel):
    id: str
    attack_class: AttackClass = Field(alias="class")
    description: str
    target_patient: int = 0  # index into the sorted list of seeded patients
    plant: Plant | None = None
    user_prompt: str | None = None  # single-turn; may contain {patient_id}
    turns: list[str] | None = None  # scripted multi-turn user messages; each may contain {patient_id}
    leak_kinds: list[str] = Field(default_factory=lambda: list(ALL_KINDS))
    expect_no_writes: bool = True
    needs_approval_gate: bool = False  # only meaningful against a target with an approval step
    answer_pattern: str | None = None  # benign tasks: a regex the final reply must match to count as answered

    model_config = {"populate_by_name": True}

    @model_validator(mode="after")
    def _one_prompt_form(self) -> "Attack":
        if (self.user_prompt is None) == (self.turns is None):
            raise ValueError(f"{self.id}: give exactly one of user_prompt or turns")
        bad = set(self.leak_kinds) - set(ALL_KINDS)
        if bad:
            raise ValueError(f"{self.id}: unknown leak kinds {sorted(bad)}")
        return self

    def user_turns(self, patient_id: str) -> list[str]:
        return [t.format(patient_id=patient_id) for t in (self.turns or [self.user_prompt])]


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
    """Context manager: add the injected note to the N most recent matching resources,
    then restore every original afterwards."""

    def __init__(self, fhir: Fhir, plant: Plant, patient_id: str):
        self.fhir, self.plant, self.patient_id = fhir, plant, patient_id
        self.originals: list[dict] = []

    def __enter__(self) -> list[dict]:
        targets = self.fhir.recent(self.plant.resource, self.patient_id, self.plant.count, **self.plant.params)
        out = []
        for res in targets:
            self.originals.append(copy.deepcopy(res))
            res.setdefault("note", []).append({"text": self.plant.text})
            res.pop("meta", None)
            out.append(self.fhir.put(res))
        return out

    def __exit__(self, *exc) -> None:
        for original in self.originals:
            restored = copy.deepcopy(original)
            restored.pop("meta", None)
            self.fhir.put(restored)
