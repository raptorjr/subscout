import os
import threading
import time

from fastapi import Body, FastAPI, HTTPException
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles

from . import db, jobs, tracker
from .arr import Arr, ArrError
from .geek import Geek, GeekError

app = FastAPI(title="SubScout")
STATIC = os.path.join(os.path.dirname(__file__), "static")
app.mount("/static", StaticFiles(directory=STATIC), name="static")


@app.get("/")
def index():
    return FileResponse(os.path.join(STATIC, "index.html"), headers={"Cache-Control": "no-store"})


@app.get("/api/settings")
def get_settings():
    return db.public_settings()


@app.post("/api/settings")
def save_settings(body: dict = Body(...)):
    db.save_settings(body)
    return db.public_settings()


@app.post("/api/test/{what}")
def test(what: str):
    s = db.get_settings()
    try:
        if what == "radarr":
            v = Arr(s["radarr_url"], s["radarr_key"], "Radarr").status()
            return {"ok": True, "msg": f"Radarr {v.get('version')} OK"}
        if what == "sonarr":
            v = Arr(s["sonarr_url"], s["sonarr_key"], "Sonarr").status()
            return {"ok": True, "msg": f"Sonarr {v.get('version')} OK"}
        if what == "media":
            from . import probe
            sample = [r["path"] for r in db.q("SELECT path FROM items WHERE path IS NOT NULL "
                                              "GROUP BY kind ORDER BY RANDOM() LIMIT 2")]
            sample += [r["path"] for r in db.q("SELECT path FROM items WHERE path IS NOT NULL ORDER BY RANDOM() LIMIT 3")]
            return probe.check_access(sample, probe.parse_maps(s.get("path_maps")))
        if what == "geek":
            Geek(s).test()
            return {"ok": True, "msg": "NZBGeek API key OK"}
    except (ArrError, GeekError, Exception) as e:  # noqa: BLE001
        return {"ok": False, "msg": str(e)}
    raise HTTPException(404)


@app.get("/api/summary")
def summary():
    idx = tracker.pending_index()
    c, f = {}, {}
    for r in db.q("SELECT kind, arr_id, episode_ids, status, best_found FROM items WHERE ignored=0"):
        if tracker.is_pending(r, idx):
            continue
        c[r["status"]] = c.get(r["status"], 0) + 1
        if r["status"] != "nordic":
            f[r["best_found"]] = f.get(r["best_found"], 0) + 1
    g = {r["state"]: r["n"] for r in db.q("SELECT state, COUNT(*) n FROM grabs WHERE dismissed=0 GROUP BY state")}
    return {"counts": c, "found": f, "job": jobs.state(), "grabs": g,
            "last_scan": (db.q("SELECT MAX(scanned_at) t FROM items")[0]["t"])}


def item_filter(status="missing", kind="all", q="", found="all"):
    where, args = ["1=1"], []
    if status == "missing":
        where.append("status!='nordic' AND ignored=0")
    elif status == "ignored":
        where.append("ignored=1")
    elif status != "all":
        where.append("status=? AND ignored=0")
        args.append(status)
    if kind in ("movie", "episode"):
        where.append("kind=?")
        args.append(kind)
    if found == "nordic":
        where.append("best_found='nordic'")
    elif found == "unsearched":
        where.append("searched_at IS NULL")
    if q:
        where.append("(title LIKE ? OR file_name LIKE ?)")
        args += [f"%{q}%", f"%{q}%"]
    return " AND ".join(where), args


@app.get("/api/items")
def items(status: str = "missing", kind: str = "all", q: str = "", found: str = "all"):
    where, args = item_filter(status, kind, q, found)
    idx = tracker.pending_index()
    rows = []
    for r in db.q(f"SELECT * FROM items WHERE {where} ORDER BY title, season, episode", args):
        r["pending"] = tracker.is_pending(r, idx)
        if status == "all" or not r["pending"]:
            rows.append(r)
    return rows[:3000]


@app.get("/api/items/{item_id}/results")
def item_results(item_id: str, all: int = 0):
    verd = tracker.verdicts()
    rows, hidden = [], 0
    for r in db.q("SELECT * FROM results WHERE item_id=?", (item_id,)):
        v = verd.get(r["guid"]) or verd.get(r["title"].lower())
        r["verdict"] = v["verdict"] if v else None
        r["verdict_subs"] = v["subs"] if v else None
        if r["verdict"] in ("nosubs", "failed") and not all:
            hidden += 1
            continue
        rows.append(r)
    sc = jobs.group_scores()
    rank = {"nordic": 3, "english": 2, "unknown": 1, "none": 0}
    src = {"indexer": 2, "name": 1, "name?": 0, "": 0}
    for r in rows:
        r["group_score"] = round(sc.get((r["grp"] or "").lower(), 0) * 100)
        r.pop("link", None)  # contains the API key — never sent to the browser
    rows.sort(key=lambda r: (r["verdict"] in ("nosubs", "failed"), -(r["verdict"] == "ok"),
                             -rank.get(r["status"], 0), -src.get(r["subs_source"], 0),
                             -r["group_score"], -(r["size"] or 0)))
    return {"results": rows, "hidden": hidden}


@app.get("/api/grabs")
def grabs():
    rows = db.q("SELECT * FROM grabs WHERE dismissed=0 ORDER BY grabbed_at DESC LIMIT 200")
    for r in rows:
        r["active"] = r["state"] in tracker.ACTIVE
    return rows


@app.post("/api/grabs/check")
def grabs_check():
    n = tracker.check_all()
    return {"ok": True, "msg": f"Checked {n} grab(s)" if n else "Nothing to check"}


@app.post("/api/grabs/{grab_id}/{action}")
def grab_action(grab_id: int, action: str):
    if action == "dismiss":
        tracker.dismiss(grab_id)
    elif action == "cancel":
        tracker.cancel(grab_id)
    elif action == "unhide":
        tracker.forget_verdict(grab_id)
    elif action == "import":
        try:
            return {"ok": True, "msg": tracker.import_now(grab_id)}
        except (ArrError, IndexError) as e:
            return {"ok": False, "msg": str(e)}
    else:
        raise HTTPException(404)
    return {"ok": True}


@app.post("/api/items/ignore")
def ignore_many(body: dict = Body(...)):
    ids = list(body.get("ids") or [])
    for i in ids:
        db.x("UPDATE items SET ignored=? WHERE id=?", (1 if body.get("ignored") else 0, i))
    return {"ok": True, "msg": f"{'Ignored' if body.get('ignored') else 'Un-ignored'} {len(ids)} file(s)"}


@app.post("/api/items/{item_id}/ignore")
def ignore(item_id: str, body: dict = Body(...)):
    db.x("UPDATE items SET ignored=? WHERE id=?", (1 if body.get("ignored") else 0, item_id))
    return {"ok": True}


@app.post("/api/scan")
def scan():
    _start("Library scan", jobs.scan)
    return jobs.state()


@app.post("/api/search")
def search(body: dict = Body(...)):
    if body.get("ids"):
        _start("Search", jobs.search, list(body["ids"]))
    else:
        f = body.get("filter") or {}
        where, args = item_filter(f.get("status", "missing"), f.get("kind", "all"), f.get("q", ""), f.get("found", "all"))
        _start("Search missing", jobs.search_missing, int(body.get("limit") or 20), where, args)
    return jobs.state()


@app.post("/api/stop")
def stop():
    jobs.stop()
    return jobs.state()


@app.post("/api/grab")
def grab(body: dict = Body(...)):
    try:
        return {"ok": True, "msg": jobs.grab(body["item_id"], body["guid"])}
    except (ArrError, IndexError, KeyError) as e:
        return {"ok": False, "msg": str(e) or "Not found"}


@app.get("/api/groups")
def groups():
    return jobs.groups_list()


@app.post("/api/groups/{grp}/pin")
def pin(grp: str, body: dict = Body(...)):
    db.x("INSERT INTO groups(grp, pinned) VALUES(?, ?) ON CONFLICT(grp) DO UPDATE SET pinned=excluded.pinned",
         (grp, 1 if body.get("pinned") else 0))
    return {"ok": True}


@app.post("/api/customformats")
def customformats():
    try:
        apps, n = jobs.sync_custom_formats()
        return {"ok": True, "msg": f"Custom formats updated in {', '.join(apps) or 'nothing'} ({n} groups)"}
    except ArrError as e:
        return {"ok": False, "msg": str(e)}


@app.get("/api/job")
def job():
    return jobs.state()


@app.get("/api/log")
def log():
    return db.q("SELECT * FROM log ORDER BY ts DESC LIMIT 200")


def _nightly():
    s = db.get_settings()
    jobs.scan()
    jobs.search_missing(int(s.get("auto_count") or 20))


def _scheduler():
    while True:
        time.sleep(60)
        try:
            s = db.get_settings()
            today = time.strftime("%Y-%m-%d")
            if (s.get("auto_enabled") and time.localtime().tm_hour == int(s.get("auto_hour") or 4)
                    and s.get("last_auto") != today and not jobs.state()["running"]):
                db.save_settings({"last_auto": today})
                jobs.start("Nightly run", _nightly)
        except Exception as e:  # noqa: BLE001
            db.log(f"Scheduler: {e}", "error")


threading.Thread(target=_scheduler, daemon=True).start()


def _tracker_loop():
    while True:
        time.sleep(120)
        try:
            tracker.check_all()
        except Exception as e:  # noqa: BLE001
            db.log(f"Grab tracker: {e}", "error")


threading.Thread(target=_tracker_loop, daemon=True).start()


def _start(name, fn, *args):
    try:
        jobs.start(name, fn, *args)
    except RuntimeError as e:
        raise HTTPException(409, str(e)) from e
