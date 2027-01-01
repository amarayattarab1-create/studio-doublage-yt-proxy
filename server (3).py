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

PIPED_INSTANCES = [
    "https://pipedapi.ducks.party",
    "https://api.piped.private.coffee",
]

PLAYER_CLIENTS = [
    "android_vr",
    "visionos",
    "web_safari",
]

INFO_CACHE = {}
PIPED_CACHE = {}
SOCIALKIT_CACHE = {}
SOCIALKIT_ACCESS_KEY = os.environ.get("SOCIALKIT_ACCESS_KEY", "").strip()


def video_id_from_url(url):
    if not url:
        return None
    match = YOUTUBE_RE.match(url.strip())
    return match.group(1) if match else None


def quality_height(value):
    match = re.search(r"(\d{3,4})", str(value or ""))
    return int(match.group(1)) if match else 0


def piped_stream(video_id):
    cached = PIPED_CACHE.get(video_id)
    if cached and time.time() - cached[0] < 600:
        return cached[1]

    last_error = None
    for base in PIPED_INSTANCES:
        try:
            response = requests.get(
                base + "/streams/" + video_id,
                headers={"User-Agent": "Mozilla/5.0", "Accept": "application/json"},
                timeout=(8, 25),
            )
            response.raise_for_status()
            data = response.json()
            candidates = []
            for item in data.get("videoStreams", []):
                url = item.get("url") or ""
                if item.get("videoOnly"):
                    continue
                if not item.get("mimeType", "").startswith("video/mp4"):
                    continue
                if ".m3u8" in url or item.get("quality") == "LBRY":
                    continue
                candidates.append(item)
            if not candidates:
                raise RuntimeError("Aucun MP4 combiné trouvé")
            candidates.sort(key=lambda item: quality_height(item.get("quality")), reverse=True)
            preferred = next(
                (item for item in candidates if quality_height(item.get("quality")) <= 720),
                candidates[-1],
            )
            payload = {
                "title": data.get("title"),
                "duration": data.get("duration"),
                "thumbnail": data.get("thumbnailUrl"),
                "direct_url": preferred.get("url"),
                "height": quality_height(preferred.get("quality")),
                "quality": preferred.get("quality"),
            }
            PIPED_CACHE[video_id] = (time.time(), payload)
            return payload
        except Exception as exc:
            last_error = exc
    raise last_error or RuntimeError("Instances Piped indisponibles")


def socialkit_stream(url, video_id=None):
    if not SOCIALKIT_ACCESS_KEY:
        raise RuntimeError("SocialKit non configuré")
    if video_id:
        cached = SOCIALKIT_CACHE.get(video_id)
        if cached and time.time() - cached[0] < 600:
            return cached[1]
    response = requests.post(
        "https://api.socialkit.dev/youtube/download",
        headers={"Content-Type": "application/json", "x-access-key": SOCIALKIT_ACCESS_KEY},
        json={
            "url": url,
            "format": "mp4",
            "quality": "360p",
        },
        timeout=(15, 180),
    )
    if response.status_code == 401:
        raise RuntimeError("Clé SocialKit invalide")
    if response.status_code == 403:
        raise RuntimeError("Crédits SocialKit insuffisants ou accès refusé")
    if not response.ok:
        detail = response.text[:500]
        raise RuntimeError("SocialKit : " + detail)
    payload = response.json()
    data = payload.get("data") or {}
    direct_url = data.get("downloadUrl")
    if not payload.get("success") or not direct_url:
        raise RuntimeError("SocialKit n'a pas retourné de fichier vidéo")
    result = {
        "title": data.get("title"),
        "duration": data.get("durationSeconds"),
        "thumbnail": data.get("thumbnail"),
        "direct_url": direct_url,
        "height": 360,
        "quality": data.get("quality") or "360p",
    }
    if video_id:
        SOCIALKIT_CACHE[video_id] = (time.time(), result)
    return result


def ydl_options(format_selector=None):
    options = {
        "quiet": True,
        "noplaylist": True,
        "socket_timeout": 15,
        "retries": 1,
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
        key=lambda item: (item.get("height") or 0, 1 if item.get("ext") == "mp4" else 0),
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


@app.route("/api/health")
def health():
    return jsonify({
        "ok": True,
        "yt_dlp": yt_dlp.version.__version__,
        "socialkit_configured": bool(SOCIALKIT_ACCESS_KEY),
    })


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
        try:
            piped = piped_stream(video_id)
            payload = {
                "title": piped["title"],
                "duration": piped["duration"],
                "thumbnail": piped["thumbnail"],
                "formats": [{
                    "format_id": "piped",
                    "ext": "mp4",
                    "height": piped["height"],
                    "protocol": "https",
                }],
            }
            INFO_CACHE[video_id] = (time.time(), payload)
            return jsonify(payload)
        except Exception:
            pass

        if SOCIALKIT_ACCESS_KEY:
            try:
                socialkit = socialkit_stream(url, video_id)
                payload = {
                    "title": socialkit["title"],
                    "duration": socialkit["duration"],
                    "thumbnail": socialkit["thumbnail"],
                    "formats": [{
                        "format_id": "socialkit",
                        "ext": "mp4",
                        "height": socialkit["height"],
                        "protocol": "https",
                    }],
                }
                INFO_CACHE[video_id] = (time.time(), payload)
                return jsonify(payload)
            except Exception:
                pass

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


@app.route("/api/yt-download")
def yt_download():
    url = request.args.get("url", "")
    fmt = request.args.get("format_id")
    video_id = video_id_from_url(url)
    if not video_id:
        return jsonify({"error": "URL YouTube invalide"}), 400

    try:
        if fmt == "socialkit" or (not fmt and SOCIALKIT_ACCESS_KEY):
            try:
                socialkit = socialkit_stream(url, video_id)
                upstream = requests.get(
                    socialkit["direct_url"],
                    headers={"User-Agent": "Mozilla/5.0"},
                    stream=True,
                    timeout=(15, 120),
                )
                upstream.raise_for_status()
                return Response(
                    upstream.iter_content(chunk_size=65536),
                    headers={"Content-Type": "video/mp4"},
                )
            except Exception:
                if fmt == "socialkit":
                    raise

        if fmt == "piped" or not fmt:
            try:
                piped = piped_stream(video_id)
                upstream = requests.get(
                    piped["direct_url"],
                    headers={"User-Agent": "Mozilla/5.0"},
                    stream=True,
                    timeout=(15, 120),
                )
                upstream.raise_for_status()
                return Response(
                    upstream.iter_content(chunk_size=65536),
                    headers={"Content-Type": "video/mp4"},
                )
            except Exception:
                if fmt == "piped":
                    raise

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

        upstream = requests.get(
            direct,
            headers=target.get("http_headers") or {},
            stream=True,
            timeout=(15, 120),
        )
        upstream.raise_for_status()
        return Response(
            upstream.iter_content(chunk_size=65536),
            headers={"Content-Type": upstream.headers.get("Content-Type", "video/mp4")},
        )
    except Exception as exc:
        message = str(exc)
        if not SOCIALKIT_ACCESS_KEY and "bot" in message.lower():
            message = "YouTube bloque ce serveur. Configure la clé gratuite SocialKit dans Render (SOCIALKIT_ACCESS_KEY)."
        return jsonify({"error": message}), 500


if __name__ == "__main__":
    app.run(
        host="0.0.0.0",
        port=int(os.environ.get("PORT", "5001")),
        debug=False,
    )
