"""Follows grabbed releases through Radarr/Sonarr: download, import, and whether the new file has the subs.

States
  active:   sent → downloading → needs_import
  finished: ok (new file has Swedish/Norwegian) | nosubs (imported, but not) | failed | stuck | unknown
Releases that end as nosubs or failed get a verdict and are hidden from future search results.
"""
import json
import threading
import time
from datetime import datetime

from . import db
from .arr import Arr, ArrError
from .langs import classify, names, parse_language_list, release_group

ACTIVE = ("sent", "downloading", "needs_import")
STUCK_AFTER = 72 * 3600          # give up waiting after 3 days
MEDIAINFO_WAIT = 2 * 3600        # how long to wait for Radarr/Sonarr to analyse a new file
_check_lock = threading.Lock()


def _app(kind, s):
    return (Arr(s["radarr_url"], s["radarr_key"], "Radarr") if kind == "movie"
            else Arr(s["sonarr_url"], s["sonarr_key"], "Sonarr"))


# ------------------------------------------------------------------ bookkeeping used by the rest of the app
def active_grabs():
    return db.q(f"SELECT * FROM grabs WHERE state IN ({','.join('?' * len(ACTIVE))})", ACTIVE)


def pending_index():
    """(movie ids, episode ids) that currently have a grab on the way."""
    movies, eps = set(), set()
    for g in active_grabs():
        if g["kind"] == "movie":
            movies.add(g["arr_id"])
        else:
            eps.update(json.loads(g["episode_ids"] or "[]"))
    return movies, eps


def is_pending(item, idx) -> bool:
    movies, eps = idx
    if item["kind"] == "movie":
        return item["arr_id"] in movies
    return bool(eps.intersection(json.loads(item["episode_ids"] or "[]")))


def verdicts() -> dict:
    """guid or lower-cased title -> verdict row."""
    out = {}
    for v in db.q("SELECT * FROM verdicts"):
        out[v["guid"]] = v
        out[(v["title"] or "").lower()] = v
    return out


def current_file_ids(kind, arr_id, series_id, episode_ids, app) -> list:
    """The files Radarr/Sonarr have right now, so a later change means a new import."""
    if kind == "movie":
        f = (app.get(f"/movie/{arr_id}") or {}).get("movieFile")
        return [f["id"]] if f else []
    wanted = set(episode_ids)
    return sorted({e["episodeFileId"] for e in app.get("/episode", seriesId=series_id) or []
                   if e["id"] in wanted and e.get("episodeFileId")})


def record(item_ids: list[str], result: dict, msg: str, app):
    items = [db.q("SELECT * FROM items WHERE id=?", (i,))[0] for i in item_ids if db.q("SELECT 1 FROM items WHERE id=?", (i,))]
    it = items[0]
    ep_ids = sorted({e for i in items for e in json.loads(i["episode_ids"] or "[]")})
    label = (f"{it['title']} ({it['year']})" if it["kind"] == "movie" else
             f"{it['series_title']} S{it['season']:02d}" +
             (f"E{it['episode']:02d}" if len(items) == 1 else f" ({len(items)} episodes)"))
    try:
        old = current_file_ids(it["kind"], it["arr_id"], it["series_id"], ep_ids, app)
    except ArrError:
        old = [i["file_id"] for i in items]
    db.x("INSERT INTO grabs(kind, arr_id, series_id, season, episode_ids, item_ids, old_file_ids, guid, title, label, "
         "grabbed_at, state, message, checked_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
         (it["kind"], it["arr_id"], it["series_id"], it["season"], json.dumps(ep_ids), json.dumps(item_ids),
          json.dumps(old), result["guid"], result["title"], label, time.time(), "sent",
          msg, None))


# ------------------------------------------------------------------ checking
def _ts(iso):
    try:
        return datetime.fromisoformat((iso or "").replace("Z", "+00:00")).timestamp()
    except ValueError:
        return 0


def _same(a, b):
    return (a or "").strip().lower() == (b or "").strip().lower()


def check_all() -> int:
    if not _check_lock.acquire(blocking=False):
        return 0
    try:
        grabs = active_grabs()
        if not grabs:
            return 0
        s = db.get_settings()
        queues = {}
        for g in grabs:
            try:
                app = _app(g["kind"], s)
                if g["kind"] not in queues:
                    q = app.get("/queue", pageSize=1000)
                    queues[g["kind"]] = (q or {}).get("records", []) if isinstance(q, dict) else (q or [])
                _check_one(g, app, queues[g["kind"]])
            except ArrError as e:
                db.x("UPDATE grabs SET message=?, checked_at=? WHERE id=?", (f"Check failed: {e}", time.time(), g["id"]))
        return len(grabs)
    finally:
        _check_lock.release()


def _new_files(g, app):
    """Return list of new file dicts (with mediaInfo) if a different file has been imported, else []."""
    old = set(json.loads(g["old_file_ids"] or "[]"))
    if g["kind"] == "movie":
        m = app.get(f"/movie/{g['arr_id']}")
        f = (m or {}).get("movieFile")
        return [f] if f and f.get("id") not in old else []
    wanted = set(json.loads(g["episode_ids"] or "[]"))
    eps = [e for e in app.get("/episode", seriesId=g["series_id"]) or [] if e["id"] in wanted]
    new_ids = {e.get("episodeFileId") for e in eps if e.get("episodeFileId") and e["episodeFileId"] not in old}
    if not new_ids:
        return []
    return [f for f in app.get("/episodefile", seriesId=g["series_id"]) or [] if f["id"] in new_ids]


def _check_one(g, app, queue):
    now = time.time()
    files = _new_files(g, app)
    if files:
        infos = [f.get("mediaInfo") for f in files]
        if not all(infos):
            if now - _imported_at(g, now) > MEDIAINFO_WAIT:
                return _finish(g, "unknown", "Imported, but Radarr/Sonarr never reported its subtitle tracks", "")
            return _set(g, g["state"], f"Imported — waiting for {app.name} to read the file's tracks")
        codes = set()
        for mi in infos:
            codes |= parse_language_list(mi.get("subtitles"))
        status = classify(codes)
        _update_items(g, files, codes, status)
        if status == "nordic":
            return _finish(g, "ok", f"Imported with {names(codes)} subtitles", names(codes))
        return _finish(g, "nosubs", f"Imported, but subtitles were: {names(codes) or 'none'} — release hidden from "
                                    f"future searches", names(codes))

    # Not imported yet: failed? in the queue?
    hist = (app.get("/history/movie", movieId=g["arr_id"]) if g["kind"] == "movie"
            else app.get("/history/series", seriesId=g["series_id"], seasonNumber=g["season"])) or []
    if isinstance(hist, dict):
        hist = hist.get("records", [])
    for h in hist:
        if (_same(h.get("sourceTitle"), g["title"]) and _ts(h.get("date")) >= g["grabbed_at"] - 300
                and h.get("eventType") in ("downloadFailed", "downloadIgnored")):
            why = (h.get("data") or {}).get("message") or h["eventType"]
            return _finish(g, "failed", f"Download failed: {why} — release hidden from future searches", "")

    for qi in queue:
        if _same(qi.get("title"), g["title"]):
            state = qi.get("trackedDownloadState") or ""
            msgs = "; ".join(m for sm in qi.get("statusMessages") or [] for m in sm.get("messages") or []) \
                or qi.get("errorMessage") or ""
            if state in ("failedPending", "failed"):
                return _finish(g, "failed", f"Download failed: {msgs or state} — release hidden from future searches", "")
            if qi.get("downloadId") and qi["downloadId"] != g.get("download_id"):
                db.x("UPDATE grabs SET download_id=? WHERE id=?", (qi["downloadId"], g["id"]))
                g = dict(g, download_id=qi["downloadId"])
            if qi.get("trackedDownloadStatus") == "warning" or state == "importBlocked":
                if (db.get_settings().get("auto_import") and g.get("download_id") and _only_upgrade_reasons(msgs)
                        and not g.get("import_tried")):
                    db.x("UPDATE grabs SET import_tried=1 WHERE id=?", (g["id"],))
                    try:
                        n = app.manual_import(g["download_id"])
                        return _set(g, "downloading", f"{app.name} said '{msgs}' — imported it anyway ({n}), "
                                                      f"checking the result…")
                    except ArrError as e:
                        msgs = f"{msgs}; automatic import failed: {e}"
                return _set(g, "needs_import", f"Downloaded but {app.name} won't import it automatically: "
                                               f"{msgs or state}. Press 'Import now', or import it in "
                                               f"{app.name} → Activity.")
            left = qi.get("sizeleft") or 0
            total = qi.get("size") or 0
            pct = f"{100 * (1 - left / total):.0f}% " if total else ""
            return _set(g, "downloading", f"{pct}{qi.get('status', 'downloading')}"
                                          + (f", {qi['timeleft']} left" if qi.get("timeleft") else ""))

    if now - g["grabbed_at"] > STUCK_AFTER:
        return _finish(g, "stuck", "Nothing happened for 3 days — not in the queue, not imported", "")
    return _set(g, g["state"], f"Not in {app.name}'s queue yet" if g["state"] == "sent"
                else f"Left the queue — waiting for {app.name} to import")


_UPGRADE_WORDS = ("upgrade", "custom format score", "equal or higher", "existing file", "not an improvement",
                  "quality cutoff", "already meets cutoff")


def _only_upgrade_reasons(msgs: str) -> bool:
    """True when every rejection is just 'the file you have is as good' — safe to import anyway."""
    parts = [p.strip().lower() for p in (msgs or "").split(";") if p.strip()]
    return bool(parts) and all(any(w in p for w in _UPGRADE_WORDS) for p in parts)


def import_now(grab_id: int) -> str:
    g = db.q("SELECT * FROM grabs WHERE id=?", (grab_id,))[0]
    if not g.get("download_id"):
        raise ArrError("Don't know which download this is yet — wait for the next check")
    app = _app(g["kind"], db.get_settings())
    n = app.manual_import(g["download_id"])
    _set(g, "downloading", f"Import started ({n}) — checking the result…")
    return f"Asked {app.name} to import {n}"


def _imported_at(g, now):
    # first check that saw the import; stored in finished_at temporarily while waiting for media info
    if not g["finished_at"]:
        db.x("UPDATE grabs SET finished_at=? WHERE id=?", (now, g["id"]))
        return now
    return g["finished_at"]


def _set(g, state, msg):
    db.x("UPDATE grabs SET state=?, message=?, checked_at=? WHERE id=?", (state, msg, time.time(), g["id"]))


def _finish(g, state, msg, subs):
    now = time.time()
    db.x("UPDATE grabs SET state=?, message=?, subs=?, checked_at=?, finished_at=? WHERE id=?",
         (state, msg, subs, now, now, g["id"]))
    verdict = {"ok": "ok", "nosubs": "nosubs", "failed": "failed"}.get(state)
    if verdict:
        db.x("INSERT INTO verdicts(guid, title, verdict, subs, ts) VALUES(?,?,?,?,?) ON CONFLICT(guid) DO UPDATE "
             "SET verdict=excluded.verdict, subs=excluded.subs, ts=excluded.ts", (g["guid"], g["title"], verdict, subs, now))
    _refresh_best(g)
    # A real imported file is the best evidence for the group list
    if state in ("ok", "nosubs"):
        grp = release_group(g["title"])
        col = "nordic" if state == "ok" else ("english" if "English" in (subs or "") else "none")
        if grp:
            db.x(f"INSERT INTO groups(grp, {col}, updated) VALUES(?, 1, ?) ON CONFLICT(grp) DO UPDATE "
                 f"SET {col}={col}+1, updated=excluded.updated", (grp, now))
    db.log(f"Grab of {g['title']} for {g['label']}: {msg}", "info" if state == "ok" else "warn")


def _update_items(g, files, codes, status):
    """Reflect the new file in the library list right away (the next scan replaces the rows anyway)."""
    f = files[0]
    for iid in json.loads(g["item_ids"] or "[]"):
        db.x("UPDATE items SET status=?, subs=?, file_id=?, file_name=?, release_group=? WHERE id=?",
             (status, names(codes), f.get("id"), f.get("relativePath"), f.get("releaseGroup"), iid))


def _refresh_best(g):
    """Recalculate 'better release found' for the grab's files, ignoring releases that turned out bad."""
    bad = {k for k, v in verdicts().items() if v["verdict"] in ("nosubs", "failed")}
    for iid in json.loads(g["item_ids"] or "[]"):
        rows = db.q("SELECT guid, title, status FROM results WHERE item_id=?", (iid,))
        res = [r["status"] for r in rows if r["guid"] not in bad and r["title"].lower() not in bad]
        best = "nordic" if "nordic" in res else "english" if "english" in res else "nothing"
        db.x("UPDATE items SET best_found=? WHERE id=? AND searched_at IS NOT NULL", (best, iid))


def dismiss(grab_id: int):
    db.x("UPDATE grabs SET dismissed=1 WHERE id=?", (grab_id,))


def forget_verdict(grab_id: int):
    g = db.q("SELECT guid FROM grabs WHERE id=?", (grab_id,))
    if g:
        db.x("DELETE FROM verdicts WHERE guid=?", (g[0]["guid"],))


def cancel(grab_id: int):
    """Stop tracking without a verdict (e.g. you removed it in Radarr yourself)."""
    db.x("UPDATE grabs SET state='cancelled', message='Stopped tracking', finished_at=? WHERE id=?",
         (time.time(), grab_id))
