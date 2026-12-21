import json
import os
import sqlite3
import threading
import time

DB_PATH = os.environ.get("SUBSCOUT_DB", "/config/subscout.db")
_lock = threading.RLock()
_conn: sqlite3.Connection | None = None

DEFAULT_SETTINGS = {
    "radarr_url": "",
    "radarr_key": "",
    "sonarr_url": "",
    "sonarr_key": "",
    "geek_url": "https://api.nzbgeek.info/api",
    "geek_key": "",
    "search_delay": 5,        # seconds between NZBGeek requests
    "daily_limit": 100,       # max NZBGeek API calls SubScout itself may use per day
    "english_ok": True,       # treat English-only as "good enough" (lower priority)
    "path_maps": "",          # 'Radarr/Sonarr path => SubScout path' lines, only if the container paths differ
    "probe_files": True,      # look inside files for closed captions / missing media info
    "auto_import": True,      # import "not an upgrade" downloads automatically (you chose to replace the file)
    "auto_enabled": False,    # nightly scan + search
    "auto_hour": 4,           # local hour for the nightly run
    "auto_count": 20,         # how many missing files to search per night
    "last_auto": "",
}
SECRET_KEYS = {"radarr_key", "sonarr_key", "geek_key"}

SCHEMA = """
CREATE TABLE IF NOT EXISTS settings (k TEXT PRIMARY KEY, v TEXT);
CREATE TABLE IF NOT EXISTS items (
    id TEXT PRIMARY KEY,            -- 'movie:123' or 'ep:456' (file-level)
    kind TEXT, arr_id INTEGER, file_id INTEGER,
    title TEXT, year INTEGER, series_title TEXT, season INTEGER, episode INTEGER,
    imdb TEXT, tvdb INTEGER, series_id INTEGER, episode_ids TEXT,
    file_name TEXT, release_group TEXT, quality TEXT, size INTEGER,
    subs TEXT, status TEXT,         -- status: nordic | english | none | unknown
    scanned_at REAL, searched_at REAL, best_found TEXT, ignored INTEGER DEFAULT 0
);
CREATE TABLE IF NOT EXISTS results (
    item_id TEXT, guid TEXT, title TEXT, grp TEXT, size INTEGER, pub TEXT,
    subs TEXT, subs_source TEXT, status TEXT, link TEXT, found_at REAL, grabbed_at REAL,
    PRIMARY KEY (item_id, guid)
);
CREATE TABLE IF NOT EXISTS groups (
    grp TEXT PRIMARY KEY, nordic INTEGER DEFAULT 0, english INTEGER DEFAULT 0, none INTEGER DEFAULT 0,
    lib_nordic INTEGER DEFAULT 0, lib_total INTEGER DEFAULT 0, pinned INTEGER DEFAULT 0, updated REAL
);
CREATE TABLE IF NOT EXISTS api_calls (ts REAL);
CREATE TABLE IF NOT EXISTS grabs (
    id INTEGER PRIMARY KEY AUTOINCREMENT, kind TEXT, arr_id INTEGER, series_id INTEGER, season INTEGER,
    episode_ids TEXT, item_ids TEXT, old_file_ids TEXT, guid TEXT, title TEXT, label TEXT,
    grabbed_at REAL, state TEXT, message TEXT, subs TEXT, checked_at REAL, finished_at REAL, dismissed INTEGER DEFAULT 0
);
CREATE TABLE IF NOT EXISTS probes (k TEXT PRIMARY KEY, cc INTEGER, subs TEXT, has_sub INTEGER);
CREATE TABLE IF NOT EXISTS verdicts (guid TEXT PRIMARY KEY, title TEXT, verdict TEXT, subs TEXT, ts REAL);
CREATE TABLE IF NOT EXISTS log (ts REAL, level TEXT, msg TEXT);
"""


def conn() -> sqlite3.Connection:
    global _conn
    with _lock:
        if _conn is None:
            os.makedirs(os.path.dirname(DB_PATH) or ".", exist_ok=True)
            _conn = sqlite3.connect(DB_PATH, check_same_thread=False, isolation_level=None)
            _conn.row_factory = sqlite3.Row
            _conn.execute("PRAGMA journal_mode=WAL")
            _conn.executescript(SCHEMA)
            for tbl, col in (("grabs", "download_id TEXT"), ("grabs", "import_tried INTEGER DEFAULT 0"),
                             ("items", "path TEXT"), ("items", "cc INTEGER DEFAULT 0")):  # added after first release
                try:
                    _conn.execute(f"ALTER TABLE {tbl} ADD COLUMN {col}")
                except sqlite3.OperationalError:
                    pass
        return _conn


def q(sql, args=()):
    with _lock:
        return [dict(r) for r in conn().execute(sql, args).fetchall()]


def x(sql, args=()):
    with _lock:
        return conn().execute(sql, args)


def get_settings() -> dict:
    s = dict(DEFAULT_SETTINGS)
    for r in q("SELECT k, v FROM settings"):
        s[r["k"]] = json.loads(r["v"])
    return s


def save_settings(new: dict):
    for k, v in new.items():
        if k not in DEFAULT_SETTINGS:
            continue
        if k in SECRET_KEYS and (v is None or v == "" or v == "********"):
            continue  # keep existing secret when the field is left untouched
        x("INSERT INTO settings(k, v) VALUES(?, ?) ON CONFLICT(k) DO UPDATE SET v=excluded.v", (k, json.dumps(v)))


def public_settings() -> dict:
    s = get_settings()
    for k in SECRET_KEYS:
        s[k] = "********" if s.get(k) else ""
    return s


def log(msg, level="info"):
    x("INSERT INTO log VALUES(?, ?, ?)", (time.time(), level, msg))
    x("DELETE FROM log WHERE ts < ?", (time.time() - 14 * 86400,))


def api_calls_today() -> int:
    return q("SELECT COUNT(*) n FROM api_calls WHERE ts > ?", (time.time() - 86400,))[0]["n"]


def record_api_call():
    x("INSERT INTO api_calls VALUES(?)", (time.time(),))
    x("DELETE FROM api_calls WHERE ts < ?", (time.time() - 2 * 86400,))
