"""Fake Radarr, Sonarr and NZBGeek for local testing. Run: uvicorn tests.mock_servers:app --port 9999"""
from fastapi import FastAPI, Request
from fastapi.responses import Response

app = FastAPI()
PUSHED, GRABBED, CFS, QUEUE, HIST = [], [], [], [], []

MOVIES = [
    {"id": 1, "title": "Dune Part Two", "year": 2024, "imdbId": "tt15239678", "hasFile": True,
     "movieFile": {"id": 11, "relativePath": "Dune.Part.Two.2024.1080p.BluRay.x264-SPARKS.mkv", "releaseGroup": "SPARKS",
                   "size": 9_000_000_000, "quality": {"quality": {"name": "Bluray-1080p"}}, "mediaInfo": {"subtitles": "English"}}},
    {"id": 2, "title": "Oppenheimer", "year": 2023, "imdbId": "tt15398776", "hasFile": True,
     "movieFile": {"id": 12, "relativePath": "Oppenheimer.2023.NORDiC.1080p.WEB-DL-NORViNE.mkv", "releaseGroup": "NORViNE",
                   "size": 7_000_000_000, "quality": {"quality": {"name": "WEBDL-1080p"}}, "mediaInfo": {"subtitles": "English/Swedish/Norwegian/Danish"}}},
    {"id": 3, "title": "Heat", "year": 1995, "imdbId": "tt0113277", "hasFile": True,
     "movieFile": {"id": 13, "relativePath": "Heat.1995.720p-GRP.mkv", "path": "/media/movies/Heat.mkv", "releaseGroup": "GRP",
                   "size": 4_000_000_000, "quality": {"quality": {"name": "Bluray-720p"}}, "mediaInfo": {"subtitles": ""}}},
    {"id": 4, "title": "No File", "year": 2020, "hasFile": False},
]
SERIES = [{"id": 7, "title": "Bron", "year": 2011, "tvdbId": 252019, "statistics": {"episodeFileCount": 2}}]
EPFILES = [{"id": 70, "seasonNumber": 1, "relativePath": "Bron.S01E01.1080p-XYZ.mkv", "path": "/media/series/Bron/e1.mkv", "releaseGroup": "XYZ",
            "quality": {"quality": {"name": "HDTV-1080p"}}, "size": 1, "mediaInfo": {"subtitles": "eng"}},
           {"id": 71, "seasonNumber": 1, "relativePath": "Bron.S01E02.1080p-XYZ.mkv", "path": "/media/series/Bron/e2.mkv", "releaseGroup": "XYZ",
            "quality": {"quality": {"name": "HDTV-1080p"}}, "size": 1, "mediaInfo": {}}]
EPISODES = [{"id": 700, "seasonNumber": 1, "episodeNumber": 1, "episodeFileId": 70},
            {"id": 701, "seasonNumber": 1, "episodeNumber": 2, "episodeFileId": 71}]


def key_ok(req):
    return req.headers.get("x-api-key") == "k"


@app.get("/radarr/api/v3/system/status")
@app.get("/sonarr/api/v3/system/status")
def status(request: Request):
    return {"version": "5.0"} if key_ok(request) else Response(status_code=401)


@app.get("/radarr/api/v3/movie")
def movies():
    return MOVIES


@app.get("/sonarr/api/v3/series")
def series():
    return SERIES


@app.get("/sonarr/api/v3/episodefile")
def epfiles(seriesId: int):
    return EPFILES


@app.get("/sonarr/api/v3/episode")
def episodes(seriesId: int):
    return EPISODES


@app.post("/radarr/api/v3/release/push")
@app.post("/sonarr/api/v3/release/push")
async def push(request: Request):
    b = await request.json()
    PUSHED.append(b)
    if "REJECTME" not in b["title"]:
        QUEUE.append({"title": b["title"], "downloadId": "SAB_" + str(len(PUSHED)), "status": "downloading", "trackedDownloadStatus": "ok",
                      "trackedDownloadState": "downloading", "size": 100, "sizeleft": 40, "timeleft": "00:05:00"})
    if "REJECTME" in b["title"] or "BluRay-NORDiCGRP" in b["title"]:
        return [{"title": b["title"], "rejected": True, "rejections": [
            "Existing file on disk has a equal or higher Custom Format score: 0", "Episode is not monitored"]}]
    return [{"title": b["title"], "rejected": False}]


COMMANDS = []


@app.get("/radarr/api/v3/release")
@app.get("/sonarr/api/v3/release")
def releases(request: Request):
    p = dict(request.query_params)
    SEARCHES.append(p)
    if "seasonNumber" in p:   # Sonarr shows the obfuscated pack under a cleaned-up title
        return [{"title": "Bron S01 1080p BluRay NORDiCGRP", "guid": "t2", "indexerId": 4}]
    if "episodeId" in p:
        return [{"title": "something else", "guid": "zzz", "indexerId": 4}]
    return [{"title": "Dune.Part.Two.2024.REJECTME.NORDiC.1080p-GRP2", "guid": "g-x", "indexerId": 3}]


SEARCHES = []


@app.get("/{a}/api/v3/manualimport")
def manualimport(a: str, downloadId: str):
    if a == "radarr":
        return [{"path": f"/downloads/{downloadId}/movie.mkv", "movie": {"id": 1}, "quality": {"q": 1},
                 "languages": [{"id": 1}], "releaseGroup": "GRP2", "rejections": [{"reason": "Not an upgrade"}]},
                {"path": f"/downloads/{downloadId}/sample.mkv", "rejections": [{"reason": "Sample"}]}]
    return [{"path": f"/downloads/{downloadId}/e1.mkv", "series": {"id": 7}, "episodes": [{"id": 700}],
             "quality": {"q": 1}, "languages": [], "releaseGroup": "NORDiCGRP", "releaseType": "seasonPack"}]


@app.post("/{a}/api/v3/command")
async def command(a: str, request: Request):
    COMMANDS.append(await request.json())
    return {"id": 1}


@app.post("/radarr/api/v3/release")
@app.post("/sonarr/api/v3/release")
async def grab(request: Request):
    GRABBED.append(await request.json())
    QUEUE.append({"title": "Dune.Part.Two.2024.REJECTME.NORDiC.1080p-GRP2", "downloadId": "SAB_X", "status": "downloading",
                  "trackedDownloadState": "downloading", "size": 100, "sizeleft": 100})
    return {}


@app.get("/{a}/api/v3/queue")
def queue(a: str):
    return {"records": QUEUE}


@app.get("/radarr/api/v3/movie/{mid}")
def movie(mid: int):
    return next(m for m in MOVIES if m["id"] == mid)


@app.get("/radarr/api/v3/history/movie")
@app.get("/sonarr/api/v3/history/series")
def history():
    return HIST


@app.post("/_sim")
async def sim(request: Request):
    """Simulate what happens in Radarr/Sonarr: {"do": "import"|"fail"|"block", "title":..., ...}"""
    b = await request.json()
    QUEUE[:] = [q for q in QUEUE if q["title"] != b["title"]] if b["do"] in ("import", "fail") else QUEUE
    if b["do"] == "fail":
        HIST.append({"eventType": "downloadFailed", "sourceTitle": b["title"], "date": "2099-01-01T00:00:00Z",
                     "data": {"message": "Unpacking failed, archive missing"}})
    elif b["do"] == "block":
        for q in QUEUE:
            if q["title"] == b["title"]:
                q.update(trackedDownloadStatus="warning", trackedDownloadState="importBlocked",
                         statusMessages=[{"title": "x", "messages": [b.get("msg", "Not an upgrade for existing movie file")]}])
    elif b["do"] == "import" and "movie" in b:
        m = next(m for m in MOVIES if m["id"] == b["movie"])
        m["movieFile"] = {"id": 900 + len(HIST) * 10 + len(PUSHED) + len(GRABBED), "relativePath": b["title"] + ".mkv", "releaseGroup": b["title"].split("-")[-1],
                          "size": 1, "quality": {"quality": {"name": "Bluray-1080p"}},
                          "mediaInfo": {"subtitles": b["subs"]} if b.get("subs") is not None else None}
    elif b["do"] == "import" and "episodes" in b:
        for i, e in enumerate(EPISODES):
            if e["id"] in b["episodes"]:
                fid = 800 + i
                e["episodeFileId"] = fid
                EPFILES.append({"id": fid, "seasonNumber": 1, "relativePath": b["title"] + ".mkv", "releaseGroup": "NORDiCGRP",
                                "quality": {"quality": {"name": "Bluray-1080p"}}, "size": 1, "mediaInfo": {"subtitles": b["subs"]}})
    return {"ok": True}


@app.get("/{a}/api/v3/customformat")
def cf_list(a: str):
    return [c for c in CFS if c["app"] == a]


@app.post("/{a}/api/v3/customformat")
async def cf_add(a: str, request: Request):
    b = await request.json()
    b["id"] = len(CFS) + 1
    b["app"] = a
    CFS.append(b)
    return b


@app.put("/{a}/api/v3/customformat/{i}")
async def cf_put(a: str, i: int, request: Request):
    b = await request.json()
    b["app"] = a
    CFS[i - 1] = b
    return b


@app.get("/_state")
def state():
    return {"pushed": PUSHED, "grabbed": GRABBED, "cfs": CFS, "commands": COMMANDS, "searches": SEARCHES}


def item(title, guid, subs=None):
    a = f'<newznab:attr name="size" value="5000000000"/>'
    if subs is not None:
        a += f'<newznab:attr name="subs" value="{subs}"/>'
    return (f"<item><title>{title}</title><guid>{guid}</guid><link>https://api.nzbgeek.info/api?t=get&amp;id={guid}&amp;apikey=SECRET</link>"
            f'<pubDate>Sat, 01 Jun 2024 10:00:00 +0000</pubDate><enclosure url="https://api.nzbgeek.info/api?t=get&amp;id={guid}&amp;apikey=SECRET" length="5000000000" type="application/x-nzb"/>{a}</item>')


@app.get("/geek/api")
def geek(t: str, apikey: str = "", imdbid: str = "", tvdbid: str = "", season: str = "", ep: str = ""):
    if apikey != "gk":
        return Response('<?xml version="1.0"?><error code="100" description="Incorrect user credentials"/>', media_type="text/xml")
    if t == "caps":
        return Response("<caps/>", media_type="text/xml")
    if t == "movie" and imdbid == "15239678":
        items = (item("Dune.Part.Two.2024.1080p.BluRay.x264-NORDiCGRP", "g1", "English - Swedish - Norwegian - Danish")
                 + item("Dune.Part.Two.2024.REJECTME.NORDiC.1080p-GRP2", "g-x")
                 + item("Dune.Part.Two.2024.2160p-OTHER", "g3", "English"))
    elif t == "tvsearch":
        items = (item("Bron.S01E02.SWESUB.1080p-SCANDI", "t1")
                 + item("Bron.S01.1080p.BluRay-NORDiCGRP", "t2", "Swedish, Danish, English")
                 + item("Bron.S02E01.1080p-XYZ", "t3", "English"))
    else:
        items = ""
    return Response(f'<?xml version="1.0"?><rss xmlns:newznab="http://www.newznab.com/DTD/2010/feeds/attributes/"><channel>'
                    f'<newznab:apilimits apicurrent="3" apimax="5000"/>{items}</channel></rss>', media_type="text/xml")


@app.get("/redir/api/v3/system/status")
def redir():
    return Response(status_code=301, headers={"Location": "/sonarr/api/v3/system/status"})


@app.get("/html/api/v3/system/status")
def html():
    return Response("<html>login</html>", media_type="text/html")
