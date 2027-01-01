from flask import Flask, request, jsonify, Response, send_file, after_this_request
from flask_cors import CORS
import os
import re
import shutil
import tempfile
import time
import yt_dlp
import requests
import imageio_ffmpeg
app = Flask(__name__)
CORS(app)

YOUTUBE_RE = re.compile(
    r"^(?:https?://)?(?:www\.|m\.)?(?:youtube\.com/(?:watch\?(?:.*&)?v=|shorts/|embed/)|youtu\.be/)([A-Za-z0-9_-]{11})",
    re.I,
)

# Plusieurs clients YouTube : certains sont bloqués selon l'IP du serveur.
PLAYER_CLIENTS = [
    "android_vr",
    "visionos",
    "tv_samsung",
    "web_safari",
    "ios",
    "android",
    "tv",
    "web_embedded",
]

INFO_CACHE = {}


def video_id_from_url(url):
    if not url:
        return None
    match = YOUTUBE_RE.match(url.strip())
    return match.group(1) if match else None


def ydl_options(format_selector=None):
    options = {
        "quiet": True,
        "noplaylist": True,
        "socket_timeout": 25,
        "retries": 3,
        "extractor_args": {
            "youtube": [f"player_client={client}" for client in PLAYER_CLIENTS]
        },
    }
    if format_selector:
        options["format"] = format_selector
    return options


def extract_with_fallback(url, format_selector=None):
    last_error = None
    for client in PLAYER_CLIENTS:
        options = ydl_options(format_selector)
        options["extractor_args"]["youtube"] = [f"player_client={client}"]
        try:
            with yt_dlp.YoutubeDL(options) as ydl:
                return ydl.extract_info(url, download=False)
        except Exception as exc:
            last_error = exc
    raise last_error or RuntimeError("Extraction YouTube impossible")


def combined_formats(info):
    formats = []
    for item in info.get("formats", []):
        if item.get("vcodec") in (None, "none"):
            continue
        if item.get("acodec") in (None, "none"):
            continue
        if item.get("protocol") not in (None, "https", "http"):
            continue
        if item.get("ext") not in ("mp4", "webm", None):
            continue
        formats.append(item)
    formats.sort(
        key=lambda f: (
            f.get("height") or 0,
            1 if f.get("ext") == "mp4" else 0,
        ),
        reverse=True,
    )
    return formats


def public_format(item):
    return {
        "format_id": item.get("format_id"),
        "ext": item.get("ext"),
        "width": item.get("width"),
        "height": item.get("height"),
        "filesize": item.get("filesize"),
        "protocol": item.get("protocol"),
    }


@app.route("/api/health")
def health():
    return jsonify({"ok": True, "yt_dlp": yt_dlp.version.__version__})


@app.route("/api/yt-info")
def yt_info():
    url = request.args.get("url", "")
    video_id = video_id_from_url(url)
    if not video_id:
        return jsonify({"error": "URL YouTube invalide"}), 400

    cached = INFO_CACHE.get(video_id)
    if cached and time.time() - cached[0] < 600:
        return jsonify(cached[1])

    try:
        info = extract_with_fallback(url)
        formats = combined_formats(info)
        if not formats:
            formats = [{
                "format_id": "merged",
                "ext": "mp4",
                "height": 720,
                "protocol": "https",
            }]
        payload = {
            "title": info.get("title"),
            "duration": info.get("duration"),
            "thumbnail": info.get("thumbnail"),
            "formats": [public_format(item) for item in formats],
        }
        INFO_CACHE[video_id] = (time.time(), payload)
        return jsonify(payload)
    except Exception as exc:
        return jsonify({"error": str(exc)}), 500


def download_merged(url, height=720):
    temp_dir = tempfile.mkdtemp(prefix="ytproxy-")
    output_template = os.path.join(temp_dir, "video.%(ext)s")
    options = ydl_options(
        f"bestvideo[height<={height}][ext=mp4]+bestaudio[ext=m4a]/"
        f"best[height<={height}][ext=mp4]/best[height<={height}]/best"
    )
    options.update({
        "outtmpl": output_template,
        "ffmpeg_location": imageio_ffmpeg.get_ffmpeg_exe(),
        "merge_output_format": "mp4",
        "final_ext": "mp4",
        "noprogress": True,
    })
    with yt_dlp.YoutubeDL(options) as ydl:
        ydl.download([url])
    candidates = [
        os.path.join(temp_dir, name)
        for name in os.listdir(temp_dir)
        if name.lower().endswith((".mp4", ".webm", ".mkv"))
    ]
    if not candidates:
        shutil.rmtree(temp_dir, ignore_errors=True)
        raise RuntimeError("Le fichier vidéo fusionné est introuvable")
    candidates.sort(key=lambda path: os.path.getsize(path), reverse=True)
    return temp_dir, candidates[0]


@app.route("/api/yt-download")
def yt_download():
    url = request.args.get("url", "")
    fmt = request.args.get("format_id")
    if not video_id_from_url(url):
        return jsonify({"error": "URL YouTube invalide"}), 400

    try:
        if fmt == "merged" or not fmt:
            temp_dir, file_path = download_merged(url)

            @after_this_request
            def cleanup(response):
                shutil.rmtree(temp_dir, ignore_errors=True)
                return response

            return send_file(
                file_path,
                mimetype="video/mp4",
                as_attachment=False,
                conditional=True,
                download_name="video.mp4",
            )

        info = extract_with_fallback(url)
        target = None
        for item in info.get("formats", []):
            if item.get("format_id") == fmt:
                target = item
                break
        if target is None:
            return jsonify({"error": "Format introuvable"}), 404

        direct = target.get("url") or info.get("url")
        if not direct:
            return jsonify({"error": "Aucune URL de téléchargement trouvée"}), 500

        headers = target.get("http_headers") or {}
        upstream = requests.get(
            direct,
            headers=headers,
            stream=True,
            timeout=(15, 120),
        )
        upstream.raise_for_status()

        response_headers = {
            "Content-Type": upstream.headers.get("Content-Type", "video/mp4"),
        }
        return Response(
            upstream.iter_content(chunk_size=65536),
            headers=response_headers,
        )
    except Exception as exc:
        return jsonify({"error": str(exc)}), 500


if __name__ == "__main__":
    app.run(
        host="0.0.0.0",
        port=int(os.environ.get("PORT", "5001")),
        debug=False,
    )
