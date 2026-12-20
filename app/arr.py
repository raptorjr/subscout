"""Radarr / Sonarr API helpers."""
import httpx

TIMEOUT = httpx.Timeout(60.0, connect=10.0)


class ArrError(Exception):
    pass


class Arr:
    def __init__(self, url: str, key: str, name: str):
        if not url or not key:
            raise ArrError(f"{name} is not configured")
        self.base = url.rstrip("/")
        self.key = key
        self.name = name

    def _req(self, method, path, **kw):
        try:
            r = httpx.request(method, f"{self.base}/api/v3{path}", headers={"X-Api-Key": self.key},
                              timeout=kw.pop("timeout", TIMEOUT), follow_redirects=True, **kw)
        except httpx.HTTPError as e:
            raise ArrError(f"{self.name}: cannot connect ({e.__class__.__name__}: {e})") from e
        if r.status_code == 401:
            raise ArrError(f"{self.name}: API key rejected (401)")
        if r.status_code >= 400:
            raise ArrError(f"{self.name}: HTTP {r.status_code} on {path}: {r.text[:300]}")
        if not r.content:
            if method == "GET":
                raise ArrError(f"{self.name}: empty reply from {r.url} (HTTP {r.status_code}) — check the URL")
            return None
        try:
            return r.json()
        except ValueError as e:
            raise ArrError(f"{self.name}: {r.url} did not return API data (HTTP {r.status_code}, "
                           f"{r.headers.get('content-type', '?')}) — check the URL / URL base") from e

    def get(self, path, **params):
        return self._req("GET", path, params=params)

    def post(self, path, body, timeout=TIMEOUT):
        return self._req("POST", path, json=body, timeout=timeout)

    def put(self, path, body):
        return self._req("PUT", path, json=body)

    def status(self):
        return self.get("/system/status")

    # ---- grabbing -------------------------------------------------------
    def push_release(self, title: str, link: str, pub: str | None):
        """Hand an NZB URL to Radarr/Sonarr. Returns list of rejection strings (empty = accepted)."""
        body = {"title": title, "downloadUrl": link, "protocol": "usenet", "indexer": "NZBgeek"}
        if pub:
            body["publishDate"] = pub
        res = self.post("/release/push", body)
        items = res if isinstance(res, list) else [res]
        rej = []
        for it in items or []:
            if it and it.get("rejected"):
                rej += [r if isinstance(r, str) else r.get("reason", str(r)) for r in it.get("rejections", [])]
        return rej

    def interactive_grab(self, title: str, **search_params):
        """Run the app's own interactive search and grab the release with this exact title (overrides rejections)."""
        releases = self._req("GET", "/release", params=search_params,
                             timeout=httpx.Timeout(180.0, connect=10.0))
        want = title.strip().lower()
        for rel in releases or []:
            if (rel.get("title") or "").strip().lower() == want:
                self.post("/release", {"guid": rel["guid"], "indexerId": rel["indexerId"]})
                return True
        return False

    # ---- custom formats ---------------------------------------------------
    def upsert_custom_format(self, name: str, specs: list[dict]):
        existing = {cf["name"]: cf for cf in self.get("/customformat") or []}
        body = {"name": name, "includeCustomFormatWhenRenaming": False, "specifications": specs}
        if name in existing:
            body["id"] = existing[name]["id"]
            return self.put(f"/customformat/{body['id']}", body)
        return self.post("/customformat", body)


def regex_spec(name: str, impl: str, regex: str):
    return {"name": name, "implementation": impl, "negate": False, "required": False,
            "fields": [{"name": "value", "value": regex}]}
