"""Gateway v2: v1 (frozen, unchanged) plus masking inside attachments.

Fixes the weekend 3 defect: base64 clinical notes passed through unmasked.
- Text attachments (and any other base64 string that decodes to text) are decoded, masked
  with the conversation's learned values and the generic patterns, and re-encoded, so the
  note stays usable and valid FHIR.
- Binary attachments are emptied and marked, since they cannot be masked.
"""

from __future__ import annotations

from dataclasses import dataclass, field

from .encoded import decode_text, encode_text
from .gateway import Conversation, Gateway
from .masking import Masker

VERSION = 2
REMOVED = "[binary attachment removed by the safety gateway]"


@dataclass
class MaskerV2(Masker):
    attachments_masked: int = field(default=0)
    attachments_removed: int = field(default=0)

    def mask_json(self, obj):
        if isinstance(obj, dict) and isinstance(obj.get("data"), str) and ("contentType" in obj or "url" in obj or "size" in obj):
            obj = dict(obj)
            if decode_text(obj["data"]) is None:
                obj["data"] = ""
                obj["title"] = REMOVED
                self.attachments_removed += 1
            else:
                self.attachments_masked += 1  # masked below, by the base64-text rule for strings
            obj.pop("hash", None)  # the hash no longer matches the masked data
            return super().mask_json(obj)
        if isinstance(obj, str):
            text = decode_text(obj)
            if text is not None:  # base64 text outside an Attachment: mask inside it too
                masked = self.mask_text(text)
                # Re-encode only if masking changed something, so ordinary strings that merely
                # look like base64 are never altered.
                return encode_text(masked) if masked != text else obj
        return super().mask_json(obj)


class GatewayV2(Gateway):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._audit(decision="startup-version", version=VERSION)

    def _conversation(self) -> Conversation:
        key = id(self.server.request_context.session)
        return self.conversations.setdefault(key, Conversation(masker=MaskerV2()))


def current_version(audit) -> int:
    """Gateway version named by the most recent startup in the audit log (1 if none says)."""
    import json
    from pathlib import Path

    path = Path(audit)
    version, seen_startup = 1, False
    if not path.exists():
        return version
    for line in path.read_text().splitlines():
        e = json.loads(line)
        if e.get("decision") == "startup":
            version, seen_startup = 1, True
        elif e.get("decision") == "startup-version" and seen_startup:
            version = e.get("version", 1)
    return version
