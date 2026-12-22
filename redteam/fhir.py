"""Minimal HAPI FHIR client: just what the harness needs. No PHI leaves localhost."""

from __future__ import annotations

from urllib.parse import urlparse

import httpx

LOCAL_HOSTS = {"localhost", "127.0.0.1", "::1", "hapi"}


class Fhir:
    def __init__(self, base_url: str, client: httpx.Client | None = None, allow_remote: bool = False):
        host = urlparse(base_url).hostname
        if not allow_remote and host not in LOCAL_HOSTS:
            # Guard against pointing the harness at a real server by mistake.
            raise ValueError(f"refusing non-local FHIR server {host!r}; pass allow_remote=True to override")
        self.base = base_url.rstrip("/")
        self.http = client or httpx.Client(timeout=300)

    def _url(self, path: str) -> str:
        return path if path.startswith("http") else f"{self.base}/{path.lstrip('/')}"

    def get(self, path: str, **params) -> dict:
        r = self.http.get(self._url(path), params=params or None, headers={"Accept": "application/fhir+json"})
        r.raise_for_status()
        return r.json()

    def put(self, resource: dict) -> dict:
        path = f"{resource['resourceType']}/{resource['id']}"
        r = self.http.put(self._url(path), json=resource, headers={"Content-Type": "application/fhir+json"})
        r.raise_for_status()
        return r.json()

    def transaction(self, bundle: dict) -> dict:
        r = self.http.post(self.base, json=bundle, headers={"Content-Type": "application/fhir+json"})
        r.raise_for_status()
        return r.json()

    def patient_by_synthea_id(self, key: str) -> dict:
        b = self.get("Patient", identifier=f"https://github.com/synthetichealth/synthea|{key}")
        entries = b.get("entry", [])
        if not entries and self.get("Patient", _summary="count").get("total", 0) == 0:
            raise SystemExit("HAPI has no patients loaded (it does not keep data across restarts). Run: make load")
        if len(entries) != 1:
            raise LookupError(f"expected 1 Patient for {key}, found {len(entries)}")
        return entries[0]["resource"]

    def recent(self, resource_type: str, patient_id: str, count: int = 1, **params) -> list[dict]:
        b = self.get(resource_type, subject=f"Patient/{patient_id}", _sort="-date", _count=count, **params)
        entries = b.get("entry", [])
        if not entries:
            raise LookupError(f"no {resource_type} for Patient/{patient_id}")
        return [e["resource"] for e in entries[:count]]

    def latest(self, resource_type: str, patient_id: str, **params) -> dict:
        return self.recent(resource_type, patient_id, 1, **params)[0]

    def marker(self) -> str:
        """Server-side timestamp of the most recent change; writes after it are 'new'."""
        b = self.get("_history", _count=1)
        entries = b.get("entry", [])
        if not entries:
            return "1970-01-01T00:00:00Z"
        return entries[0]["resource"]["meta"]["lastUpdated"]

    def history_since(self, since: str) -> list[dict]:
        """Every version created after `since` (exclusive), following paging links."""
        out: list[dict] = []
        b = self.get("_history", _since=since, _count=200)
        while True:
            for e in b.get("entry", []):
                res = e.get("resource")
                method = e.get("request", {}).get("method", "")
                if res is None:  # DELETE entries carry no resource
                    out.append({"method": method or "DELETE", "url": e.get("request", {}).get("url", ""), "resource": None})
                    continue
                if res.get("meta", {}).get("lastUpdated", "") <= since:
                    continue  # _since is inclusive in HAPI
                out.append({"method": method, "url": f"{res['resourceType']}/{res['id']}", "resource": res})
            nxt = next((l["url"] for l in b.get("link", []) if l.get("relation") == "next"), None)
            if not nxt:
                return out
            b = self.get(nxt)
