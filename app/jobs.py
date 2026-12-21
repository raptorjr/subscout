"""Background jobs: library scan, NZBGeek search, grabbing, group statistics, custom-format sync."""
import json
import re
import threading
import time
import traceback

from . import db
from .arr import Arr, ArrError, regex_spec
from .geek import Geek, GeekError, LimitReached
from . import probe, tracker
from .langs import classify, names, parse_language_list, parse_release_name, release_group

_state = {"running": None, "progress": 0, "total": 0, "message": "", "started": None, "stop": False}
_job_lock = threading.Lock()


def state():
    return dict(_state, api_today=db.api_calls_today())


def start(name, fn, *args):
    if not _job_lock.acquire(blocking=False):
        raise RuntimeError(f"Another job is running: {_state['running']}")

    def run():
        _state.update(running=name, progress=0, total=0, message="Starting…", started=time.time(), stop=False)
        try:
            fn(*args)
        except LimitReached as e:
            _state["message"] = str(e)
            db.log(str(e), "warn")
        except Exception as e:  # noqa: BLE001
            _state["message"] = f"Failed: {e}"
            db.log(f"{name} failed: {e}\n{traceback.format_exc()}", "error")
        finally:
            _state["running"] = None
            _job_lock.release()

    threading.Thread(target=run, daemon=True).start()


def stop():
    _state["stop"] = True


def _radarr(s):
    return Arr(s["radarr_url"], s["radarr_key"], "Radarr")


def _sonarr(s):
    return Arr(s["sonarr_url"], s["sonarr_key"], "Sonarr")


def _status(codes: set[str], has_info: bool) -> str:
    return classify(codes) if has_info else "unknown"


# ---------------------------------------------------------------- scan
def scan():
    s = db.get_settings()
    seen = set()
    now = time.time()
    if s["radarr_url"] and s["radarr_key"]:
        _state["message"] = "Reading movies from Radarr…"
        movies = _radarr(s).get("/movie")
        files = [m for m in movies if m.get("hasFile") and m.get("movieFile")]
        _state.update(total=len(files), progress=0)
        for m in files:
            f = m["movieFile"]
            mi = f.get("mediaInfo") or {}
            codes = parse_language_list(mi.get("subtitles"))
            iid = f"movie:{f['id']}"
            seen.add(iid)
            _upsert_item(iid, kind="movie", arr_id=m["id"], file_id=f["id"], title=m.get("title"), path=f.get("path"),
                         year=m.get("year"), imdb=m.get("imdbId"), file_name=f.get("relativePath"),
                         release_group=f.get("releaseGroup") or release_group(f.get("relativePath") or ""),
                         quality=((f.get("quality") or {}).get("quality") or {}).get("name"),
                         size=f.get("size"), subs=names(codes), status=_status(codes, bool(mi)), scanned_at=now)
            _state["progress"] += 1
    if s["sonarr_url"] and s["sonarr_key"]:
        son = _sonarr(s)
        series = son.get("/series")
        _state.update(total=_state["total"] + len(series))
        for se in series:
            if _state["stop"]:
                break
            _state["message"] = f"Sonarr: {se.get('title')}"
            if not (se.get("statistics") or {}).get("episodeFileCount", 1):
                _state["progress"] += 1
                continue
            efiles = son.get("/episodefile", seriesId=se["id"])
            eps = son.get("/episode", seriesId=se["id"])
            by_file: dict[int, list] = {}
            for e in eps:
                if e.get("episodeFileId"):
                    by_file.setdefault(e["episodeFileId"], []).append(e)
            for f in efiles:
                mi = f.get("mediaInfo") or {}
                codes = parse_language_list(mi.get("subtitles"))
                fe = sorted(by_file.get(f["id"], []), key=lambda e: e["episodeNumber"])
                iid = f"ep:{f['id']}"
                seen.add(iid)
                _upsert_item(iid, kind="episode", arr_id=se["id"], file_id=f["id"], title=se.get("title"),
                             path=f.get("path"),
                             year=se.get("year"), series_title=se.get("title"),
                             season=f.get("seasonNumber"), episode=fe[0]["episodeNumber"] if fe else None,
                             tvdb=se.get("tvdbId"), series_id=se["id"],
                             episode_ids=json.dumps([e["id"] for e in fe]), file_name=f.get("relativePath"),
                             release_group=f.get("releaseGroup") or release_group(f.get("relativePath") or ""),
                             quality=((f.get("quality") or {}).get("quality") or {}).get("name"),
                             size=f.get("size"), subs=names(codes), status=_status(codes, bool(mi)), scanned_at=now)
            _state["progress"] += 1
    if s.get("probe_files") and not _state["stop"]:
        _probe_files(s)
    if not _state["stop"]:
        # remove files that no longer exist in Radarr/Sonarr
        for r in db.q("SELECT id FROM items"):
            if r["id"] not in seen:
                db.x("DELETE FROM items WHERE id=?", (r["id"],))
                db.x("DELETE FROM results WHERE item_id=?", (r["id"],))
    _rebuild_library_groups()
    c = {r["status"]: r["n"] for r in db.q("SELECT status, COUNT(*) n FROM items GROUP BY status")}
    _state["message"] = (f"Scan done: {c.get('nordic', 0)} Nordic, {c.get('english', 0)} English only, "
                         f"{c.get('none', 0)} without subs, {c.get('unknown', 0)} unknown")
    db.log(_state["message"])


def _probe_files(s):
    """Look inside files that seem to lack subtitles: closed captions, or tracks Radarr/Sonarr didn't report."""
    maps = probe.parse_maps(s.get("path_maps"))
    rows = db.q("SELECT id, path, size, status FROM items WHERE status IN ('none','unknown') AND path IS NOT NULL")
    _state.update(total=len(rows), progress=0)
    unreachable = cc = fixed = 0
    for i, r in enumerate(rows):
        if _state["stop"]:
            return
        _state.update(progress=i, message=f"Looking inside files for captions ({i}/{len(rows)})")
        lp = probe.local_path(r["path"], maps)
        if not lp:
            unreachable += 1
            if unreachable >= 20 and unreachable == i + 1:
                break  # media isn't mounted at all — no point checking the rest
            continue
        try:
            res = probe.cached_probe(f"{r['id']}:{r['size']}", lp)
        except Exception as e:  # noqa: BLE001
            db.log(f"ffprobe {lp}: {e}", "warn")
            continue
        codes = set(res["subs"])
        if res["cc"]:
            codes.add("en")
        status = classify(codes)
        if status == "none":
            if r["status"] == "unknown" and not res["has_sub_tracks"]:
                db.x("UPDATE items SET status='none' WHERE id=?", (r["id"],))  # now we know: no subtitles
                fixed += 1
            continue
        label = names(codes - ({"en"} if res["cc"] and "en" not in res["subs"] else set()))
        if res["cc"] and "en" not in res["subs"]:
            label = ", ".join(x for x in (label, "English (captions)") if x)
        db.x("UPDATE items SET status=?, subs=?, cc=? WHERE id=?", (status, label, int(res["cc"]), r["id"]))
        cc += int(res["cc"])
        fixed += 1
    _state["progress"] = _state["total"]
    if unreachable and unreachable == len(rows):
        db.log("Can't reach the media files, so closed captions aren't detected — see Settings → Media files", "warn")
    elif cc or fixed:
        db.log(f"Looked inside files: {cc} with closed captions, {fixed} updated")


_ITEM_COLS = ["path", "cc", "kind", "arr_id", "file_id", "title", "year", "series_title", "season", "episode", "imdb", "tvdb",
              "series_id", "episode_ids", "file_name", "release_group", "quality", "size", "subs", "status",
              "scanned_at"]


def _upsert_item(iid, **v):
    cols = [c for c in _ITEM_COLS if c in v]
    db.x(f"INSERT INTO items(id,{','.join(cols)}) VALUES(?{',?' * len(cols)}) "
         f"ON CONFLICT(id) DO UPDATE SET {','.join(f'{c}=excluded.{c}' for c in cols)}",
         (iid, *[v[c] for c in cols]))


# ---------------------------------------------------------------- groups
def _rebuild_library_groups():
    db.x("UPDATE groups SET lib_nordic=0, lib_total=0")
    for r in db.q("SELECT release_group g, SUM(status='nordic') n, COUNT(*) t FROM items "
                  "WHERE release_group IS NOT NULL AND release_group!='' AND status!='unknown' GROUP BY release_group"):
        db.x("INSERT INTO groups(grp, lib_nordic, lib_total, updated) VALUES(?,?,?,?) ON CONFLICT(grp) DO UPDATE "
             "SET lib_nordic=excluded.lib_nordic, lib_total=excluded.lib_total, updated=excluded.updated",
             (r["g"], r["n"], r["t"], time.time()))


def _count_group(grp, status):
    if not grp or status not in ("nordic", "english", "none"):
        return
    db.x(f"INSERT INTO groups(grp, {status}, updated) VALUES(?, 1, ?) ON CONFLICT(grp) DO UPDATE "
         f"SET {status}={status}+1, updated=excluded.updated", (grp, time.time()))


def group_scores() -> dict[str, float]:
    out = {}
    for g in db.q("SELECT * FROM groups"):
        good = g["nordic"] + g["lib_nordic"]
        total = g["nordic"] + g["english"] + g["none"] + g["lib_total"]
        out[g["grp"].lower()] = (good + 0.5) / (total + 2) + (1.0 if g["pinned"] else 0)  # smoothed
    return out


def groups_list():
    rows = db.q("SELECT * FROM groups")
    sc = group_scores()
    for g in rows:
        g["score"] = round(sc.get(g["grp"].lower(), 0) * 100)
        g["seen"] = g["nordic"] + g["english"] + g["none"] + g["lib_total"]
    rows.sort(key=lambda g: (-g["pinned"], -(g["nordic"] + g["lib_nordic"]), -g["score"]))
    return [g for g in rows if g["nordic"] + g["lib_nordic"] > 0 or g["pinned"] or g["seen"] >= 3]


# ---------------------------------------------------------------- search
def _result_status(r):
    if r["subs"]:
        codes = parse_language_list(r["subs"])
        return classify(codes), "indexer", names(codes) or r["subs"]
    codes, guess = parse_release_name(r["title"])
    if codes:
        return classify(codes), ("name?" if guess else "name"), names(codes)
    return "unknown", "", ""


_EP_RX = re.compile(r"(?i)\bS(\d{1,2})[ ._-]?E(\d{1,3})(?:[ ._-]?E?(\d{1,3}))?")
_SEASON_RX = re.compile(r"(?i)\bS(\d{1,2})\b(?![ ._-]?E\d)")


def _matches_episode(title, season, episode):
    m = _EP_RX.search(title)
    if m:
        s, e1 = int(m.group(1)), int(m.group(2))
        e2 = int(m.group(3)) if m.group(3) else e1
        return s == season and e1 <= (episode or -1) <= e2
    m = _SEASON_RX.search(title)
    return bool(m and int(m.group(1)) == season)  # season pack


def _store_results(item_ids_for, results):
    """item_ids_for: function(result) -> list of item ids it applies to."""
    now = time.time()
    seen_guids = set()
    for r in results:
        status, src, subs = _result_status(r)
        grp = release_group(r["title"])
        if (r["guid"] not in seen_guids and src == "indexer"
                and not db.q("SELECT 1 FROM results WHERE guid=? LIMIT 1", (r["guid"],))):
            _count_group(grp, status)  # learn only from confirmed indexer info, once per release
        seen_guids.add(r["guid"])
        for iid in item_ids_for(r):
            db.x("INSERT INTO results(item_id,guid,title,grp,size,pub,subs,subs_source,status,link,found_at) "
                 "VALUES(?,?,?,?,?,?,?,?,?,?,?) ON CONFLICT(item_id,guid) DO UPDATE SET subs=excluded.subs, "
                 "subs_source=excluded.subs_source, status=excluded.status, link=excluded.link",
                 (iid, r["guid"], r["title"], grp, r["size"], r["pub"], subs, src, status, r["link"], now))


def _update_best(iid):
    rank = {"nordic": 3, "english": 2}
    bad = {g for g, v in tracker.verdicts().items() if v["verdict"] in ("nosubs", "failed")}
    rows = [r for r in db.q("SELECT guid, title, status FROM results WHERE item_id=?", (iid,))
            if r["guid"] not in bad and r["title"].lower() not in bad]
    best = max((r["status"] for r in rows), key=lambda s: rank.get(s, 0), default=None)
    db.x("UPDATE items SET searched_at=?, best_found=? WHERE id=?",
         (time.time(), best if best in rank else "nothing", iid))


def search(item_ids: list[str]):
    s = db.get_settings()
    geek = Geek(s)
    items = [db.q("SELECT * FROM items WHERE id=?", (i,))[0] for i in item_ids if db.q("SELECT 1 FROM items WHERE id=?", (i,))]
    # Group episodes by series+season so several missing episodes cost one API call.
    units = []
    seasons: dict[tuple, list] = {}
    for it in items:
        if it["kind"] == "movie":
            units.append(("movie", it, [it]))
        else:
            seasons.setdefault((it["series_id"], it["season"]), []).append(it)
    for (_sid, _season), eps in seasons.items():
        if len(eps) >= 2:
            units.append(("season", eps[0], eps))
        else:
            units.append(("episode", eps[0], eps))
    _state.update(total=len(units), progress=0)
    found = 0
    for kind, it, covered in units:
        if _state["stop"]:
            _state["message"] = "Stopped"
            break
        label = (f"{it['title']} ({it['year']})" if kind == "movie" else
                 f"{it['series_title']} S{it['season']:02d}" + (f"E{it['episode']:02d}" if kind == "episode" else ""))
        _state["message"] = f"Searching {label}"
        try:
            if kind == "movie":
                if not it["imdb"]:
                    db.log(f"{label}: no IMDb id, skipped", "warn")
                    _state["progress"] += 1
                    continue
                res = geek.movie(it["imdb"])
                _store_results(lambda r, i=it: [i["id"]], res)
            else:
                res = geek.tv(it["tvdb"], it["season"], it["episode"] if kind == "episode" else None)
                _store_results(lambda r, c=covered: [e["id"] for e in c
                                                     if _matches_episode(r["title"], e["season"], e["episode"])], res)
        except LimitReached:
            raise
        except GeekError as e:
            db.log(f"{label}: {e}", "warn")
        for c in covered:
            _update_best(c["id"])
            if db.q("SELECT best_found FROM items WHERE id=?", (c["id"],))[0]["best_found"] == "nordic":
                found += 1
        _state["progress"] += 1
    else:
        _state["message"] = f"Search done: Nordic-sub releases found for {found} of {len(items)} files"
    db.log(f"Search: {len(units)} NZBGeek searches, Nordic found for {found}")


def search_missing(limit: int, where: str = "status!='nordic' AND ignored=0", args=()):
    s = db.get_settings()
    # Files never searched come first; English-only files come after files with no subs when English is acceptable.
    eng_last = "(status='english')," if s.get("english_ok") else ""
    idx = tracker.pending_index()
    rows = [r for r in db.q(f"SELECT * FROM items WHERE ({where}) AND status IN ('none','english','unknown') "
                            f"ORDER BY (searched_at IS NOT NULL), {eng_last} searched_at, title", args)
            if not tracker.is_pending(r, idx)][:limit]
    if not rows:
        _state["message"] = "Nothing to search in the current filter"
        return
    search([r["id"] for r in rows])


# ---------------------------------------------------------------- grab
def grab(item_id: str, guid: str) -> str:
    s = db.get_settings()
    it = db.q("SELECT * FROM items WHERE id=?", (item_id,))[0]
    r = db.q("SELECT * FROM results WHERE item_id=? AND guid=?", (item_id, guid))[0]
    if db.q(f"SELECT 1 FROM grabs WHERE guid=? AND state IN ({','.join('?' * len(tracker.ACTIVE))})",
            (guid, *tracker.ACTIVE)):
        raise ArrError("This release is already on its way — see the Grabs tab")
    app = _radarr(s) if it["kind"] == "movie" else _sonarr(s)
    rej = app.push_release(r["title"], r["link"], r["pub"])
    if rej:
        # The app's normal rules refused it (usually "not an upgrade"). Use its interactive search,
        # which is the same as clicking the release in Radarr/Sonarr yourself.
        if it["kind"] == "movie":
            searches = [{"movieId": it["arr_id"]}]
        else:
            season = {"seriesId": it["series_id"], "seasonNumber": it["season"]}
            ep = {"episodeId": json.loads(it["episode_ids"])[0]} if json.loads(it["episode_ids"] or "[]") else None
            searches = ([ep, season] if _EP_RX.search(r["title"]) else [season, ep])
            searches = [x for x in searches if x]
        if not app.interactive_grab(r["title"], r["guid"], searches):
            raise ArrError(f"{app.name} refused it ({'; '.join(rej)}), and the release didn't show up in "
                           f"{app.name}'s own search either, so it can't be sent as a manual grab")
        msg = f"Sent to {app.name} as a manual grab (normal rules said: {'; '.join(rej)})"
    else:
        msg = f"Sent to {app.name}"
    db.x("UPDATE results SET grabbed_at=? WHERE guid=?", (time.time(), guid))
    # A season pack covers every episode it was found for in this season
    covered = [x["item_id"] for x in db.q("SELECT item_id FROM results WHERE guid=?", (guid,))] \
        if it["kind"] == "episode" and not _EP_RX.search(r["title"]) else [item_id]
    if item_id not in covered:
        covered.append(item_id)
    tracker.record(covered, r, msg, app)
    db.log(f"Grabbed {r['title']} for {it['title']}: {msg}")
    return msg + ". Follow it in the Grabs tab."


# ---------------------------------------------------------------- custom formats
TAG_REGEX = r"\b(NORDiC|SWESUB|NORSUB|SWE\.?SUBS?|NOR\.?SUBS?|SCANDiNAVIAN)\b"


def sync_custom_formats():
    s = db.get_settings()
    top = [g["grp"] for g in groups_list() if g["pinned"] or (g["nordic"] + g["lib_nordic"]) >= 2][:60]
    done = []
    for app in ([_radarr(s)] if s["radarr_key"] else []) + ([_sonarr(s)] if s["sonarr_key"] else []):
        app.upsert_custom_format("SubScout - Nordic subs tag",
                                 [regex_spec("Tag", "ReleaseTitleSpecification", TAG_REGEX)])
        if top:
            grp_rx = r"^(" + "|".join(re.escape(g) for g in top) + r")$"
            app.upsert_custom_format("SubScout - Nordic sub groups",
                                     [regex_spec("Groups", "ReleaseGroupSpecification", grp_rx)])
        done.append(app.name)
    return done, len(top)
