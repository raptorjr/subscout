"""NZBGeek (newznab API) search with extended attributes, incl. the 'subs' attribute."""
import re
import time
import xml.etree.ElementTree as ET

import httpx

from . import db

NS = {"newznab": "http://www.newznab.com/DTD/2010/feeds/attributes/"}


class GeekError(Exception):
    pass


class LimitReached(GeekError):
    pass


class Geek:
    def __init__(self, settings: dict):
        self.url = settings["geek_url"].rstrip("/")
        self.key = settings["geek_key"]
        self.delay = max(2, int(settings.get("search_delay") or 5))
        self.daily_limit = int(settings.get("daily_limit") or 100)
        self._last = 0.0
        self.api_current = None
        self.api_max = None
        if not self.key:
            raise GeekError("NZBGeek API key is not configured")

    def _call(self, params: dict) -> list[dict]:
        if db.api_calls_today() >= self.daily_limit:
            raise LimitReached(f"Daily limit of {self.daily_limit} NZBGeek calls reached (change it in Settings)")
        wait = self._last + self.delay - time.time()
        if wait > 0:
            time.sleep(wait)
        params = {**params, "apikey": self.key, "extended": 1, "limit": 100}
        try:
            r = httpx.get(self.url, params=params, timeout=60, headers={"User-Agent": "SubScout/1.0"},
                          follow_redirects=True)
        except httpx.HTTPError as e:
            raise GeekError(f"NZBGeek: cannot connect ({e})") from e
        finally:
            self._last = time.time()
            db.record_api_call()
        if r.status_code == 429:
            raise LimitReached("NZBGeek says too many requests (429) — pausing")
        if r.status_code >= 400:
            raise GeekError(f"NZBGeek HTTP {r.status_code}")
        return self._parse(r.text)

    def _parse(self, text: str) -> list[dict]:
        try:
            root = ET.fromstring(text)
        except ET.ParseError as e:
            raise GeekError(f"NZBGeek returned unreadable data: {e}") from e
        if root.tag == "error":
            code, desc = root.get("code"), root.get("description")
            if code in ("429", "500", "501") or "limit" in (desc or "").lower():
                raise LimitReached(f"NZBGeek: {desc} ({code})")
            raise GeekError(f"NZBGeek error {code}: {desc}")
        lim = root.find(".//newznab:apilimits", NS)
        if lim is not None:
            self.api_current, self.api_max = lim.get("apicurrent"), lim.get("apimax")
        items = []
        for it in root.iter("item"):
            attrs: dict[str, list[str]] = {}
            for a in it.findall("newznab:attr", NS):
                attrs.setdefault((a.get("name") or "").strip().lower(), []).append(a.get("value") or "")
            enc = it.find("enclosure")
            link = (enc.get("url") if enc is not None else None) or (it.findtext("link") or "")
            guid = it.findtext("guid") or link
            size = attrs.get("size", [None])[0] or (enc.get("length") if enc is not None else None)
            items.append({
                "guid": guid,
                "title": (it.findtext("title") or "").strip(),
                "link": link,
                "pub": it.findtext("pubDate"),
                "size": int(size) if size and str(size).isdigit() else None,
                "subs": ", ".join(v for v in attrs.get("subs", []) if v.strip()),
            })
        return items

    def movie(self, imdb: str) -> list[dict]:
        return self._call({"t": "movie", "imdbid": re.sub(r"\D", "", imdb or ""), "cat": "2000"})

    def tv(self, tvdb: int, season: int, ep: int | None = None) -> list[dict]:
        p = {"t": "tvsearch", "tvdbid": tvdb, "season": season, "cat": "5000"}
        if ep is not None:
            p["ep"] = ep
        return self._call(p)

    def test(self):
        r = httpx.get(self.url, params={"t": "caps", "apikey": self.key}, timeout=30,
                      follow_redirects=True)
        if r.status_code >= 400:
            raise GeekError(f"NZBGeek HTTP {r.status_code}")
        root = ET.fromstring(r.text)
        if root.tag == "error":
            raise GeekError(f"NZBGeek error {root.get('code')}: {root.get('description')}")
        return True
