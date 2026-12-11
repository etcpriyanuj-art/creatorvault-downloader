import os
import sys
import re
import glob
import time
import uuid
import base64
import shutil
import socket
import logging
import tempfile
import ipaddress
import threading
import urllib.parse
from collections import defaultdict, deque
from functools import wraps
from flask import Flask, Response, request, jsonify, send_file, send_from_directory, make_response
from flask_cors import CORS
from werkzeug.middleware.proxy_fix import ProxyFix
import yt_dlp

# Guard None streams when launched via pythonw.exe on Windows
if sys.stdout is None:
    sys.stdout = open(os.devnull, "w", encoding="utf-8", errors="replace")
if sys.stderr is None:
    sys.stderr = open(os.devnull, "w", encoding="utf-8", errors="replace")

if sys.platform.startswith("win"):
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
        sys.stderr.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

# ---------------------------------------------------------------------------
# Logging Configuration
# ---------------------------------------------------------------------------
LOG_LEVEL = os.environ.get("LOG_LEVEL", "INFO").upper()
logging.basicConfig(
    level=getattr(logging, LOG_LEVEL, logging.INFO),
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
logger = logging.getLogger("creatorvault")

# ---------------------------------------------------------------------------
# Environment & Production Configuration
# ---------------------------------------------------------------------------
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
IS_PRODUCTION = bool(
    os.environ.get("RENDER")
    or os.environ.get("PRODUCTION", "").lower() == "true"
)

DEFAULT_DOWNLOAD_DIR = (
    os.path.join(tempfile.gettempdir(), "creatorvault_downloads")
    if IS_PRODUCTION
    else os.path.join(BASE_DIR, "CreatorVault_Downloads")
)
DOWNLOAD_DIR = os.environ.get("DOWNLOAD_DIR", DEFAULT_DOWNLOAD_DIR)
os.makedirs(DOWNLOAD_DIR, exist_ok=True)

HOST = os.environ.get("HOST", "0.0.0.0")
PORT = int(os.environ.get("PORT", "5000"))

AUTO_CLEANUP = os.environ.get(
    "AUTO_CLEANUP", "true" if IS_PRODUCTION else "false"
).lower() == "true"
FILE_TTL_SECONDS = int(os.environ.get("FILE_TTL_SECONDS", "900"))
JOB_TTL_SECONDS = int(os.environ.get("JOB_TTL_SECONDS", "1800"))

MAX_DURATION_SECONDS = int(os.environ.get("MAX_DURATION_SECONDS", "3600"))
MAX_FILESIZE_MB = int(os.environ.get("MAX_FILESIZE_MB", "500"))
MAX_PLAYLIST_ITEMS = int(os.environ.get("MAX_PLAYLIST_ITEMS", "30"))
MAX_CONCURRENT_JOBS = int(os.environ.get("MAX_CONCURRENT_JOBS", "3"))

RATE_LIMIT_REQUESTS = int(os.environ.get("RATE_LIMIT_REQUESTS", "25"))
RATE_LIMIT_WINDOW_SECONDS = int(os.environ.get("RATE_LIMIT_WINDOW_SECONDS", "60"))

ALLOWED_QUALITIES = {"audio", "720p", "1080p", "4k"}
JOB_ID_PATTERN = re.compile(r"^[a-f0-9]{12}$")

# Optional cookies file via env var (base64 encoded or file path) - never hardcoded
COOKIES_PATH = os.environ.get("YT_COOKIES_FILE", "").strip() or None
if not COOKIES_PATH and os.environ.get("YT_COOKIES_B64"):
    try:
        _decoded = base64.b64decode(os.environ["YT_COOKIES_B64"])
        _cookie_tmp = os.path.join(tempfile.gettempdir(), "cv_yt_cookies.txt")
        with open(_cookie_tmp, "wb") as _cf:
            _cf.write(_decoded)
        COOKIES_PATH = _cookie_tmp
        logger.info("Loaded yt-dlp cookies from YT_COOKIES_B64 environment variable.")
    except Exception as exc:
        logger.warning("Failed to decode YT_COOKIES_B64: %s", exc)


def parse_allowed_origins():
    raw = os.environ.get("ALLOWED_ORIGINS", "").strip()
    if raw:
        origins = [o.strip().rstrip("/") for o in raw.split(",") if o.strip()]
    elif os.environ.get("ALLOW_ALL_ORIGINS", "false").lower() == "true":
        return "*"
    else:
        origins = [
            "http://127.0.0.1:5000",
            "http://localhost:5000",
            "http://127.0.0.1:8788",
            "http://localhost:8788",
            "null",
        ]
    render_url = (os.environ.get("RENDER_EXTERNAL_URL") or "").strip().rstrip("/")
    if render_url and origins != "*" and render_url not in origins:
        origins.append(render_url)
    return origins


ALLOWED_ORIGINS = parse_allowed_origins()

app = Flask(__name__, static_folder=BASE_DIR)
app.wsgi_app = ProxyFix(app.wsgi_app, x_for=1, x_proto=1, x_host=1)
app.config["MAX_CONTENT_LENGTH"] = 16 * 1024  # 16 KB max JSON payload

CORS(
    app,
    origins=ALLOWED_ORIGINS,
    expose_headers=["Content-Disposition", "X-Filename", "Content-Length"],
    allow_private_network=not IS_PRODUCTION,
)


@app.after_request
def add_security_headers(response):
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["X-Frame-Options"] = "DENY"
    response.headers["Referrer-Policy"] = "strict-origin-when-cross-origin"
    return response


# ---------------------------------------------------------------------------
# State, Concurrency & Rate Limiting
# ---------------------------------------------------------------------------
ACTIVE_JOBS = {}
JOBS_LOCK = threading.Lock()
DOWNLOAD_SEMAPHORE = threading.Semaphore(MAX_CONCURRENT_JOBS)

RATE_BUCKETS = defaultdict(deque)
RATE_LOCK = threading.Lock()


def get_client_ip() -> str:
    forwarded = request.headers.get("X-Forwarded-For", "")
    if forwarded:
        return forwarded.split(",")[0].strip()
    return request.remote_addr or "unknown"


def rate_limit(limit: int = RATE_LIMIT_REQUESTS, window: int = RATE_LIMIT_WINDOW_SECONDS):
    def decorator(fn):
        @wraps(fn)
        def wrapper(*args, **kwargs):
            ip = get_client_ip()
            now = time.time()
            with RATE_LOCK:
                bucket = RATE_BUCKETS[ip]
                while bucket and now - bucket[0] > window:
                    bucket.popleft()
                if len(bucket) >= limit:
                    logger.warning("Rate limit exceeded for IP %s on %s", ip, request.path)
                    return jsonify({
                        "error": f"Too many requests. Please wait {window} seconds and try again."
                    }), 429
                bucket.append(now)
            return fn(*args, **kwargs)
        return wrapper
    return decorator


# ---------------------------------------------------------------------------
# Security & Validation Helpers
# ---------------------------------------------------------------------------
def is_forbidden_ip(ip_str: str) -> bool:
    try:
        ip_obj = ipaddress.ip_address(ip_str)
        return (
            ip_obj.is_private
            or ip_obj.is_loopback
            or ip_obj.is_link_local
            or ip_obj.is_multicast
            or ip_obj.is_reserved
            or ip_obj.is_unspecified
        )
    except ValueError:
        return True


def validate_public_url(raw_url: str):
    """Validate URL scheme, length, and block SSRF targets (private/loopback/link-local IPs)."""
    if not raw_url or not isinstance(raw_url, str):
        return None, "Please provide a valid video URL."

    url = raw_url.strip()
    if len(url) > 2048:
        return None, "URL is too long (max 2048 characters)."
    if any(ch in url for ch in ("\r", "\n", "\x00", " ")):
        return None, "URL contains invalid whitespace or control characters."

    try:
        parsed = urllib.parse.urlparse(url)
    except Exception:
        return None, "Invalid URL format."

    if parsed.scheme not in ("http", "https"):
        return None, "Only http:// and https:// URLs are allowed."

    hostname = (parsed.hostname or "").strip().lower()
    if not hostname:
        return None, "URL must include a valid domain name."
    if hostname in ("localhost", "127.0.0.1", "0.0.0.0", "::1") or hostname.endswith(".local"):
        return None, "Local or internal network URLs are not allowed."

    try:
        infos = socket.getaddrinfo(hostname, None)
        if not infos:
            return None, "Could not resolve domain name."
        for info in infos:
            ip_addr = info[4][0]
            if is_forbidden_ip(ip_addr):
                return None, "Access to private or internal network addresses is blocked."
    except socket.gaierror:
        return None, "Domain name could not be resolved."

    return url, None


def sanitize_error_message(exc: Exception) -> str:
    msg = str(exc) or "Download failed."
    # Strip any local filesystem paths from user-facing errors
    msg = re.sub(r"[A-Za-z]:\\[^\s]+", "[path]", msg)
    msg = re.sub(r"/(?:tmp|var|app|home|opt|usr|etc)/[^\s]+", "[path]", msg)
    if "Sign in to confirm you're not a bot" in msg or "confirm you’re not a bot" in msg:
        return "Platform requested bot verification for this server IP. Try again later or configure cookies."
    if "Private video" in msg or "Sign in" in msg:
        return "This video requires authentication or is private and cannot be accessed."
    if "HTTP Error 429" in msg:
        return "The source platform is temporarily rate-limiting requests. Please try again shortly."
    return msg[:300]


def get_ffmpeg_path() -> str:
    sys_ffmpeg = shutil.which("ffmpeg")
    if sys_ffmpeg:
        return sys_ffmpeg
    try:
        import imageio_ffmpeg
        return imageio_ffmpeg.get_ffmpeg_exe()
    except Exception:
        return None


def get_deno_path() -> str:
    sys_deno = shutil.which("deno")
    if sys_deno:
        return sys_deno
    try:
        import deno
        return deno.find_deno_bin()
    except Exception:
        return None


def clean_safe_ascii_filename(title: str, ext: str = "mp4", prefix: str = "") -> str:
    safe = re.sub(r"[^a-zA-Z0-9_\-\. ]", "", title or "creator_video")
    safe = safe.strip()[:70].strip() or "video"
    if prefix:
        return f"{prefix}{safe}.{ext}"
    return f"{safe}.{ext}"


def clean_safe_folder_name(name: str) -> str:
    safe = re.sub(r"[^a-zA-Z0-9_\-\. ]", "", name or "Playlist")
    return safe.strip()[:60].strip() or "Playlist"


def normalize_playlist_url(url: str) -> str:
    """Convert YouTube watch+list URLs into canonical playlist URLs so yt-dlp extracts all entries."""
    try:
        parsed = urllib.parse.urlparse(url)
        host = (parsed.netloc or "").lower()
        if "youtube.com" in host or "youtu.be" in host:
            qs = urllib.parse.parse_qs(parsed.query)
            list_ids = qs.get("list")
            if list_ids and list_ids[0]:
                return f"https://www.youtube.com/playlist?list={urllib.parse.quote(list_ids[0])}"
    except Exception:
        pass
    return url


# ---------------------------------------------------------------------------
# Temporary File & Job Cleanup
# ---------------------------------------------------------------------------
def safe_remove_path(path: str):
    if not path:
        return
    try:
        if os.path.isfile(path):
            os.remove(path)
        elif os.path.isdir(path):
            shutil.rmtree(path, ignore_errors=True)
    except Exception as exc:
        logger.debug("Cleanup skip for %s: %s", path, exc)


def cleanup_worker():
    while True:
        time.sleep(60)
        now = time.time()
        expired_jobs = []
        with JOBS_LOCK:
            for jid, job in list(ACTIVE_JOBS.items()):
                age = now - job.get("updated_at", now)
                if age > JOB_TTL_SECONDS:
                    expired_jobs.append((jid, job.get("file_path")))
                    ACTIVE_JOBS.pop(jid, None)

        for jid, fpath in expired_jobs:
            if AUTO_CLEANUP:
                safe_remove_path(fpath)
            logger.debug("Expired job %s cleaned up.", jid)

        if AUTO_CLEANUP:
            try:
                for root, dirs, files in os.walk(DOWNLOAD_DIR, topdown=False):
                    for fname in files:
                        fp = os.path.join(root, fname)
                        if now - os.path.getmtime(fp) > FILE_TTL_SECONDS:
                            safe_remove_path(fp)
                    if root != DOWNLOAD_DIR and not os.listdir(root):
                        os.rmdir(root)
            except Exception as exc:
                logger.debug("Temp dir sweep error: %s", exc)


threading.Thread(target=cleanup_worker, daemon=True).start()


# ---------------------------------------------------------------------------
# Job Progress & yt-dlp Download Logic
# ---------------------------------------------------------------------------
def update_job(job_id: str, **kwargs):
    with JOBS_LOCK:
        if job_id not in ACTIVE_JOBS:
            ACTIVE_JOBS[job_id] = {
                "status": "starting",
                "percent": 0,
                "speed": "",
                "eta": "",
                "downloaded_bytes": 0,
                "total_bytes": 0,
                "stage": "Initializing...",
                "error": None,
                "file_path": None,
                "filename": None,
                "updated_at": time.time(),
            }
        ACTIVE_JOBS[job_id].update(kwargs)
        ACTIVE_JOBS[job_id]["updated_at"] = time.time()


def make_progress_hook(job_id: str):
    def hook(d):
        status = d.get("status")
        if status == "downloading":
            total = d.get("total_bytes") or d.get("total_bytes_estimate") or 0
            downloaded = d.get("downloaded_bytes") or 0
            percent = 0
            if total > 0:
                percent = round((downloaded / total) * 100, 1)
            else:
                p_str = d.get("_percent_str", "").replace("%", "").strip()
                try:
                    percent = float(p_str)
                except Exception:
                    percent = 0

            speed_str = d.get("_speed_str", "").strip() or ""
            eta_str = d.get("_eta_str", "").strip() or ""

            if total > 0:
                mb_total = total / (1024 * 1024)
                stage = f"{percent}% of {mb_total:.1f} MB"
            else:
                mb_down = downloaded / (1024 * 1024)
                stage = f"{mb_down:.1f} MB downloaded"

            update_job(
                job_id,
                status="downloading",
                percent=percent,
                speed=speed_str,
                eta=eta_str,
                downloaded_bytes=downloaded,
                total_bytes=total,
                stage=stage,
            )
        elif status == "finished":
            update_job(
                job_id,
                status="merging",
                percent=99,
                stage="Merging audio & video streams (FFmpeg)...",
            )
        elif status == "error":
            update_job(
                job_id,
                status="error",
                error="Stream download encountered an error.",
            )
    return hook


def build_base_ydl_opts(use_js_runtime: bool = False):
    opts = {
        "quiet": True,
        "no_warnings": True,
        "socket_timeout": 10,
        "retries": 1,
    }
    if use_js_runtime:
        deno_bin = get_deno_path()
        if deno_bin:
            opts["js_runtimes"] = {"deno": {"path": deno_bin}}
    else:
        opts["js_runtimes"] = {}
    if COOKIES_PATH and os.path.exists(COOKIES_PATH):
        opts["cookiefile"] = COOKIES_PATH
    return opts


def extract_info_with_fallback(base_opts: dict, url: str, download: bool = False):
    """Use fast JS-free YouTube clients first in production to avoid 0.1-CPU timeouts."""
    if IS_PRODUCTION:
        attempts = [
            (["android_sdkless", "tv_embedded"], False),
            (["android_vr"], False),
            (None, True),
        ]
    else:
        attempts = [
            (None, True),
            (["android_sdkless", "tv_embedded"], False),
            (["android_vr"], False),
        ]

    last_exc = None
    for clients, use_js in attempts:
        opts = dict(base_opts)
        if use_js:
            deno_bin = get_deno_path()
            if deno_bin:
                opts["js_runtimes"] = {"deno": {"path": deno_bin}}
        else:
            opts["js_runtimes"] = {}

        if clients is not None:
            existing = dict(opts.get("extractor_args") or {})
            yt_args = dict(existing.get("youtube") or {})
            yt_args["player_client"] = clients
            existing["youtube"] = yt_args
            opts["extractor_args"] = existing
        try:
            with yt_dlp.YoutubeDL(opts) as ydl:
                info = ydl.extract_info(url, download=download)
                return info, ydl
        except Exception as exc:
            last_exc = exc
            msg = str(exc)
            if any(k in msg.lower() for k in ("player response", "sign in", "403", "timed out", "bot", "requested format", "reload")):
                logger.info("Retrying extraction for %s with next client %s", url, clients)
                continue
            raise
    raise last_exc


def run_background_download(job_id: str, url: str, quality: str, playlist_name=None, item_index=None):
    with DOWNLOAD_SEMAPHORE:
        ffmpeg_bin = get_ffmpeg_path()

        if quality == "audio":
            fmt = "bestaudio/best"
        elif quality == "720p":
            fmt = (
                "bestvideo[height<=720][ext=mp4]+bestaudio[ext=m4a]/bestvideo[height<=720]+bestaudio/best[height<=720]/bestvideo+bestaudio/best"
                if ffmpeg_bin
                else "best[height<=720]/best"
            )
        elif quality == "4k":
            fmt = (
                "bestvideo[ext=mp4]+bestaudio[ext=m4a]/bestvideo+bestaudio/best"
                if ffmpeg_bin
                else "best"
            )
        else:
            fmt = (
                "bestvideo[height<=1080][ext=mp4]+bestaudio[ext=m4a]/bestvideo[height<=1080]+bestaudio/best[height<=1080]/bestvideo+bestaudio/best"
                if ffmpeg_bin
                else "best[height<=1080]/best"
            )

        target_dir = DOWNLOAD_DIR
        if playlist_name and not AUTO_CLEANUP:
            target_dir = os.path.join(DOWNLOAD_DIR, clean_safe_folder_name(playlist_name))
            os.makedirs(target_dir, exist_ok=True)

        out_template = os.path.join(target_dir, f"{job_id}_%(title).70B.%(ext)s")

        ydl_opts = build_base_ydl_opts()
        ydl_opts.update({
            "format": fmt,
            "outtmpl": out_template,
            "noplaylist": True,
            "max_filesize": MAX_FILESIZE_MB * 1024 * 1024,
            "progress_hooks": [make_progress_hook(job_id)],
        })

        if ffmpeg_bin:
            ydl_opts["ffmpeg_location"] = ffmpeg_bin
            if quality == "audio":
                ydl_opts["postprocessors"] = [{
                    "key": "FFmpegExtractAudio",
                    "preferredcodec": "mp3",
                    "preferredquality": "320",
                }]
            else:
                ydl_opts["merge_output_format"] = "mp4"

        try:
            update_job(job_id, status="starting", stage="Checking media metadata & limits...")
            info_opts = build_base_ydl_opts()
            info_opts.update({"skip_download": True, "noplaylist": True})
            meta, _ = extract_info_with_fallback(info_opts, url, download=False)
            if not meta:
                raise ValueError("Unable to inspect media metadata.")
            duration = meta.get("duration") or 0
            if duration and duration > MAX_DURATION_SECONDS:
                max_mins = MAX_DURATION_SECONDS // 60
                raise ValueError(f"Video exceeds the maximum allowed duration ({max_mins} minutes).")

            update_job(job_id, status="starting", stage="Contacting platform & downloading streams...")
            info, ydl = extract_info_with_fallback(ydl_opts, url, download=True)
            raw_title = info.get("title") or "creator_video"
            ext = "mp3" if quality == "audio" else "mp4"

            matches = glob.glob(os.path.join(target_dir, f"{job_id}_*"))
            if not matches:
                prep = ydl.prepare_filename(info)
                base, _ = os.path.splitext(prep)
                matches = glob.glob(f"{base}*")

            if not matches:
                raise FileNotFoundError("Downloaded media file could not be found on disk.")

            matches.sort(key=os.path.getmtime, reverse=True)
            final_path = matches[0]

            max_bytes = MAX_FILESIZE_MB * 1024 * 1024
            if os.path.getsize(final_path) > max_bytes:
                safe_remove_path(final_path)
                raise ValueError(f"File exceeds the {MAX_FILESIZE_MB} MB download limit.")

            prefix = f"{int(item_index):02d} - " if item_index is not None else ""
            safe_name = clean_safe_ascii_filename(raw_title, ext, prefix=prefix)
            update_job(
                job_id,
                status="completed",
                percent=100,
                stage="Completed! Ready to save.",
                file_path=final_path,
                filename=safe_name,
                raw_title=raw_title,
                title=raw_title,
                thumbnail=info.get("thumbnail") or "",
                uploader=info.get("uploader") or info.get("channel") or "@Creator",
                duration=info.get("duration_string") or "00:00",
                platform=info.get("extractor_key") or "Video",
            )
            logger.info("Job %s completed: %s", job_id, safe_name)
        except Exception as exc:
            logger.error("Job %s failed: %s", job_id, exc)
            for leftover in glob.glob(os.path.join(target_dir, f"{job_id}_*")):
                safe_remove_path(leftover)
            update_job(job_id, status="error", error=sanitize_error_message(exc))


# ---------------------------------------------------------------------------
# Routes
# ---------------------------------------------------------------------------
@app.route("/", methods=["GET"])
def index():
    p = os.path.join(BASE_DIR, "index.html")
    if os.path.exists(p):
        return send_from_directory(BASE_DIR, "index.html")
    return jsonify({"service": "CreatorVault API", "status": "online"}), 200


@app.route("/config.js", methods=["GET"])
def config_js():
    p = os.path.join(BASE_DIR, "config.js")
    if os.path.exists(p):
        return send_from_directory(BASE_DIR, "config.js", mimetype="application/javascript")
    return "", 404


@app.route("/health", methods=["GET"])
def health():
    ffmpeg_bin = get_ffmpeg_path()
    with JOBS_LOCK:
        active_count = sum(
            1 for j in ACTIVE_JOBS.values() if j.get("status") in ("starting", "downloading", "merging")
        )
    return jsonify({
        "status": "online",
        "engine": "CreatorVault Flask + yt-dlp",
        "ffmpeg_available": bool(ffmpeg_bin),
        "deno_available": bool(get_deno_path()),
        "auto_cleanup": AUTO_CLEANUP,
        "active_jobs": active_count,
        "limits": {
            "max_duration_seconds": MAX_DURATION_SECONDS,
            "max_filesize_mb": MAX_FILESIZE_MB,
            "max_playlist_items": MAX_PLAYLIST_ITEMS,
        },
    })


@app.route("/info", methods=["POST"])
@rate_limit()
def video_info():
    data = request.get_json(silent=True) or {}
    url, err = validate_public_url(data.get("url") or "")
    if err:
        return jsonify({"error": err}), 400

    ydl_opts = build_base_ydl_opts()
    ydl_opts.update({"skip_download": True, "noplaylist": True})

    try:
        info, _ = extract_info_with_fallback(ydl_opts, url, download=False)
        if not info:
            return jsonify({"error": "Could not inspect this video URL."}), 404
        formats = info.get("formats") or []
        resolutions = sorted(
            {f"{f.get('height')}p" for f in formats if f.get("height")},
            key=lambda x: int(x.replace("p", "")),
            reverse=True,
        )
        return jsonify({
            "title": info.get("title") or "Untitled Creator Video",
            "uploader": info.get("uploader") or info.get("channel") or "@Creator",
            "thumbnail": info.get("thumbnail") or "",
            "duration": info.get("duration_string") or "00:00",
            "platform": info.get("extractor_key") or "Video",
            "available_resolutions": resolutions[:6],
        })
    except Exception as exc:
        logger.warning("/info failed for %s: %s", url, exc)
        return jsonify({"error": sanitize_error_message(exc)}), 500


@app.route("/playlist_info", methods=["POST"])
@rate_limit()
def playlist_info():
    data = request.get_json(silent=True) or {}
    raw_url, err = validate_public_url(data.get("url") or "")
    if err:
        return jsonify({"error": err}), 400

    url = normalize_playlist_url(raw_url)
    ydl_opts = build_base_ydl_opts()
    ydl_opts.update({
        "skip_download": True,
        "extract_flat": "in_playlist",
        "noplaylist": False,
        "ignoreerrors": True,
        "playlistend": MAX_PLAYLIST_ITEMS,
    })

    try:
        with yt_dlp.YoutubeDL(ydl_opts) as ydl:
            info = ydl.extract_info(url, download=False)
            if not info:
                return jsonify({"error": "Could not load playlist or video info."}), 404

            raw_entries = info.get("entries")
            if raw_entries is None:
                return jsonify({
                    "is_playlist": False,
                    "playlist_title": info.get("title") or "Single Video",
                    "uploader": info.get("uploader") or info.get("channel") or "@Creator",
                    "platform": info.get("extractor_key") or "Video",
                    "total": 1,
                    "entries": [{
                        "index": 1,
                        "title": info.get("title") or "Video 1",
                        "url": info.get("webpage_url") or raw_url,
                        "duration": info.get("duration_string") or "",
                        "thumbnail": info.get("thumbnail") or "",
                    }],
                })

            items = []
            for entry in raw_entries:
                if not entry:
                    continue
                title = entry.get("title") or ""
                if title in ("[Deleted video]", "[Private video]"):
                    continue

                entry_url = entry.get("webpage_url") or entry.get("url") or ""
                entry_id = entry.get("id") or ""
                if entry_url and not entry_url.startswith("http"):
                    if "youtube" in (info.get("extractor_key") or "").lower() or len(entry_id) == 11:
                        entry_url = f"https://www.youtube.com/watch?v={entry_id or entry_url}"
                if not entry_url and entry_id:
                    entry_url = f"https://www.youtube.com/watch?v={entry_id}"
                if not entry_url:
                    continue

                thumbs = entry.get("thumbnails") or []
                thumb = entry.get("thumbnail") or (thumbs[-1].get("url") if thumbs else "")
                dur = entry.get("duration_string") or ""
                if not dur and entry.get("duration"):
                    secs = int(entry["duration"])
                    mins, s = divmod(secs, 60)
                    hrs, mins = divmod(mins, 60)
                    dur = f"{hrs}:{mins:02d}:{s:02d}" if hrs else f"{mins}:{s:02d}"

                items.append({
                    "index": len(items) + 1,
                    "title": title or f"Video {len(items) + 1}",
                    "url": entry_url,
                    "duration": dur,
                    "thumbnail": thumb,
                })
                if len(items) >= MAX_PLAYLIST_ITEMS:
                    break

            if not items:
                return jsonify({"error": "No playable videos found in this playlist."}), 404

            return jsonify({
                "is_playlist": True,
                "playlist_title": info.get("title") or "Playlist",
                "uploader": info.get("uploader") or info.get("channel") or "@Creator",
                "platform": info.get("extractor_key") or "Playlist",
                "total": len(items),
                "max_playlist_items": MAX_PLAYLIST_ITEMS,
                "entries": items,
            })
    except Exception as exc:
        logger.warning("/playlist_info failed for %s: %s", url, exc)
        return jsonify({"error": sanitize_error_message(exc)}), 500


@app.route("/start_download", methods=["POST"])
@rate_limit()
def start_download():
    data = request.get_json(silent=True) or {}
    url, err = validate_public_url(data.get("url") or "")
    if err:
        return jsonify({"error": err}), 400

    quality = (data.get("quality") or "1080p").lower()
    if quality not in ALLOWED_QUALITIES:
        quality = "1080p"

    playlist_name = (data.get("playlist_name") or "").strip()[:80] or None
    raw_idx = data.get("item_index")
    item_index = None
    if raw_idx is not None:
        try:
            item_index = max(1, min(int(raw_idx), MAX_PLAYLIST_ITEMS))
        except (TypeError, ValueError):
            item_index = None

    job_id = uuid.uuid4().hex[:12]
    update_job(job_id, status="starting", stage="Queueing download...")

    t = threading.Thread(
        target=run_background_download,
        args=(job_id, url, quality, playlist_name, item_index),
        daemon=True,
    )
    t.start()

    return jsonify({"job_id": job_id})


@app.route("/progress/<job_id>", methods=["GET"])
def progress(job_id):
    if not JOB_ID_PATTERN.match(job_id):
        return jsonify({"status": "error", "error": "Invalid job ID"}), 400

    with JOBS_LOCK:
        job = ACTIVE_JOBS.get(job_id)
        if not job:
            return jsonify({"status": "error", "error": "Job not found or expired"}), 404
        # Never expose internal server file_path to API clients
        safe_job = {k: v for k, v in job.items() if k != "file_path"}
        return jsonify(safe_job)


def stream_file_and_cleanup(file_path: str, filename: str, job_id: str):
    if not AUTO_CLEANUP:
        resp = make_response(send_file(file_path, as_attachment=True, download_name=filename))
        resp.headers["X-Filename"] = filename
        return resp

    file_size = os.path.getsize(file_path)

    def generate():
        try:
            with open(file_path, "rb") as fh:
                while True:
                    chunk = fh.read(256 * 1024)
                    if not chunk:
                        break
                    yield chunk
        finally:
            safe_remove_path(file_path)
            with JOBS_LOCK:
                ACTIVE_JOBS.pop(job_id, None)

    resp = Response(generate(), mimetype="application/octet-stream")
    resp.headers["Content-Disposition"] = f'attachment; filename="{filename}"'
    resp.headers["X-Filename"] = filename
    resp.headers["Content-Length"] = str(file_size)
    return resp


@app.route("/get_file/<job_id>", methods=["GET"])
def get_file(job_id):
    if not JOB_ID_PATTERN.match(job_id):
        return jsonify({"error": "Invalid job ID."}), 400

    with JOBS_LOCK:
        job = ACTIVE_JOBS.get(job_id)
    if not job or job.get("status") != "completed":
        return jsonify({"error": "File not ready or expired."}), 404

    file_path = job.get("file_path")
    filename = job.get("filename") or "download.mp4"

    if not file_path or not os.path.exists(file_path):
        return jsonify({"error": "File could not be found on server."}), 404

    return stream_file_and_cleanup(file_path, filename, job_id)


@app.route("/download", methods=["POST"])
@rate_limit()
def direct_download():
    data = request.get_json(silent=True) or {}
    url, err = validate_public_url(data.get("url") or "")
    if err:
        return jsonify({"error": err}), 400

    quality = (data.get("quality") or "1080p").lower()
    if quality not in ALLOWED_QUALITIES:
        quality = "1080p"

    job_id = uuid.uuid4().hex[:12]
    update_job(job_id, status="starting")
    run_background_download(job_id, url, quality)

    with JOBS_LOCK:
        job = ACTIVE_JOBS.get(job_id)
    if not job or job.get("status") != "completed":
        err_msg = (job.get("error") if job else None) or "Download failed"
        return jsonify({"error": err_msg}), 500

    file_path = job.get("file_path")
    filename = job.get("filename") or "download.mp4"
    return stream_file_and_cleanup(file_path, filename, job_id)


def is_port_in_use(host: str, port: int) -> bool:
    check_host = "127.0.0.1" if host == "0.0.0.0" else host
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.settimeout(0.5)
        return s.connect_ex((check_host, port)) == 0


if __name__ == "__main__":
    if is_port_in_use(HOST, PORT):
        logger.info("CreatorVault Engine is already running on http://%s:%s", HOST, PORT)
        sys.exit(0)
    ffmpeg_bin = get_ffmpeg_path()
    logger.info(
        "Starting CreatorVault Engine on %s:%s (FFmpeg=%s, auto_cleanup=%s)",
        HOST, PORT, bool(ffmpeg_bin), AUTO_CLEANUP,
    )
    app.run(host=HOST, port=PORT, debug=False, threaded=True, use_reloader=False)
