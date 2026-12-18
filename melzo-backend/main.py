import base64
import hashlib
import hmac
import html
import json
import os
import re
import shutil
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor
from urllib.parse import parse_qs, urlparse

import requests
import yt_dlp
from Crypto.Cipher import DES
from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, StreamingResponse
from starlette.background import BackgroundTask

# ------------------------------------------------------------------
# Config
# ------------------------------------------------------------------
VERSION = "1.0.0"
SECRET = os.getenv("TOKEN_SECRET", "melzo-dev-secret-change-me").encode()
TOKEN_TTL = 6 * 3600          # 6 hours
JIO_DES_KEY = b"38346591"
JIO_API = "https://www.jiosaavn.com/api.php"
JIO_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/134.0.0.0 Safari/537.36"
)
JIO_HEADERS = {
    "User-Agent": JIO_UA,
    "Accept": "application/json",
    "Accept-Language": "en-IN,en;q=0.9",
    "X-Requested-With": "XMLHttpRequest",
    "Referer": "https://www.jiosaavn.com/",
    "Origin": "https://www.jiosaavn.com",
}

# YouTube client fallback order — matches LastWave/Meld strategy
YT_CLIENTS = ["android_vr", "ios", "web_safari"]

YDL_BASE = {
    "quiet": True,
    "no_warnings": True,
    "noplaylist": True,
    "extractor_args": {"youtube": {"player_client": YT_CLIENTS}},
}
_COOKIES = os.getenv("YTDL_COOKIES", "cookies.txt")
if _COOKIES and os.path.exists(_COOKIES):
    YDL_BASE["cookiefile"] = _COOKIES

YDL_INFO = {**YDL_BASE, "skip_download": True}

# ------------------------------------------------------------------
# App
# ------------------------------------------------------------------
app = FastAPI(title="Melzo Backend", version=VERSION)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=False,
    allow_methods=["GET", "POST", "OPTIONS"],
    allow_headers=["*"],
)


# ------------------------------------------------------------------
# Token signing
# ------------------------------------------------------------------
def make_token(url: str, headers: dict | None = None, filename: str = "", ttl: int = TOKEN_TTL) -> str:
    payload = {
        "u": url,
        "h": headers or {},
        "f": filename or "",
        "e": int(time.time()) + ttl,
    }
    raw = json.dumps(payload, separators=(",", ":")).encode()
    b64 = base64.urlsafe_b64encode(raw).decode().rstrip("=")
    sig = hmac.new(SECRET, b64.encode(), hashlib.sha256).hexdigest()[:32]
    return f"{b64}.{sig}"


def verify_token(token: str) -> dict | None:
    try:
        b64, sig = token.rsplit(".", 1)
        expected = hmac.new(SECRET, b64.encode(), hashlib.sha256).hexdigest()[:32]
        if not hmac.compare_digest(sig, expected):
            return None
        padded = b64 + "=" * (-len(b64) % 4)
        data = json.loads(base64.urlsafe_b64decode(padded))
        if data.get("e", 0) < time.time():
            return None
        return data
    except Exception:
        return None


# ------------------------------------------------------------------
# URL detection
# ------------------------------------------------------------------
def detect_source(url: str) -> str | None:
    host = urlparse(url).netloc.lower()
    if host.endswith("youtube.com") or host.endswith("youtu.be"):
        return "youtube"
    if host.endswith("jiosaavn.com"):
        return "jiosaavn"
    return None


# ==================================================================
# JioSaavn
# ==================================================================
def jio_extract_id(url: str) -> str | None:
    m = re.search(r"/s/([A-Za-z0-9_-]{4,})", url)
    if m:
        return m.group(1)
    m = re.search(r"/song/[^/]+/([A-Za-z0-9_-]{4,})", url)
    if m:
        return m.group(1)
    qs = parse_qs(urlparse(url).query)
    if "song" in qs:
        return qs["song"][0]
    return None


def jio_des_decrypt(text: str) -> str:
    if not text:
        return ""
    raw = base64.b64decode(text + "=" * (-len(text) % 4))
    dec = DES.new(JIO_DES_KEY, DES.MODE_ECB).decrypt(raw)
    pad = dec[-1]
    if 1 <= pad <= 8:
        dec = dec[:-pad]
    url = dec.decode("utf-8", "ignore").strip()
    if url.startswith("http://"):
        url = "https://" + url[7:]
    return url


def jio_details(song_id: str) -> dict | None:
    r = requests.get(
        JIO_API,
        params={
            "__call": "song.getDetails",
            "pids": song_id,
            "_format": "json",
            "_marker": 0,
            "api_version": 4,
            "ctx": "web6dot0",
        },
        headers=JIO_HEADERS,
        timeout=10,
    )
    r.raise_for_status()
    body = r.json()
    songs = body.get("songs") or {}
    if isinstance(songs, dict):
        return songs.get(song_id) or (list(songs.values())[0] if songs else None)
    if isinstance(songs, list) and songs:
        return songs[0]
    return None


def jio_build_url(base_url: str, kbps: int) -> str:
    """Replace quality segment in a JioSaavn CDN URL."""
    m = re.search(r"_(12|48|96|160|320)\.(mp4|aac|mp3)(?=[?#]|$)", base_url, re.I)
    if not m:
        return base_url
    return base_url[: m.start()] + f"_{kbps}.{m.group(2)}" + base_url[m.end() :]


def analyze_jiosaavn(url: str) -> dict:
    song_id = jio_extract_id(url)
    if not song_id:
        raise HTTPException(400, "Could not extract JioSaavn song id from URL")

    song = jio_details(song_id)
    if not song:
        raise HTTPException(404, "Song not found on JioSaavn")

    info = song.get("more_info") or {}
    enc = info.get("encrypted_media_url") or song.get("encrypted_media_url")
    if not enc:
        raise HTTPException(404, "No encrypted media URL")

    try:
        base_url = jio_des_decrypt(enc)
    except Exception as e:
        raise HTTPException(500, f"Decrypt failed: {e}")

    base_url = base_url.split("?")[0]
    base_url = base_url.replace("preview.saavncdn.com", "aac.saavncdn.com")

    try:
        duration = int(float(info.get("duration") or song.get("duration") or 0))
    except Exception:
        duration = 0

    supports_320 = str(info.get("320kbps") or song.get("320kbps") or "").lower() == "true"
    max_kbps = 320 if supports_320 else 160

    qualities = []
    for kbps in (320, 160, 96):
        if kbps > max_kbps:
            continue
        stream_url = jio_build_url(base_url, kbps)
        size = int(kbps * 1000 / 8 * duration) if duration else 0

        token = make_token(
            stream_url,
            headers={"User-Agent": JIO_UA, "Referer": "https://www.jiosaavn.com/"},
            filename=f"{html.unescape(song.get('title') or 'audio')}.m4a",
        )

        qualities.append(
            {
                "label": f"{kbps} kbps",
                "kbps": kbps,
                "format": "m4a",
                "size": size,
                "playable": True,
                "downloadable": True,
                "stream_url": f"/api/proxy?t={token}",
                "download_url": f"/api/proxy?t={token}&dl=1",
            }
        )

    image = (info.get("image") or song.get("image") or "").replace("150x150", "500x500").replace("50x50", "500x500")

    return {
        "source": "jiosaavn",
        "id": song_id,
        "title": html.unescape(song.get("title") or song.get("song") or ""),
        "artist": html.unescape(
            info.get("primary_artists")
            or song.get("subtitle")
            or info.get("singers")
            or ""
        ),
        "album": html.unescape(info.get("album") or song.get("album") or ""),
        "duration": duration,
        "image": image,
        "qualities": qualities,
    }


# ==================================================================
# YouTube / YouTube Music
# ==================================================================
def yt_size(f: dict, duration: int) -> int:
    if f.get("filesize"):
        return int(f["filesize"])
    if f.get("filesize_approx"):
        return int(f["filesize_approx"])
    tbr = f.get("tbr") or f.get("abr") or 0
    if tbr and duration:
        return int(tbr * 1000 / 8 * duration)
    return 0


def yt_extract(url: str) -> dict:
    with yt_dlp.YoutubeDL(YDL_INFO) as ydl:
        return ydl.extract_info(url, download=False)


def analyze_youtube(url: str) -> dict:
    try:
        info = yt_extract(url)
    except Exception as e:
        raise HTTPException(502, f"YouTube extraction failed: {e}")

    duration = int(info.get("duration") or 0)
    formats = info.get("formats") or []

    video = []
    audio = []
    seen_v = set()
    seen_a = set()

    for f in formats:
        vcodec = f.get("vcodec") or "none"
        acodec = f.get("acodec") or "none"
        has_v = vcodec != "none"
        has_a = acodec != "none"
        size = yt_size(f, duration)
        headers = f.get("http_headers") or {}

        if has_v:
            height = int(f.get("height") or 0)
            mode = "progressive" if has_a else "video-only"
            key = (height, mode)
            if key in seen_v:
                continue
            seen_v.add(key)

            item = {
                "label": f"{height}p" if height else "video",
                "height": height,
                "mode": mode,
                "ext": f.get("ext") or "mp4",
                "size": size,
                "fps": f.get("fps"),
                "vcodec": vcodec,
                "acodec": acodec,
                "playable": mode == "progressive",
                "downloadable": True,
                "note": (
                    "video + audio"
                    if mode == "progressive"
                    else "video only · merged with audio on download"
                ),
            }

            if mode == "progressive" and f.get("url"):
                token = make_token(f["url"], headers=headers, filename=f"video-{height}p.{f.get('ext', 'mp4')}")
                item["stream_url"] = f"/api/proxy?t={token}"
                item["download_url"] = f"/api/proxy?t={token}&dl=1"
            else:
                item["stream_url"] = None
                item["download_url"] = (
                    f"/api/merge?video_id={info['id']}&format_id={f['format_id']}"
                )

            video.append(item)

        elif has_a:
            abr = int(round(f.get("abr") or 0))
            ext = f.get("ext") or "m4a"
            key = (ext, abr)
            if key in seen_a:
                continue
            seen_a.add(key)

            item = {
                "label": f"{abr} kbps" if abr else "audio",
                "abr": abr,
                "ext": ext,
                "size": size,
                "acodec": acodec,
                "playable": True,
                "downloadable": True,
                "note": "audio only",
            }

            if f.get("url"):
                token = make_token(
                    f["url"],
                    headers=headers,
                    filename=f"audio-{abr}kbps.{ext}",
                )
                item["stream_url"] = f"/api/proxy?t={token}"
                item["download_url"] = f"/api/proxy?t={token}&dl=1"

            audio.append(item)

    video.sort(key=lambda x: x["height"], reverse=True)
    audio.sort(key=lambda x: x["abr"], reverse=True)

    return {
        "source": "youtube",
        "id": info.get("id"),
        "title": info.get("title"),
        "artist": info.get("uploader"),
        "duration": duration,
        "image": info.get("thumbnail"),
        "webpage_url": info.get("webpage_url"),
        "video": video,
        "audio": audio,
    }


def yt_merge_download(video_id: str, format_id: str):
    tmp = tempfile.mkdtemp(prefix="ytmerge_")
    try:
        opts = dict(YDL_BASE)
        opts.update(
            {
                "format": f"{format_id}+bestaudio[ext=m4a]/{format_id}+bestaudio/{format_id}",
                "merge_output_format": "mp4",
                "outtmpl": os.path.join(tmp, "merged.%(ext)s"),
            }
        )
        with yt_dlp.YoutubeDL(opts) as ydl:
            ydl.download([f"https://www.youtube.com/watch?v={video_id}"])

        files = [os.path.join(tmp, f) for f in os.listdir(tmp) if f.startswith("merged.")]
        if not files:
            raise HTTPException(500, "Merge failed")
        path = files[0]
    except HTTPException:
        shutil.rmtree(tmp, ignore_errors=True)
        raise
    except Exception as e:
        shutil.rmtree(tmp, ignore_errors=True)
        raise HTTPException(500, f"Merge failed: {e}")

    return FileResponse(
        path,
        media_type="video/mp4",
        filename="video.mp4",
        background=BackgroundTask(shutil.rmtree, tmp, True),
    )


# ==================================================================
# Routes
# ==================================================================
@app.get("/health")
def health():
    return {"ok": True, "version": VERSION}


@app.get("/")
def root():
    return {
        "name": "Melzo Backend",
        "version": VERSION,
        "endpoints": {
            "analyze": "/api/analyze?url=<url>",
            "proxy": "/api/proxy?t=<token>",
            "merge": "/api/merge?video_id=<id>&format_id=<id>",
            "health": "/health",
        },
    }


@app.get("/api/analyze")
def analyze(url: str = Query(..., min_length=4)):
    url = url.strip()
    source = detect_source(url)
    if source == "youtube":
        return analyze_youtube(url)
    if source == "jiosaavn":
        return analyze_jiosaavn(url)
    raise HTTPException(400, "Unsupported URL. Provide a YouTube or JioSaavn link.")


@app.get("/api/proxy")
def proxy(t: str, request: Request, dl: int = 0):
    data = verify_token(t)
    if not data:
        raise HTTPException(403, "Invalid or expired token")

    upstream_headers = dict(data.get("h") or {})
    range_header = request.headers.get("range")
    if range_header:
        upstream_headers["Range"] = range_header

    try:
        upstream = requests.get(
            data["u"], headers=upstream_headers, stream=True, timeout=45
        )
    except Exception as e:
        raise HTTPException(502, f"Upstream error: {e}")

    if upstream.status_code >= 400:
        upstream.close()
        raise HTTPException(502, f"Upstream returned {upstream.status_code}")

    out_headers = {}
    for h in ("content-type", "content-length", "content-range", "accept-ranges", "etag"):
        if upstream.headers.get(h):
            out_headers[h] = upstream.headers[h]

    if dl:
        filename = data.get("f") or "download"
        out_headers["Content-Disposition"] = f'attachment; filename="{filename}"'

    def gen():
        try:
            for chunk in upstream.iter_content(chunk_size=65536):
                if chunk:
                    yield chunk
        finally:
            upstream.close()

    return StreamingResponse(
        gen(),
        status_code=upstream.status_code,
        headers=out_headers,
        media_type=upstream.headers.get("content-type", "application/octet-stream"),
    )


@app.get("/api/merge")
def merge(video_id: str, format_id: str):
    return yt_merge_download(video_id, format_id)
