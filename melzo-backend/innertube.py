"""Fast YouTube resolver: one visitor_id call and one player call, no yt-dlp.

This is the same approach the Melzo Upgrade extension uses: the InnerTube player
endpoint hands back every format with a ready URL, in a fraction of the time yt-dlp
needs to fetch player configs, run the JS challenge and mint a PO token. yt-dlp stays
in main.py as the fallback for the videos this cannot see.
"""

import os
import random
import string
import time

import requests

API = "https://www.youtube.com/youtubei/v1/"
WEB_AGENT = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/605.1.15 "
    "(KHTML, like Gecko) Version/17.0 Safari/605.1.15"
)

# Order matters: the first client that answers OK is used. ANDROID_VR first because it is the
# one that still returns a progressive format (360p, video + audio, directly playable);
# VISIONOS answers with adaptive streams only.
CLIENTS = [
    {
        "clientName": "ANDROID_VR", "clientVersion": "1.60.19", "deviceMake": "Oculus",
        "deviceModel": "Quest 3", "androidSdkVersion": 32, "osName": "Android",
        "osVersion": "12L", "hl": "en", "gl": "US",
    },
    {
        "clientName": "VISIONOS", "clientVersion": "1.02", "deviceMake": "Apple",
        "deviceModel": "RealityDevice17,1", "osName": "visionOS", "osVersion": "26.5.23O471",
        "platform": "MOBILE", "hl": "en", "gl": "US", "utcOffsetMinutes": 330,
    },
]

_session = {"visitorData": None, "time": 0.0}

# why the last player call failed, for the log line in main.py
last_status = ""


def _nonce(length: int) -> str:
    alphabet = string.ascii_letters + string.digits + "_-"
    return "".join(random.choice(alphabet) for _ in range(length))


_cookies = {"value": None, "time": 0.0}


def cookie_header() -> str:
    """The cookies the app already loads, as a Cookie header.

    From a datacenter IP YouTube answers the player call with LOGIN_REQUIRED ("confirm you're
    not a bot"); the same cookies yt-dlp uses are what gets past it.
    """
    if _cookies["value"] is not None and time.time() - _cookies["time"] < 300:
        return _cookies["value"]
    path = os.getenv("YTDL_COOKIES_FILE", "/tmp/ytdl-cookies.txt")
    pairs = []
    try:
        with open(path, encoding="utf-8") as fh:
            for line in fh:
                if line.startswith("#") or not line.strip():
                    continue
                parts = line.rstrip("\n").split("\t")
                if len(parts) >= 7 and "youtube" in parts[0]:
                    pairs.append(parts[5] + "=" + parts[6])
    except Exception:
        pairs = []
    value = "; ".join(pairs)
    _cookies["value"] = value
    _cookies["time"] = time.time()
    return value


def _headers() -> dict:
    headers = {
        "User-Agent": WEB_AGENT,
        "Content-Type": "application/json",
        "X-Goog-Api-Format-Version": "2",
    }
    cookies = cookie_header()
    if cookies:
        headers["Cookie"] = cookies
    return headers


def visitor_data(timeout: float = 6) -> str:
    """Anonymous visitor id, reused for an hour: one extra round trip, once."""
    if _session["visitorData"] and time.time() - _session["time"] < 3600:
        return _session["visitorData"]
    body = {
        "context": {
            "client": {
                "clientName": "WEB_REMIX",
                "clientVersion": "1.20241125.01.00",
                "hl": "en",
                "gl": "US",
            }
        }
    }
    try:
        r = requests.post(API + "visitor_id?prettyPrint=false", json=body, headers=_headers(), timeout=timeout)
        r.raise_for_status()
        value = (r.json().get("responseContext") or {}).get("visitorData") or ""
    except Exception:
        return ""
    if value:
        _session["visitorData"] = value
        _session["time"] = time.time()
    return value


def player(video_id: str, timeout: float = 12) -> dict | None:
    """The player response, or None when every client refuses this video."""
    vd = visitor_data()
    for base in CLIENTS:
        client = dict(base)
        if vd:
            client["visitorData"] = vd
        body = {
            "context": {"client": client},
            "videoId": video_id,
            "cpn": _nonce(16),
            "contentCheckOk": True,
            "racyCheckOk": True,
        }
        url = API + "player?prettyPrint=false&id=" + video_id + "&t=" + _nonce(12)
        global last_status
        try:
            r = requests.post(url, json=body, headers=_headers(), timeout=timeout)
            data = r.json()
        except Exception as e:
            last_status = base["clientName"] + ": " + str(e)[:40]
            continue
        status = (data.get("playabilityStatus") or {}).get("status") or "?"
        if status == "OK":
            return data
        last_status = base["clientName"] + ": " + status
    return None


def _size(fmt: dict, duration: int) -> int:
    for key in ("contentLength", "filesize", "filesize_approx"):
        if fmt.get(key):
            try:
                return int(fmt[key])
            except Exception:
                pass
    rate = fmt.get("bitrate") or fmt.get("averageBitrate") or 0
    if rate and duration:
        return int(rate * 1000 / 8 * duration)
    return 0


def analyze(video_id: str, make_token, timeout: float = 12) -> dict | None:
    """The same shape /api/analyze returns for YouTube, or None to fall back to yt-dlp."""
    data = player(video_id, timeout)
    if not data:
        return None

    details = data.get("videoDetails") or {}
    streaming = data.get("streamingData") or {}
    formats = list(streaming.get("adaptiveFormats") or []) + list(streaming.get("formats") or [])
    if not formats:
        return None

    try:
        duration = int(details.get("lengthSeconds") or 0)
    except Exception:
        duration = 0

    video, audio = [], []
    seen_v, seen_a = set(), set()

    for f in formats:
        url = f.get("url") or ""
        if not url:            # signatureCipher only: needs the player JS, yt-dlp's job
            continue
        # InnerTube reports the codecs inside mimeType, not as yt-dlp's vcodec/acodec fields.
        mime = f.get("mimeType") or ""
        has_v = mime.startswith("video/")
        has_a = mime.startswith("audio/") or (has_v and ("mp4a" in mime or "opus" in mime))
        vcodec = (mime.split("codecs=")[-1].strip('"').split(",")[0] if has_v else "none")
        acodec = ("mp4a" if "mp4a" in mime else "opus" if "opus" in mime else "none")
        size = _size(f, duration)
        ext = f.get("ext") or ("webm" if "webm" in mime else "m4a" if mime.startswith("audio/mp4") else "mp4")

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
                "ext": ext,
                "size": size,
                "fps": f.get("fps"),
                "vcodec": vcodec,
                "acodec": acodec,
                "playable": mode == "progressive",
                "downloadable": True,
                "note": "video + audio" if mode == "progressive" else "video only · merged with audio on download",
            }
            if mode == "progressive":
                token = make_token(url, headers={"User-Agent": WEB_AGENT},
                                   filename=f"video-{height}p.{ext}")
                item["stream_url"] = f"/api/proxy?t={token}"
                item["download_url"] = f"/api/proxy?t={token}&dl=1"
            else:
                item["stream_url"] = None
                item["download_url"] = f"/api/merge?video_id={video_id}&format_id={f.get('itag')}"
            video.append(item)

        elif has_a:
            abr = int(round(f.get("abr") or (f.get("bitrate") or 0) / 1000))
            key = (ext, abr)
            if key in seen_a:
                continue
            seen_a.add(key)
            token = make_token(url, headers={"User-Agent": WEB_AGENT},
                               filename=f"audio-{abr}kbps.{ext}")
            audio.append({
                "label": f"{abr} kbps" if abr else "audio",
                "abr": abr,
                "ext": ext,
                "size": size,
                "acodec": acodec,
                "playable": True,
                "downloadable": True,
                "note": "audio only",
                "stream_url": f"/api/proxy?t={token}",
                "download_url": f"/api/proxy?t={token}&dl=1",
            })

    video.sort(key=lambda x: x["height"], reverse=True)
    audio.sort(key=lambda x: x["abr"], reverse=True)

    return {
        "source": "youtube",
        "id": video_id,
        "title": details.get("title"),
        "artist": details.get("author"),
        "duration": duration,
        "image": (details.get("thumbnail") or {}).get("thumbnails", [{}])[-1].get("url"),
        "webpage_url": f"https://www.youtube.com/watch?v={video_id}",
        "video": video,
        "audio": audio,
        "via": "innertube",
    }
