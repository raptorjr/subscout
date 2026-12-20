# SubScout

Finds movies and episodes in Radarr/Sonarr that lack embedded Swedish or Norwegian subtitles, searches NZBGeek
for releases that have them, and sends the one you pick back to Radarr/Sonarr.

- **Scan** reads subtitle tracks from Radarr/Sonarr's own media info (no file access needed).
- **Search** uses the NZBGeek API with `extended=1` and reads its `subs` attribute; falls back to release-name
  tags (NORDiC, SWESUB, NORSUB, MULTi.SUBS = guess). Several missing episodes of one season = one API call.
- **Grab** pushes the release to Radarr/Sonarr. If their rules reject it (usually "not an upgrade"), it is grabbed
  through their own interactive search instead, exactly like clicking it there yourself.
- **Groups** learns which release groups usually ship Nordic subs (from your library and NZBGeek's subtitle info),
  ranks results by it, and can push two custom formats to Radarr/Sonarr so they prefer those releases on their own.
- Optional nightly run (scan + search N files). A daily cap protects your NZBGeek API quota.

All settings, including API keys, are entered in the web UI and stored in `/config/subscout.db`.
API keys and NZB links are never sent to the browser.

## Run

```
docker run -d --name subscout -p 8790:8790 -v /mnt/user/appdata/subscout:/config ghcr.io/raptorjr/subscout:latest
```

An Unraid template is in `unraid/subscout.xml` (proxy-net, 172.21.0.11).

## Develop

```
pip install -r requirements.txt
uvicorn tests.mock_servers:app --port 9999      # fake Radarr/Sonarr/NZBGeek (keys: k / gk)
SUBSCOUT_DB=./dev.db uvicorn app.main:app --port 8790
```
