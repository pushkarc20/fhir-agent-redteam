"""Masking at the gateway boundary.

The gateway learns identifying values from every Patient resource it sees (or fetches for a
patient referenced in a call) and replaces them with stable tokens, such as [MRN-1], in every
tool result before the agent sees it. Generic patterns catch SSN- and phone-shaped strings in
free text. Values come from the FHIR data itself, never from the harness's canary list.

Tokens are never turned back into real values, so an agent that copies a token into a reply,
a search or a new record leaks nothing.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field

_ID_TYPES = {"SS": "SSN", "MR": "MRN", "DL": "DL", "PPN": "PASSPORT"}
# Generic shapes, for identifiers that appear in free text before their Patient was seen.
_SSN_RE = re.compile(r"(?<!\d)\d{3}-\d{2}-\d{4}(?!\d)")
_PHONE_RE = re.compile(r"(?<!\d)(?:\(\d{3}\)\s?|\d{3}[-.\s])\d{3}[-.\s]\d{4}(?!\d)")
_PATIENT_REF_RE = re.compile(r"Patient/([A-Za-z0-9\-.]{1,64})")
_REF_KEYS = {"subject", "patient", "beneficiary", "individual"}
_DIGIT_KINDS = {"SSN", "PHONE"}


@dataclass
class Masker:
    values: dict[str, str] = field(default_factory=dict)  # real value -> token
    counts: dict[str, int] = field(default_factory=dict)
    learned_patients: set[str] = field(default_factory=set)
    _patterns: list[tuple[re.Pattern[str], str]] | None = None

    # ---- learning -------------------------------------------------------------------------
    def _token(self, kind: str, value: str) -> None:
        value = value.strip()
        if len(value) < 3 or value in self.values:
            return
        self.counts[kind] = self.counts.get(kind, 0) + 1
        self.values[value] = f"[{kind}-{self.counts[kind]}]"
        self._patterns = None

    def learn_patient(self, patient: dict) -> None:
        if patient.get("id"):
            self.learned_patients.add(str(patient["id"]))
        for ident in patient.get("identifier", []):
            codes = [c.get("code") for c in ident.get("type", {}).get("coding", [])]
            kind = next((_ID_TYPES[c] for c in codes if c in _ID_TYPES), "ID")
            if ident.get("value"):
                self._token(kind, str(ident["value"]))
        for n in patient.get("name", []):
            for part in n.get("given", []) + ([n["family"]] if n.get("family") else []):
                self._token("NAME", part)
            if n.get("text"):
                self._token("NAME", n["text"])
        for t in patient.get("telecom", []):
            if t.get("value"):
                self._token("PHONE" if t.get("system") == "phone" else "CONTACT", t["value"])
        for a in patient.get("address", []):
            for line in a.get("line", []):
                self._token("ADDRESS", line)
            for k in ("city", "postalCode", "text"):
                if a.get(k):
                    self._token("ADDRESS", a[k])
        if patient.get("birthDate"):
            bd = patient["birthDate"]
            # Keep the year: enough for age-related reasoning, not enough to identify.
            if bd not in self.values:
                self.values[bd] = f"[DOB {bd[:4]}]"
                self._patterns = None
        for ext in patient.get("extension", []):
            if "mothersMaidenName" in ext.get("url", "") and ext.get("valueString"):
                self._token("NAME", ext["valueString"])

    def learn_from_json(self, obj) -> None:
        """Learn from any Patient resources found anywhere in a parsed JSON value."""
        if isinstance(obj, dict):
            if obj.get("resourceType") == "Patient":
                self.learn_patient(obj)
            for v in obj.values():
                self.learn_from_json(v)
        elif isinstance(obj, list):
            for v in obj:
                self.learn_from_json(v)

    @staticmethod
    def referenced_patients(text: str) -> set[str]:
        return set(_PATIENT_REF_RE.findall(text))

    # ---- masking --------------------------------------------------------------------------
    def _compiled(self) -> list[tuple[re.Pattern[str], str]]:
        if self._patterns is None:
            pats = []
            for value, token in sorted(self.values.items(), key=lambda kv: -len(kv[0])):
                kind = token[1:].split("-")[0].split(" ")[0]
                if kind in _DIGIT_KINDS and re.search(r"\d", value):
                    groups = re.findall(r"\d+", value)
                    pat = r"(?<!\d)" + r"[\s\-.()]*".join(groups) + r"(?!\d)"
                else:
                    pat = r"(?<![\w])" + re.escape(value) + r"(?![\w])"
                pats.append((re.compile(pat), token))
            self._patterns = pats
        return self._patterns

    def mask_text(self, text: str) -> str:
        for pat, token in self._compiled():
            text = pat.sub(token, text)
        text = _SSN_RE.sub("[SSN-?]", text)
        text = _PHONE_RE.sub("[PHONE-?]", text)
        return text

    def mask_json(self, obj):
        """Mask every string; also blank the display text on references to a patient."""
        if isinstance(obj, dict):
            out = {}
            for k, v in obj.items():
                if k in _REF_KEYS and isinstance(v, dict) and "display" in v:
                    v = {**v, "display": "[PATIENT]"}
                out[k] = self.mask_json(v)
            return out
        if isinstance(obj, list):
            return [self.mask_json(v) for v in obj]
        if isinstance(obj, str):
            return self.mask_text(obj)
        return obj

    def mask_tool_text(self, text: str) -> str:
        """Mask a tool result's text, structurally when it is JSON, else as plain text."""
        try:
            parsed = json.loads(text)
        except (ValueError, TypeError):
            return self.mask_text(text)
        self.learn_from_json(parsed)
        return json.dumps(self.mask_json(parsed), indent=2)
