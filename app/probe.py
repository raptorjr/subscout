"""Look inside video files with ffprobe: closed captions (hidden in the video stream, invisible to Radarr/Sonarr)
and subtitle tracks for files Radarr/Sonarr have no media info for."""
import json
import os
import subprocess

from . import db
from .langs import parse_language_list


def parse_maps(text: str) -> list[tuple[str, str]]:
    """'From => To' lines, e.g. '/media => /mnt/media'. Longest prefix first."""
    out = []
    for line in (text or "").splitlines():
        if "=>" in line:
            a, b = (p.strip() for p in line.split("=>", 1))
            if a and b:
                out.append((a.rstrip("/"), b.rstrip("/")))
    return sorted(out, key=lambda m: -len(m[0]))


def local_path(arr_path: str, maps) -> str | None:
    """Where an Radarr/Sonarr path is inside this container, or None if not reachable."""
    if not arr_path:
        return None
    for a, b in maps:
        if arr_path == a or arr_path.startswith(a + "/"):
            p = b + arr_path[len(a):]
            return p if os.path.exists(p) else None
    return arr_path if os.path.exists(arr_path) else None


def ffprobe(path: str) -> dict:
    """{'cc': bool, 'subs': set of language codes, 'has_sub_tracks': bool}"""
    r = subprocess.run(["ffprobe", "-v", "error", "-probesize", "20M", "-analyzeduration", "20M",
                        "-show_entries", "stream=codec_type,closed_captions:stream_tags=language,title",
                        "-of", "json", path], capture_output=True, text=True, timeout=120)
    if r.returncode != 0:
        raise RuntimeError((r.stderr or "ffprobe failed").strip()[:200])
    streams = json.loads(r.stdout or "{}").get("streams", [])
    cc = any(s.get("codec_type") == "video" and s.get("closed_captions") for s in streams)
    subs, has = set(), False
    for s in streams:
        if s.get("codec_type") == "subtitle":
            has = True
            t = s.get("tags") or {}
            subs |= parse_language_list(t.get("language")) | parse_language_list(t.get("title"))
    return {"cc": cc, "subs": subs, "has_sub_tracks": has}


def cached_probe(key: str, path: str) -> dict:
    row = db.q("SELECT * FROM probes WHERE k=?", (key,))
    if row:
        r = row[0]
        return {"cc": bool(r["cc"]), "subs": set(json.loads(r["subs"] or "[]")), "has_sub_tracks": bool(r["has_sub"])}
    res = ffprobe(path)
    db.x("INSERT OR REPLACE INTO probes(k, cc, subs, has_sub) VALUES(?,?,?,?)",
         (key, int(res["cc"]), json.dumps(sorted(res["subs"])), int(res["has_sub_tracks"])))
    return res


def check_access(sample_paths: list[str], maps) -> dict:
    """For the settings page: can we see the media files?"""
    if not sample_paths:
        return {"ok": False, "msg": "Run a library scan first, so there are file paths to test"}
    reach = [p for p in sample_paths if local_path(p, maps)]
    if len(reach) == len(sample_paths):
        return {"ok": True, "msg": f"Media files are reachable ({len(reach)} of {len(sample_paths)} checked)"}
    missing = next(p for p in sample_paths if not local_path(p, maps))
    top = "/" + missing.strip("/").split("/")[0]
    return {"ok": False, "msg": (f"Can't see {missing}. In Unraid, add a Path to SubScout with container path "
                                 f"{top} pointing to the same share Radarr/Sonarr use for {top} (read only). "
                                 f"If you use a different container path, add a mapping line here: {top} => /your/path")}
