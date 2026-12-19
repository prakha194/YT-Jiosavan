# Melzo Backend

Auto-detects YouTube, YouTube Music and JioSaavn URLs. Returns qualities up to 4K and audio-only,
and streams or downloads through an HMAC-signed proxy.

## Endpoints

| Route | Returns |
|---|---|
| `GET /health` | `{ "ok": true, "version": "1.0.0" }` |
| `GET /api/analyze?url=...` | full info plus qualities, each with `stream_url` and `download_url` |
| | YouTube goes through InnerTube first (~0.4 s, every format with a URL), yt-dlp only when that sees nothing; a resolved link is cached 10 minutes |
| `GET /api/proxy?t=<token>` | streams the signed address, Range passed through (seeking works) |
| `GET /api/proxy?t=<token>&dl=1` | the same, sent as an attachment |
| `GET /api/merge?video_id=...&format_id=...` | video-only format + audio, merged to MP4 with ffmpeg |

JioSaavn: only **song** links are resolved (`/song/<slug>/<id>`, `/s/<id>`, `?song=<id>`). Album,
playlist and artist links are recognised but answer `400` until those are implemented.

## Response shape

The frontend consumes this. YouTube:

```json
{
  "source": "youtube",
  "title": "...",
  "artist": "...",
  "image": "https://...",
  "duration": 213,
  "video": [
    {
      "label": "2160p",
      "height": 2160,
      "mode": "video-only",
      "ext": "mp4",
      "size": 480000000,
      "playable": false,
      "downloadable": true,
      "stream_url": null,
      "download_url": "/api/merge?video_id=...&format_id=313",
      "note": "video only · merged with audio on download"
    },
    {
      "label": "360p",
      "height": 360,
      "mode": "progressive",
      "ext": "mp4",
      "size": 12000000,
      "playable": true,
      "downloadable": true,
      "stream_url": "/api/proxy?t=...",
      "download_url": "/api/proxy?t=...&dl=1",
      "note": "video + audio"
    }
  ],
  "audio": [
    {
      "label": "160 kbps",
      "abr": 160,
      "ext": "webm",
      "size": 4200000,
      "playable": true,
      "downloadable": true,
      "stream_url": "/api/proxy?t=...",
      "download_url": "/api/proxy?t=...&dl=1"
    }
  ]
}
```

JioSaavn:

```json
{
  "source": "jiosaavn",
  "title": "Song Name",
  "artist": "Artist",
  "album": "Album",
  "image": "https://...",
  "duration": 236,
  "qualities": [
    {
      "label": "320 kbps",
      "kbps": 320,
      "format": "m4a",
      "size": 9440000,
      "playable": true,
      "downloadable": true,
      "stream_url": "/api/proxy?t=...",
      "download_url": "/api/proxy?t=...&dl=1"
    }
  ]
}
```

`size` is bytes: 9,440,000 is about 9 MB. Video-only qualities carry no `stream_url`, because the
player cannot play them until the merge produces a file.

## Deploy to Render

1. The code is in this repository, in `melzo-backend/`.
2. Render → **New +** → **Web Service** → connect the repository.
3. Render reads `render.yaml` and builds `melzo-backend/Dockerfile` with `melzo-backend` as the
   context. Doing it by hand instead: Runtime **Docker**, Dockerfile path
   `melzo-backend/Dockerfile`, health check path `/health`.
4. **Deploy** and note the URL. The first build takes 3–5 minutes (ffmpeg + yt-dlp).

Free tier sleeps after inactivity: the first request afterwards takes 15–50 s to wake.

## Verify after deploy

Replace `YOUR-URL` with your Render service URL.

```bash
# 1. Health
curl "https://YOUR-URL.onrender.com/health"
# → {"ok":true,"version":"1.0.0"}

# 2. YouTube
curl "https://YOUR-URL.onrender.com/api/analyze?url=https://www.youtube.com/watch?v=dQw4w9WgXcQ"
# → {"source":"youtube","title":...,"video":[...],"audio":[...]}

# 3. JioSaavn
curl "https://YOUR-URL.onrender.com/api/analyze?url=https://www.jiosaavn.com/song/..."
# → {"source":"jiosaavn","qualities":[...]}
```

## Environment variables

| Key | |
|---|---|
| `TOKEN_SECRET` | HMAC secret for the proxy tokens; `render.yaml` generates it. Without it the code falls back to a development string, so set it in production |
| `PORT` | the port uvicorn binds; Render sets it, default 8000 |
| `YTDL_COOKIES` | **path** to a cookies file (default `cookies.txt`, used only if it exists) |
| `YTDL_COOKIES_TEXT` | the cookies **file's contents** pasted into the variable; written to `/tmp/ytdl-cookies.txt` at startup |
| `YTDL_COOKIES_B64` | the same, base64-encoded, if the newlines get mangled |

Cookies are either the `Netscape HTTP Cookie File` text exported from a browser, or a JSON cookie
export (a `[ { "name": ..., "value": ... } ]` array) — the latter is converted to Netscape lines at
startup. Put the text in
`YTDL_COOKIES_TEXT`, not in `YTDL_COOKIES` — that one is a path, and the app says so in the log if
it finds cookie text there.

The image also builds the **bgutil PO-token provider** (Node 22 + `npm ci` + `tsc` in
`/root/bgutil`) and installs `bgutil-ytdlp-pot-provider`. At start it runs the provider's HTTP
server on `127.0.0.1:4416` next to uvicorn, and `YDL_BASE` points yt-dlp at it
(`youtubepot-bgutilhttp:base_url`) and sets `remote_components: ["ejs:github"]`. The token is
cached in memory afterwards, so only the first request of a song pays for it.

Never commit `cookies.txt` or a `.env`: they are git-ignored here, and they are logins, not source.

## Run locally

```bash
cd melzo-backend
python -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
uvicorn main:app --host 0.0.0.0 --port 8000
```

ffmpeg must be on PATH for `/api/merge`; the Docker image installs it.
