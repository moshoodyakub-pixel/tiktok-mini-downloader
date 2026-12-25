import json
import os
import re
import shutil
import tempfile
import threading
import time
import uuid
from pathlib import Path
from urllib.parse import urlparse

from flask import Flask, jsonify, render_template, request, send_file, send_from_directory
import yt_dlp
from yt_dlp.utils import download_range_func

try:
    import curl_cffi  # noqa: F401
    from yt_dlp.networking.impersonate import ImpersonateTarget
    IMPERSONATE_CHROME = ImpersonateTarget.from_str("chrome")
except Exception:
    IMPERSONATE_CHROME = None

app = Flask(__name__)

DOWNLOAD_DIR = Path(tempfile.gettempdir()) / "mini_tiktok_dl"
DOWNLOAD_DIR.mkdir(parents=True, exist_ok=True)

JOB_TTL_SECONDS = 600
MAX_FILE_BYTES = 150 * 1024 * 1024
CLEANUP_LOCK = threading.Lock()

YOUTUBE_HOSTS = {
    "youtube.com",
    "www.youtube.com",
    "m.youtube.com",
    "music.youtube.com",
    "youtu.be",
    "www.youtu.be",
    "youtube-nocookie.com",
    "www.youtube-nocookie.com",
}


def cleanup_old_jobs() -> None:
    now = time.time()
    with CLEANUP_LOCK:
        for folder in DOWNLOAD_DIR.iterdir():
            if not folder.is_dir():
                continue
            try:
                meta_path = folder / "meta.json"
                if meta_path.is_file():
                    meta = json.loads(meta_path.read_text(encoding="utf-8"))
                    expired = now > float(meta.get("expires_at", 0))
                else:
                    expired = (now - folder.stat().st_mtime) > JOB_TTL_SECONDS
                if expired:
                    shutil.rmtree(folder, ignore_errors=True)
            except (OSError, ValueError):
                pass


def detect_platform(host: str):
    host = (host or "").lower().rstrip(".")
    if host == "tiktok.com" or host.endswith(".tiktok.com"):
        return "tiktok"
    if host in {"l.facebook.com", "lm.facebook.com"}:
        return None
    if (
        host == "facebook.com"
        or host.endswith(".facebook.com")
        or host == "fb.watch"
        or host.endswith(".fb.watch")
        or host == "fb.com"
        or host.endswith(".fb.com")
    ):
        return "facebook"
    if host in YOUTUBE_HOSTS:
        return "youtube"
    return None


def extract_supported_url(raw_text: str):
    if not raw_text:
        return None, None
    for candidate in re.findall(r"https?://[^\s<>\"']+", raw_text):
        candidate = candidate.rstrip(".,);]!?")
        try:
            parsed = urlparse(candidate)
        except ValueError:
            continue
        if parsed.scheme not in {"http", "https"}:
            continue
        platform = detect_platform(parsed.hostname)
        if platform:
            return candidate, platform
    return None, None


def parse_timestamp(raw_val):
    if raw_val is None:
        return None
    text = str(raw_val).strip()
    if not text:
        return None
    if re.fullmatch(r"\d+(?:\.\d+)?", text):
        return float(text)
    parts = text.split(":")
    if len(parts) == 2:
        mins_s, secs_s = parts
        if not (re.fullmatch(r"\d+", mins_s) and re.fullmatch(r"\d+(?:\.\d+)?", secs_s)):
            raise ValueError("Use seconds, MM:SS, or HH:MM:SS (e.g. 01:15).")
        mins, secs = int(mins_s), float(secs_s)
        if secs >= 60:
            raise ValueError("Seconds must be less than 60 in MM:SS format.")
        return mins * 60 + secs
    if len(parts) == 3:
        hrs_s, mins_s, secs_s = parts
        if not (
            re.fullmatch(r"\d+", hrs_s)
            and re.fullmatch(r"\d+", mins_s)
            and re.fullmatch(r"\d+(?:\.\d+)?", secs_s)
        ):
            raise ValueError("Use seconds, MM:SS, or HH:MM:SS (e.g. 01:02:30).")
        hrs, mins, secs = int(hrs_s), int(mins_s), float(secs_s)
        if mins >= 60 or secs >= 60:
            raise ValueError("Minutes and seconds must be less than 60 in HH:MM:SS format.")
        return hrs * 3600 + mins * 60 + secs
    raise ValueError("Use seconds, MM:SS, or HH:MM:SS (e.g. 01:15).")


def format_timestamp_display(seconds: float) -> str:
    whole = int(seconds)
    frac = seconds - whole
    hrs, rem = divmod(whole, 3600)
    mins, secs = divmod(rem, 60)
    base = f"{hrs:02d}:{mins:02d}:{secs:02d}" if hrs > 0 else f"{mins:02d}:{secs:02d}"
    if frac >= 0.05:
        frac_str = f"{frac:.2f}".lstrip("0").rstrip("0")
        return f"{base}{frac_str}"
    return base


def format_timestamp_file(seconds: float) -> str:
    whole = int(round(seconds))
    hrs, rem = divmod(whole, 3600)
    mins, secs = divmod(rem, 60)
    if hrs > 0:
        return f"{hrs:02d}h{mins:02d}m{secs:02d}s"
    return f"{mins:02d}m{secs:02d}s"


def safe_filename(name: str, fallback: str = "video", max_len: int = 80) -> str:
    cleaned = re.sub(r"[\x00-\x1f\x7f]+", "", name)
    cleaned = re.sub(r'[\\/*?:"<>|\r\n]+', "", cleaned).strip()
    cleaned = re.sub(r"\s+", "_", cleaned).strip("._ ")[:max_len]
    return cleaned or fallback


def clear_dir_contents(folder: Path) -> None:
    for item in folder.iterdir():
        try:
            if item.is_dir():
                shutil.rmtree(item, ignore_errors=True)
            else:
                item.unlink(missing_ok=True)
        except OSError:
            pass


def _get_job_file(job_id: str):
    if not re.fullmatch(r"[a-f0-9]{32}", job_id):
        return None, (jsonify({"error": "Invalid download ID."}), 400)

    job_dir = (DOWNLOAD_DIR / job_id).resolve()
    meta_path = job_dir / "meta.json"
    if not meta_path.is_file():
        return None, (jsonify({"error": "Download link expired. Please fetch the video again."}), 404)

    try:
        meta = json.loads(meta_path.read_text(encoding="utf-8"))
        file_path = (job_dir / meta["filename"]).resolve()
    except (OSError, ValueError, KeyError):
        return None, (jsonify({"error": "Could not read download metadata."}), 500)

    if file_path.parent != job_dir or not file_path.is_file():
        return None, (jsonify({"error": "File no longer available. Please fetch again."}), 404)

    return (file_path, meta), None


def build_ydl_opts(
    job_dir: Path,
    platform: str,
    mode: str,
    has_ffmpeg: bool,
    range_tuple=None,
    exact_cut: bool = False,
) -> dict:
    ydl_opts = {
        "outtmpl": str(job_dir / "%(id)s.%(ext)s"),
        "noplaylist": True,
        "quiet": True,
        "no_warnings": True,
        "socket_timeout": 25,
    }

    # Only pre-check max_filesize on full downloads; otherwise clipping a
    # short segment from a long HD video gets rejected before trimming starts.
    if range_tuple is None:
        ydl_opts["max_filesize"] = MAX_FILE_BYTES

    if range_tuple is not None:
        ydl_opts["download_ranges"] = download_range_func(None, [range_tuple])
        if exact_cut:
            ydl_opts["force_keyframes_at_cuts"] = True

    if mode == "mp3":
        ydl_opts.update({
            "format": "ba/b",
            "postprocessors": [{
                "key": "FFmpegExtractAudio",
                "preferredcodec": "mp3",
                "preferredquality": "192",
            }],
        })
    elif platform == "youtube":
        if has_ffmpeg:
            ydl_opts["format"] = "bv*+ba/b"
            ydl_opts["merge_output_format"] = "mp4"
        else:
            ydl_opts["format"] = "b[ext=mp4]/b"
        ydl_opts["format_sort"] = ["res", "fps", "vcodec:h264", "acodec:m4a", "ext:mp4", "tbr"]
    elif platform == "facebook":
        if has_ffmpeg:
            ydl_opts["format"] = "bv*+ba/hd/b"
            ydl_opts["merge_output_format"] = "mp4"
        else:
            ydl_opts["format"] = "hd/b"
        ydl_opts["format_sort"] = ["res", "fps", "ext:mp4", "vcodec:h264", "tbr"]
    else:
        if has_ffmpeg:
            ydl_opts["format"] = (
                "bv*[format_id!^=download][format_note!*=?watermark]+ba/"
                "b[format_id!^=download][format_note!*=?watermark]/"
                "b[format_id!^=download]/b"
            )
            ydl_opts["merge_output_format"] = "mp4"
        else:
            ydl_opts["format"] = (
                "b[format_id!^=download][format_note!*=?watermark]/"
                "b[format_id!^=download]/b"
            )
        ydl_opts["format_sort"] = ["res", "fps", "ext:mp4", "vcodec:h264", "tbr"]

    return ydl_opts


def extract_with_retry(url: str, platform: str, job_dir: Path, ydl_opts: dict):
    try:
        with yt_dlp.YoutubeDL(ydl_opts) as ydl:
            return ydl.extract_info(url, download=True)
    except yt_dlp.utils.DownloadError as first_exc:
        if platform in {"facebook", "youtube"} and IMPERSONATE_CHROME is not None:
            print(f"{platform.capitalize()} first attempt failed, retrying with Chrome impersonation...")
            clear_dir_contents(job_dir)
            retry_opts = dict(ydl_opts)
            retry_opts["impersonate"] = IMPERSONATE_CHROME
            try:
                with yt_dlp.YoutubeDL(retry_opts) as ydl:
                    return ydl.extract_info(url, download=True)
            except yt_dlp.utils.DownloadError as retry_exc:
                raise retry_exc from first_exc
        raise


@app.route("/")
def index():
    return render_template("index.html")


@app.route("/manifest.json")
def manifest():
    return send_from_directory(app.static_folder, "manifest.json", mimetype="application/manifest+json")


@app.route("/apple-touch-icon.png")
def apple_touch_icon():
    return send_from_directory(app.static_folder, "apple-touch-icon.png", mimetype="image/png")


@app.route("/api/health")
def health():
    cleanup_old_jobs()
    return jsonify({
        "status": "ok",
        "ffmpeg": shutil.which("ffmpeg") is not None,
        "impersonation": IMPERSONATE_CHROME is not None,
        "deno": shutil.which("deno") is not None,
        "yt_dlp_version": yt_dlp.version.__version__,
        "platforms": ["tiktok", "facebook", "youtube"],
    })


@app.route("/api/prepare", methods=["POST"])
def prepare():
    cleanup_old_jobs()

    data = request.get_json(silent=True) or {}
    raw_input = (data.get("url") or "").strip()
    mode = data.get("mode", "mp4")
    if mode not in {"mp4", "mp3"}:
        mode = "mp4"

    url, platform = extract_supported_url(raw_input)
    if not url or not platform:
        return jsonify({
            "error": "Paste a valid TikTok, Facebook, or YouTube link (tiktok.com, facebook.com, fb.watch, youtube.com, or youtu.be)."
        }), 400

    try:
        start_sec = parse_timestamp(data.get("start"))
        end_sec = parse_timestamp(data.get("end"))
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400

    exact_cut = bool(data.get("exact_cut", False))

    if start_sec is not None and end_sec is not None and end_sec <= start_sec:
        return jsonify({"error": "End time must be after start time."}), 400

    # Treat 00:00 with blank end as a full download to avoid unnecessary ffmpeg range fetching
    if start_sec == 0.0 and end_sec is None:
        start_sec = None

    has_ffmpeg = shutil.which("ffmpeg") is not None
    if mode == "mp3" and not has_ffmpeg:
        return jsonify({"error": "MP3 conversion requires ffmpeg on the server."}), 400

    has_range = (start_sec is not None) or (end_sec is not None)
    range_tuple = None
    clip_label = None
    clip_slug = None
    if has_range:
        if not has_ffmpeg:
            return jsonify({"error": "Time-range clipping requires ffmpeg. Install it locally with: winget install Gyan.FFmpeg"}), 400
        s_val = 0.0 if start_sec is None else start_sec
        e_val = float("inf") if end_sec is None else end_sec
        range_tuple = (s_val, e_val)
        s_disp = format_timestamp_display(s_val)
        e_disp = "end" if end_sec is None else format_timestamp_display(end_sec)
        clip_label = f"{s_disp}-{e_disp}"
        s_slug = format_timestamp_file(s_val)
        e_slug = "end" if end_sec is None else format_timestamp_file(end_sec)
        clip_slug = f"{s_slug}-{e_slug}"

    job_id = uuid.uuid4().hex
    job_dir = DOWNLOAD_DIR / job_id
    job_dir.mkdir(parents=True, exist_ok=True)

    ydl_opts = build_ydl_opts(
        job_dir,
        platform,
        mode,
        has_ffmpeg,
        range_tuple=range_tuple,
        exact_cut=exact_cut,
    )

    try:
        info = extract_with_retry(url, platform, job_dir, ydl_opts)
    except yt_dlp.utils.DownloadError as exc:
        shutil.rmtree(job_dir, ignore_errors=True)
        msg = re.sub(r"\x1b\[[0-9;]*m", "", str(exc))
        print(f"Download error ({platform}):", msg)
        low = msg.lower()
        if "max-filesize" in low:
            return jsonify({"error": "Video exceeds the 150 MB size limit. Try setting a start/end time range."}), 400
        if platform == "tiktok" and "/photo/" in url.lower():
            return jsonify({"error": "TikTok photo slideshows aren't supported as MP4 videos."}), 400
        if platform == "youtube":
            if any(k in low for k in ("not a bot", "confirm you're not a bot", "sign in to confirm")):
                return jsonify({
                    "error": "YouTube blocked this cloud server's IP with a bot check. Running this same app locally on your PC usually works cleanly."
                }), 429
            if any(k in low for k in ("age-restricted", "confirm your age", "members-only", "private video")):
                return jsonify({
                    "error": "This YouTube video is private, age-restricted, or members-only and cannot be fetched without sign-in."
                }), 403
            if any(k in low for k in ("is a live event", "premieres in", "live stream recording is not available")):
                return jsonify({"error": "Active live streams and upcoming premieres aren't supported yet."}), 400
            if "failed to extract any player response" in low:
                return jsonify({
                    "error": "YouTube did not return player data to this server (usually a cloud IP block or outdated yt-dlp). Test this link locally on your PC or update yt-dlp."
                }), 502
            if any(k in low for k in ("javascript runtime", "deno", "ejs", "n challenge", "signature solving")):
                return jsonify({
                    "error": "YouTube's JS challenge solver is missing or outdated on this server. Verify deno is installed and redeploy."
                }), 500
        if platform == "facebook" and any(k in low for k in (
            "login", "private", "cookies", "cannot parse data", "no video found", "not available", "registered"
        )):
            return jsonify({
                "error": "Could not access this Facebook video. Private, group, friends-only, and login-gated posts cannot be downloaded without login cookies."
            }), 403
        if any(k in low for k in ("private", "login")):
            return jsonify({"error": "This video is private or requires login."}), 403
        if any(k in low for k in ("403", "captcha", "blocked", "rate limit", "too many requests")):
            return jsonify({
                "error": f"{platform.capitalize()} blocked or rate-limited the server IP. Try again later."
            }), 429
        if has_range:
            first_line = msg.splitlines()[0] if msg.splitlines() else "Unknown error"
            short_err = first_line.split(";")[0].strip()[:160]
            return jsonify({
                "error": f"Clip failed: {short_err}"
            }), 400
        return jsonify({
            "error": "Could not fetch this link. It may be private, removed, login-gated, or region-blocked."
        }), 400
    except Exception as exc:
        shutil.rmtree(job_dir, ignore_errors=True)
        print(f"Unexpected error ({platform}):", exc)
        return jsonify({"error": "Unexpected error while processing the video."}), 500

    if not info:
        shutil.rmtree(job_dir, ignore_errors=True)
        return jsonify({"error": "No video details returned for this link."}), 400

    skip_ext = {".part", ".ytdl", ".temp", ".json"}
    files = [f for f in job_dir.iterdir() if f.is_file() and f.suffix.lower() not in skip_ext]
    if not files:
        shutil.rmtree(job_dir, ignore_errors=True)
        err_msg = (
            "No clip file was produced. Check that the start/end times fall inside the video duration."
            if has_range
            else "No output file was produced (it may exceed the 150 MB limit)."
        )
        return jsonify({"error": err_msg}), 400

    if mode == "mp3":
        mp3s = [f for f in files if f.suffix.lower() == ".mp3"]
        output_file = mp3s[0] if mp3s else max(files, key=lambda f: f.stat().st_size)
    else:
        output_file = max(files, key=lambda f: f.stat().st_size)

    file_size = output_file.stat().st_size
    if file_size == 0:
        shutil.rmtree(job_dir, ignore_errors=True)
        return jsonify({
            "error": "Produced clip was empty. Check that start/end times fall inside the video duration."
        }), 400
    if file_size > MAX_FILE_BYTES:
        shutil.rmtree(job_dir, ignore_errors=True)
        msg = (
            "Trimmed clip exceeds the 150 MB size limit. Pick a shorter time range."
            if has_range
            else "Video exceeds the 150 MB size limit."
        )
        return jsonify({"error": msg}), 400

    ext = output_file.suffix or (".mp3" if mode == "mp3" else ".mp4")
    ext_low = ext.lower()
    if ext_low == ".mp3":
        mimetype = "audio/mpeg"
    elif ext_low == ".webm":
        mimetype = "video/webm"
    elif ext_low == ".mov":
        mimetype = "video/quicktime"
    else:
        mimetype = "video/mp4"

    fallback_name = f"{platform}_video"
    max_title_len = 56 if clip_slug else 80
    title = safe_filename(
        info.get("title") or info.get("id") or fallback_name,
        fallback=fallback_name,
        max_len=max_title_len,
    )
    download_name = f"{title}_{clip_slug}{ext}" if clip_slug else f"{title}{ext}"

    width = info.get("width")
    height = info.get("height")
    vcodec = info.get("vcodec") or ""
    fid = (info.get("format_id") or "").lower()
    for rf in (info.get("requested_formats") or []):
        if rf.get("vcodec") and rf.get("vcodec") != "none":
            width = width or rf.get("width")
            height = height or rf.get("height")
            vcodec = rf.get("vcodec") or vcodec
            fid = (rf.get("format_id") or fid).lower()

    primary_fid = fid.split("+")[0]
    watermarked = primary_fid.startswith("download") if platform == "tiktok" else False

    quality_tag = None
    if platform == "facebook" and mode == "mp4":
        if primary_fid == "hd":
            quality_tag = "HD"
        elif primary_fid == "sd":
            quality_tag = "SD"

    codec_low = vcodec.lower()
    if any(tag in codec_low for tag in ("hevc", "265", "bytevc")):
        codec_label = "HEVC"
    elif any(tag in codec_low for tag in ("avc", "264")):
        codec_label = "H.264"
    elif "av01" in codec_low or "av1" in codec_low:
        codec_label = "AV1"
    elif "vp9" in codec_low or "vp09" in codec_low:
        codec_label = "VP9"
    else:
        codec_label = None

    meta = {
        "filename": output_file.name,
        "download_name": download_name,
        "mimetype": mimetype,
        "expires_at": time.time() + JOB_TTL_SECONDS,
    }
    (job_dir / "meta.json").write_text(json.dumps(meta), encoding="utf-8")

    return jsonify({
        "job_id": job_id,
        "platform": platform,
        "mode": mode,
        "preview_url": f"/api/preview/{job_id}",
        "download_url": f"/api/file/{job_id}",
        "filename": download_name,
        "size_mb": round(file_size / (1024 * 1024), 1),
        "resolution": f"{width}x{height}" if width and height else None,
        "quality_tag": quality_tag,
        "codec": codec_label,
        "watermark_free": (not watermarked) if (platform == "tiktok" and mode == "mp4") else None,
        "clip_range": clip_label,
        "cut_mode": ("exact" if exact_cut else "fast") if has_range else None,
    })


@app.route("/api/preview/<job_id>")
def preview_file(job_id: str):
    result, err = _get_job_file(job_id)
    if err:
        return err
    file_path, meta = result
    return send_file(
        file_path,
        as_attachment=False,
        mimetype=meta["mimetype"],
        conditional=True,
        max_age=300,
    )


@app.route("/api/file/<job_id>")
def serve_file(job_id: str):
    result, err = _get_job_file(job_id)
    if err:
        return err
    file_path, meta = result
    return send_file(
        file_path,
        as_attachment=True,
        download_name=meta["download_name"],
        mimetype=meta["mimetype"],
        conditional=True,
    )


if __name__ == "__main__":
    port = int(os.environ.get("PORT", 5000))
    app.run(host="0.0.0.0", port=port, debug=False, threaded=True)