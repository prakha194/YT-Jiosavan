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

import innertube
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
# one client: each extra client means another config fetch, JS run and token
YT_CLIENTS = ["mweb"]

# bgutil builds the PO token yt-dlp needs; the image compiles it to this path.
BGUTIL_HOME = "/root/bgutil/server"
BGUTIL_SCRIPT = BGUTIL_HOME + "/build/generate_once.js"

YDL_BASE = {
    "quiet": True,
    "no_warnings": True,
    "noplaylist": True,
    "extractor_args": {
        "youtube": {
            "player_client": YT_CLIENTS,
            # ask for a PO token every time: without one YouTube hands over formats
            # with no usable address, which reads as "Requested format is not available"
            "fetch_pot": ["always"],
        },
        # The plugin reads its own arguments, not a youtube one, and every value has to be a
        # list: a plain string is split into single characters and the plugin cannot use it.
        # The image runs the HTTP provider on 127.0.0.1:4416; it is preferred over the script,
        # which stays configured as the fallback.
        "youtubepot-bgutilhttp": {
            "base_url": ["http://127.0.0.1:4416"],
        },

    },

}

if not os.path.exists(BGUTIL_SCRIPT):
    print("WARNING: bgutil script not found at " + BGUTIL_SCRIPT)

# YTDL_DEBUG=1 turns on yt-dlp's verbose output and its PO-token trace, which is what
# says whether bgutil produced a token or not. Leave it unset in normal use.
if os.getenv("YTDL_DEBUG"):
    YDL_BASE["verbose"] = True
    YDL_BASE["quiet"] = False
    YDL_BASE["no_warnings"] = False
    YDL_BASE["extractor_args"]["youtube"]["pot_trace"] = ["true"]
    print("yt-dlp debug: verbose output and PO token trace are on")
def _netscape_from_json(text: str) -> str:
    """Some exporters give a JSON array of cookies; yt-dlp wants the Netscape lines."""
    try:
        items = json.loads(text)
    except Exception:
        return ""
    if not isinstance(items, list):
        return ""
    lines = ["# Netscape HTTP Cookie File", ""]
    for c in items:
        if not isinstance(c, dict):
            continue
        name = str(c.get("name") or "")
        domain = str(c.get("domain") or "")
        if not name or not domain:
            continue
        value = str(c.get("value") or "")
        include = "TRUE" if domain.startswith(".") else "FALSE"
        secure = "TRUE" if c.get("secure") else "FALSE"
        try:
            expiry = int(float(c.get("expirationDate") or 0))
        except Exception:
            expiry = 0
        path = str(c.get("path") or "/")
        lines.append("\t".join([domain, include, path, secure, str(expiry), name, value]))
    return "\n".join(lines) + "\n" if len(lines) > 2 else ""


def _cookie_file() -> str:
    """A cookies file on disk, or cookie text handed over in an environment variable."""
    path = os.getenv("YTDL_COOKIES", "cookies.txt")
    text = os.getenv("YTDL_COOKIES_TEXT") or ""
    b64 = os.getenv("YTDL_COOKIES_B64") or ""
    if not text.strip() and b64.strip():
        try:
            text = base64.b64decode(b64).decode("utf-8", "ignore")
        except Exception:
            text = ""
    if text.strip().startswith("["):
        converted = _netscape_from_json(text)
        if converted:
            print("cookies: converted a JSON cookie export to Netscape format")
            text = converted
    if text.strip():
        target = "/tmp/ytdl-cookies.txt"
        try:
            with open(target, "w", encoding="utf-8") as fh:
                fh.write(text if text.endswith("\n") else text + "\n")
            print("cookies: wrote %d bytes from the environment to %s" % (len(text), target))
            return target
        except Exception as e:
            print("cookies: could not write the environment cookies: %s" % e)
    if os.path.exists(path):
        return path
    if "# HTTP Cookie File" in path or "Netscape" in path:
        print("cookies: YTDL_COOKIES holds the cookie text, not a path. "
              "Put the text in YTDL_COOKIES_TEXT (or base64 in YTDL_COOKIES_B64) instead.")
    return ""


_COOKIES = _cookie_file()
if _COOKIES:
    YDL_BASE["cookiefile"] = _COOKIES

# yt-dlp's own JS (the EJS challenge solver behind remote_components) only defaults to deno,
# which the image does not have. Point it at node, which does.
_NODE = shutil.which("node")
if _NODE:
    YDL_BASE["js_runtimes"] = {"node": {"path": _NODE}}

# The plugin gives bgutil 20 s to produce a token. Running BotGuard in node on a small
# instance takes longer than that, and the first request pays for it; the plugin then keeps
# the token in its on-disk cache for TOKEN_TTL hours, so only the first song is slow.
try:
    from yt_dlp_plugins.extractor.getpot_bgutil import BgUtilPTPBase

    BgUtilPTPBase._GETPOT_TIMEOUT = float(os.getenv("BGUTIL_TIMEOUT", "90"))
    print("bgutil: PO token timeout raised to %.0f s" % BgUtilPTPBase._GETPOT_TIMEOUT)
except Exception as e:
    print("bgutil: could not raise the PO token timeout (%s)" % e)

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
def jio_extract_parts(url: str):
    m = re.search(r"/song/([^/]+)/([A-Za-z0-9_-]{4,})", url)
    if m:
        return "song", m.group(2), m.group(1).replace("-", " ")

    m = re.search(r"/album/([^/]+)/([A-Za-z0-9_-]{4,})", url)
    if m:
        return "album", m.group(2), m.group(1).replace("-", " ")

    m = re.search(r"/playlist/([^/]+)/([A-Za-z0-9_-]{4,})", url)
    if m:
        return "playlist", m.group(2), m.group(1).replace("-", " ")

    m = re.search(r"/artist/([^/]+)/([A-Za-z0-9_-]{4,})", url)
    if m:
        return "artist", m.group(2), m.group(1).replace("-", " ")

    m = re.search(r"/s/([A-Za-z0-9_-]{4,})", url)
    if m:
        return "song", m.group(1), None

    qs = parse_qs(urlparse(url).query)
    if "song" in qs:
        return "song", qs["song"][0], None

    return None, None, None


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


def jio_api_call(params: dict, timeout: int = 10) -> dict:
    r = requests.get(JIO_API, params=params, headers=JIO_HEADERS, timeout=timeout)
    r.raise_for_status()
    return r.json()


def jio_details(song_id: str) -> dict | None:
    if not song_id:
        return None

    # 1. song.getDetails with cc=in
    try:
        body = jio_api_call({
            "__call": "song.getDetails",
            "pids": song_id,
            "_format": "json",
            "_marker": 0,
            "api_version": 4,
            "ctx": "web6dot0",
            "cc": "in",
        })
        songs = body.get("songs") or {}
        if isinstance(songs, dict):
            song = songs.get(song_id) or (list(songs.values())[0] if songs else None)
            if song:
                return song
        elif isinstance(songs, list) and songs:
            return songs[0]
    except Exception:
        pass

    # 2. webapi.get by token
    try:
        body = jio_api_call({
            "__call": "webapi.get",
            "token": song_id,
            "type": "song",
            "_format": "json",
            "_marker": 0,
            "api_version": 4,
            "ctx": "web6dot0",
            "cc": "in",
        })
        songs = body.get("songs")
        if isinstance(songs, list) and songs:
            return songs[0]
    except Exception:
        pass

    return None


def jio_search_results(query: str, limit: int = 5) -> list:
    if not query:
        return []
    try:
        body = jio_api_call({
            "__call": "search.getResults",
            "q": query,
            "_format": "json",
            "_marker": 0,
            "api_version": 4,
            "ctx": "web6dot0",
            "cc": "in",
            "n": limit,
            "p": 1,
        })
    except Exception:
        return []
    results = body.get("results") or []
    return results if isinstance(results, list) else []


def jio_search_fallback(slug: str) -> dict | None:
    if not slug:
        return None
    results = jio_search_results(slug, 5)
    for r in results:
        sid = r.get("id")
        if not sid:
            continue
        detail = jio_details(sid)
        if detail:
            return detail
    return None


def jio_auth_url(encrypted_url: str, kbps: int = 320) -> str | None:
    try:
        body = jio_api_call({
            "__call": "song.generateAuthToken",
            "url": encrypted_url,
            "bitrate": str(kbps),
            "api_version": "4",
        })
        return body.get("auth_url")
    except Exception:
        return None


def jio_build_url(base_url: str, kbps: int) -> str:
    """Replace quality segment in a JioSaavn CDN URL."""
    m = re.search(r"_(12|48|96|160|320)\.(mp4|aac|mp3)(?=[?#]|$)", base_url, re.I)
    if not m:
        return base_url
    return base_url[: m.start()] + f"_{kbps}.{m.group(2)}" + base_url[m.end() :]


def analyze_jiosaavn(url: str) -> dict:
    kind, token, slug = jio_extract_parts(url)
    if not token:
        raise HTTPException(400, "Could not extract a JioSaavn id from URL")
    if kind != "song":
        raise HTTPException(400, f"{kind} links are not supported yet: give a song link")

    song = jio_details(token)
    if not song and slug:
        song = jio_search_fallback(slug)
    if not song:
        raise HTTPException(404, "Song not found on JioSaavn")

    song_id = song.get("id") or token

    info = song.get("more_info") or {}
    enc = info.get("encrypted_media_url") or song.get("encrypted_media_url")
    if not enc:
        raise HTTPException(404, "No encrypted media URL")

    # DES-decrypt + bitrate replace is the primary route; generateAuthToken is the fallback
    # for the songs where the decrypted address is not enough.
    try:
        base_url = jio_des_decrypt(enc)
    except Exception:
        base_url = ""
    if not base_url:
        base_url = jio_auth_url(enc, 320) or ""
    if not base_url:
        raise HTTPException(500, "Could not resolve the media URL")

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


# If the configured clients answer without usable formats (no PO token, or a video only
# some clients can see), the same video is asked again with other client sets before failing.
YT_FALLBACKS = [
    None,                       # mweb, tv, web_safari (YDL_BASE)
    ["default", "web_safari"],
]


def yt_extract(url: str) -> dict:
    first_error = None
    no_formats = None
    for clients in YT_FALLBACKS:
        opts = dict(YDL_INFO)
        if clients:
            args = dict(opts.get("extractor_args") or {})
            youtube = dict(args.get("youtube") or {})
            youtube["player_client"] = clients
            args["youtube"] = youtube
            opts["extractor_args"] = args
        started = time.time()
        try:
            with yt_dlp.YoutubeDL(opts) as ydl:
                info = ydl.extract_info(url, download=False)
        except Exception as e:
            print("yt-dlp: %s failed in %d ms: %s" % (
                ",".join(clients or YT_CLIENTS), (time.time() - started) * 1000, str(e)[:120]))
            # "Requested format is not available" means the clients answered but handed over
            # nothing usable: another client set may still work, so it is not the final error.
            if "Requested format is not available" in str(e):
                no_formats = RuntimeError(
                    "YouTube returned no usable formats for this video "
                    "(a PO token or cookies are missing)"
                )
            elif first_error is None:
                first_error = e
            continue
        if info and (info.get("formats") or []):
            return info
        formats = (info or {}).get("formats") or []
        no_formats = RuntimeError(
            "YouTube returned no usable formats for this video "
            "(a PO token or cookies are missing)"
            if not formats else
            "YouTube returned %d formats but none usable: %s" % (
                len(formats),
                ", ".join("%s/%s%s" % (f.get("format_id"), f.get("ext"),
                                       "" if f.get("url") else "(no url)")
                          for f in formats[:4]))
        )
    # The first client's error is usually the real reason (bot check, age gate);
    # the generic one only stands when every client answered without formats.
    raise first_error or no_formats or RuntimeError("YouTube extraction failed")


# yt-dlp takes seconds; the same link asked twice should not pay twice.
_YT_CACHE = {}
YT_CACHE_TTL = 600


def _yt_cache_key(url: str) -> str:
    m = re.search(r"(?:v=|youtu\.be/|/shorts/|/embed/)([A-Za-z0-9_-]{11})", url)
    return m.group(1) if m else url


def _remember(key: str, payload: dict) -> dict:
    if len(_YT_CACHE) > 50:
        _YT_CACHE.clear()
    _YT_CACHE[key] = (time.time() + YT_CACHE_TTL, payload)
    return payload


def analyze_youtube(url: str) -> dict:
    key = _yt_cache_key(url)
    hit = _YT_CACHE.get(key)
    if hit and hit[0] > time.time():
        return hit[1]

    # Fast path: InnerTube (the Melzo Upgrade extension's approach) answers in well under a
    # second, with every format already carrying a URL. yt-dlp is kept for what it cannot see.
    if re.match(r"^[A-Za-z0-9_-]{11}$", key):
        started = time.time()
        try:
            fast = innertube.analyze(key, make_token)
        except Exception as e:
            fast = None
            print("innertube: %s" % str(e)[:120])
        if fast and (fast.get("video") or fast.get("audio")):
            print("innertube: %s in %d ms" % (key, (time.time() - started) * 1000))
            return _remember(key, fast)
        print("innertube: nothing for %s in %d ms, falling back to yt-dlp" % (
            key, (time.time() - started) * 1000))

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

    payload = {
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
    if len(_YT_CACHE) > 50:
        _YT_CACHE.clear()
    _YT_CACHE[key] = (time.time() + YT_CACHE_TTL, payload)
    return payload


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
