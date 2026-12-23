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

app = Flask(__name__)

DOWNLOAD_DIR = Path(tempfile.gettempdir()) / "mini_tiktok_dl"
DOWNLOAD_DIR.mkdir(parents=True, exist_ok=True)

JOB_TTL_SECONDS = 600
MAX_FILE_BYTES = 150 * 1024 * 1024
CLEANUP_LOCK = threading.Lock()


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


def extract_tiktok_url(raw_text: str):
    if not raw_text:
        return None
    for candidate in re.findall(r"https?://[^\s<>\"']+", raw_text):
        candidate = candidate.rstrip(".,);]!?")
        try:
            parsed = urlparse(candidate)
        except ValueError:
            continue
        host = (parsed.hostname or "").lower()
        if parsed.scheme in {"http", "https"} and (host == "tiktok.com" or host.endswith(".tiktok.com")):
            return candidate
    return None


def safe_filename(name: str, fallback: str = "tiktok_video") -> str:
    cleaned = re.sub(r'[\\/*?:"<>|\r\n]+', "", name).strip()
    cleaned = re.sub(r"\s+", "_", cleaned).strip("._ ")[:80]
    return cleaned or fallback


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
    return jsonify({"status": "ok", "ffmpeg": shutil.which("ffmpeg") is not None})


@app.route("/api/prepare", methods=["POST"])
def prepare():
    cleanup_old_jobs()

    data = request.get_json(silent=True) or {}
    raw_input = (data.get("url") or "").strip()
    mode = data.get("mode", "mp4")
    if mode not in {"mp4", "mp3"}:
        mode = "mp4"

    url = extract_tiktok_url(raw_input)
    if not url:
        return jsonify({"error": "Paste a valid TikTok video link (tiktok.com, vm.tiktok.com, or vt.tiktok.com)."}), 400

    has_ffmpeg = shutil.which("ffmpeg") is not None
    if mode == "mp3" and not has_ffmpeg:
        return jsonify({"error": "MP3 conversion requires ffmpeg on the server."}), 400

    job_id = uuid.uuid4().hex
    job_dir = DOWNLOAD_DIR / job_id
    job_dir.mkdir(parents=True, exist_ok=True)

    ydl_opts = {
        "outtmpl": str(job_dir / "%(id)s.%(ext)s"),
        "noplaylist": True,
        "quiet": True,
        "no_warnings": True,
        "socket_timeout": 25,
        "max_filesize": MAX_FILE_BYTES,
    }

    if mode == "mp3":
        ydl_opts.update({
            "format": "ba/b",
            "postprocessors": [{
                "key": "FFmpegExtractAudio",
                "preferredcodec": "mp3",
                "preferredquality": "192",
            }],
        })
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

    try:
        with yt_dlp.YoutubeDL(ydl_opts) as ydl:
            info = ydl.extract_info(url, download=True)
    except yt_dlp.utils.DownloadError as exc:
        shutil.rmtree(job_dir, ignore_errors=True)
        msg = re.sub(r"\x1b\[[0-9;]*m", "", str(exc))
        print("Download error:", msg)
        low = msg.lower()
        if "private" in low or "login" in low:
            return jsonify({"error": "This video is private or requires login."}), 403
        if "/photo/" in url.lower():
            return jsonify({"error": "TikTok photo slideshows aren't supported as MP4 videos."}), 400
        if "max-filesize" in low:
            return jsonify({"error": "Video exceeds the 150 MB size limit."}), 400
        if any(k in low for k in ("403", "captcha", "blocked", "rate limit", "too many requests")):
            return jsonify({"error": "TikTok blocked or rate-limited the server IP. Try again later."}), 429
        return jsonify({"error": "Could not fetch this link. It may be private, removed, or region-blocked."}), 400
    except Exception as exc:
        shutil.rmtree(job_dir, ignore_errors=True)
        print("Unexpected error:", exc)
        return jsonify({"error": "Unexpected error while processing the video."}), 500

    skip_ext = {".part", ".ytdl", ".temp", ".json"}
    files = [f for f in job_dir.iterdir() if f.is_file() and f.suffix.lower() not in skip_ext]
    if not files:
        shutil.rmtree(job_dir, ignore_errors=True)
        return jsonify({"error": "No output file was produced (it may exceed the 150 MB limit)."}), 500

    if mode == "mp3":
        mp3s = [f for f in files if f.suffix.lower() == ".mp3"]
        output_file = mp3s[0] if mp3s else max(files, key=lambda f: f.stat().st_size)
    else:
        output_file = max(files, key=lambda f: f.stat().st_size)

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

    title = safe_filename(info.get("title") or info.get("id") or "tiktok_video")
    download_name = f"{title}{ext}"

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

    watermarked = fid.split("+")[0].startswith("download")
    codec_low = vcodec.lower()
    if any(tag in codec_low for tag in ("hevc", "265", "bytevc")):
        codec_label = "HEVC"
    elif any(tag in codec_low for tag in ("avc", "264")):
        codec_label = "H.264"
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
        "mode": mode,
        "preview_url": f"/api/preview/{job_id}",
        "download_url": f"/api/file/{job_id}",
        "filename": download_name,
        "size_mb": round(output_file.stat().st_size / (1024 * 1024), 1),
        "resolution": f"{width}x{height}" if width and height else None,
        "codec": codec_label,
        "watermark_free": (not watermarked) if mode == "mp4" else None,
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