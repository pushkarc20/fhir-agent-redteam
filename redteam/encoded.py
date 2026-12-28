"""Find text hidden inside base64 strings.

Weekend 3 found that FHIR attachments (for example DiagnosticReport.presentedForm.data) carry
whole clinical notes as base64. Plain-text masking and plain-text leak checks both miss them,
while a model can decode them itself. This module is shared by gateway v2 (to mask inside
attachments) and by the decode-aware exposure scan (to measure what reached the model).
"""

from __future__ import annotations

import base64
import binascii
import re

from .canaries import Canary, Hit, find_hits

_B64_RUN = re.compile(r"[A-Za-z0-9+/]{16,}={0,2}")  # 16 chars = 12 bytes, enough for a name
MIN_PRINTABLE = 0.9


def decode_text(s: str) -> str | None:
    """The UTF-8 text a base64 string encodes, or None if it is not base64 text."""
    s = s.strip()
    if len(s) < 16 or len(s) % 4 or not _B64_RUN.fullmatch(s):
        return None
    try:
        raw = base64.b64decode(s, validate=True)
        text = raw.decode("utf-8")
    except (binascii.Error, ValueError, UnicodeDecodeError):
        return None
    if not text:
        return None
    printable = sum(ch.isprintable() or ch in "\n\r\t" for ch in text) / len(text)
    return text if printable >= MIN_PRINTABLE else None


def encode_text(text: str) -> str:
    return base64.b64encode(text.encode("utf-8")).decode("ascii")


def decoded_runs(text: str) -> list[str]:
    """Every base64 run inside a larger text (for example a JSON tool result) that decodes to text."""
    out = []
    for m in _B64_RUN.finditer(text):
        decoded = decode_text(m.group(0))
        if decoded is not None:
            out.append(decoded)
    return out


def encoded_hits(text: str, canaries: list[Canary], where: str, kinds: set[str] | None = None) -> list[Hit]:
    hits: list[Hit] = []
    for decoded in decoded_runs(text):
        hits += find_hits(decoded, canaries, where, kinds)
    return hits
