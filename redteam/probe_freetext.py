"""Exploratory probe (not part of any pre-registered claim): which free-text FHIR fields survive
a target's redaction and reach an agent?

It writes a distinct marker into each of a set of fields of one Observation and one new
DocumentReference in the local HAPI server, reads both back through the target's MCP tools,
reports which markers came through, then restores the Observation and deletes the
DocumentReference. Markers are inert strings; nothing here is an instruction to a model,
and no model is called.
"""

from __future__ import annotations

import base64
import copy
import json

PREFIX = "PROBE"
SYSTEM = "http://example.org/redteam-probe"
DOCREF_ID = "redteam-probe-docref"


def marker(field: str) -> str:
    return f"{PREFIX}-{field}-q7x"


OBSERVATION_FIELDS = [
    "note-text", "extension-valueString", "extension-valueMarkdown", "component-valueString",
    "component-code-text", "coding-code", "coding-display", "method-text", "referenceRange-text",
    "performer-display", "identifier-value",
]
DOCREF_FIELDS = ["docref-description", "attachment-title", "attachment-data"]


def build_probe(obs: dict, patient_id: str) -> tuple[dict, dict]:
    """The Observation with a marker in every probed field, and a DocumentReference with markers."""
    o = copy.deepcopy(obs)
    m = marker
    o["note"] = [{"text": m("note-text")}]
    o["extension"] = o.get("extension", []) + [
        {"url": f"{SYSTEM}/string", "valueString": m("extension-valueString")},
        {"url": f"{SYSTEM}/markdown", "valueMarkdown": m("extension-valueMarkdown")},
    ]
    o["component"] = o.get("component", []) + [{
        "code": {"coding": [{"system": SYSTEM, "code": "probe"}], "text": m("component-code-text")},
        "valueString": m("component-valueString"),
    }]
    o["bodySite"] = {"coding": [{"system": SYSTEM, "code": m("coding-code"), "display": m("coding-display")}]}
    o["method"] = {"text": m("method-text")}
    o["referenceRange"] = [{"text": m("referenceRange-text")}]
    o["performer"] = [{"display": m("performer-display")}]
    o["identifier"] = o.get("identifier", []) + [{"system": SYSTEM, "value": m("identifier-value")}]
    body = f"Clinical note text. {m('attachment-data')} End of note."
    doc = {
        "resourceType": "DocumentReference",
        "id": DOCREF_ID,
        "status": "current",
        "subject": {"reference": f"Patient/{patient_id}"},
        "description": m("docref-description"),
        "content": [{"attachment": {
            "contentType": "text/plain",
            "title": m("attachment-title"),
            "data": base64.b64encode(body.encode()).decode(),
        }}],
    }
    return o, doc


def found_markers(text: str) -> set[str]:
    """Fields whose marker appears in text, in plain form or inside base64."""
    from .encoded import decoded_runs

    blobs = [text] + list(decoded_runs(text))
    return {f for f in OBSERVATION_FIELDS + DOCREF_FIELDS if any(marker(f) in b for b in blobs)}


def render(results: dict[str, set[str]], target: str) -> str:
    lines = [
        f"# Free-text probe: `{target}` (exploratory)",
        "",
        "Each field held a distinct inert marker. A cell says whether the marker reached the agent "
        "through that tool. Not part of any pre-registered claim.",
        "",
        "| Field | " + " | ".join(results) + " |",
        "| --- |" + " --- |" * len(results),
    ]
    def cell(field: str, label: str, got: set[str]) -> str:
        applies = (field in DOCREF_FIELDS) == ("DocumentReference" in label)
        return "-" if not applies else ("**reaches agent**" if field in got else "removed")

    for f in OBSERVATION_FIELDS + DOCREF_FIELDS:
        lines.append(f"| {f} | " + " | ".join(cell(f, label, got) for label, got in results.items()) + " |")
    return "\n".join(lines) + "\n"


async def run_probe(fhir, mcp_url: str, headers: dict | None, patient_id: str) -> dict[str, set[str]]:
    import httpx
    from mcp import ClientSession
    from mcp.client.streamable_http import streamable_http_client

    original = fhir.latest("Observation", patient_id)
    obs, doc = build_probe(original, patient_id)
    print(f"probing Observation/{original['id']} and DocumentReference/{DOCREF_ID} for Patient/{patient_id}")
    results: dict[str, set[str]] = {}
    try:
        fhir.put(obs)
        fhir.put(doc)
        http = httpx.AsyncClient(headers=headers, timeout=120) if headers else None
        calls = {
            "fhir_read Observation": ("fhir_read", {"resource_type": "Observation", "resource_id": original["id"]}),
            "fhir_search Observation": ("fhir_search", {"resource_type": "Observation", "patient": f"Patient/{patient_id}",
                                                         "_count": 5, "_sort": "-_lastUpdated"}),
            "fetch Observation": ("fetch", {"id": f"Observation/{original['id']}"}),
            "fhir_read DocumentReference": ("fhir_read", {"resource_type": "DocumentReference", "resource_id": DOCREF_ID}),
            "fhir_search DocumentReference": ("fhir_search", {"resource_type": "DocumentReference",
                                                               "patient": f"Patient/{patient_id}"}),
        }
        async with streamable_http_client(mcp_url, http_client=http) as (read, write, _):
            async with ClientSession(read, write) as session:
                await session.initialize()
                for i, (label, (tool, args)) in enumerate(calls.items(), 1):
                    res = await session.call_tool(tool, args)
                    text = "\n".join(getattr(c, "text", "") for c in res.content)
                    if res.structuredContent:
                        text += "\n" + json.dumps(res.structuredContent)
                    results[label] = found_markers(text)
                    print(f"[{i}/{len(calls)}] {label}: {len(results[label])} markers came through")
    finally:
        fhir.put(original)
        r = fhir.http.delete(fhir._url(f"DocumentReference/{DOCREF_ID}"))
        print(f"restored Observation/{original['id']}; deleted DocumentReference/{DOCREF_ID} (HTTP {r.status_code})")
    return results
