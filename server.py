from flask import Flask, request, jsonify, Response, send_file, after_this_request
from flask_cors import CORS
from werkzeug.utils import secure_filename
from urllib.parse import quote, urljoin, urlparse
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
PRUNA_RESULT_CACHE = {}
SOCIALKIT_ACCESS_KEY = os.environ.get("SOCIALKIT_ACCESS_KEY", "").strip()

# Pruna P-API — la clé reste exclusivement côté serveur.
PRUNA_API_BASE = os.environ.get("PRUNA_API_BASE", "https://api.pruna.ai").rstrip("/")
PRUNA_API_KEY = os.environ.get("PRUNA_API_KEY", "").strip()
PRUNA_MAX_UPLOAD_MB = max(1, int(os.environ.get("PRUNA_MAX_UPLOAD_MB", "25")))
PRUNA_RATE_LIMIT = max(1, int(os.environ.get("PRUNA_RATE_LIMIT", "30")))
PRUNA_RATE_WINDOW = 60
PRUNA_RATE_BUCKET = {}
app.config["MAX_CONTENT_LENGTH"] = PRUNA_MAX_UPLOAD_MB * 1024 * 1024

PRUNA_PREDICTION_RE = re.compile(r"^[A-Za-z0-9_-]{1,128}$")
PRUNA_ASPECT_RATIOS = {"16:9", "9:16", "4:3", "3:4", "3:2", "2:3", "1:1"}
PRUNA_EXT_TYPES = {
    "jpg": "image/jpeg",
    "jpeg": "image/jpeg",
    "png": "image/png",
    "webp": "image/webp",
    "flac": "audio/flac",
    "mp3": "audio/mpeg",
    "wav": "audio/wav",
}
PRUNA_MODEL_FIELDS = {
    "p-video": {
        "prompt", "image", "audio", "duration", "resolution", "fps", "aspect_ratio",
        "seed", "draft", "save_audio", "last_frame_image", "prompt_upsampling",
        "enable_copyright_filter",
    },
    "p-video-2": {
        "prompt", "image", "audio", "duration", "resolution", "fps", "aspect_ratio",
        "seed", "draft", "save_audio", "last_frame_image", "prompt_upsampling",
        "enable_copyright_filter",
    },
    "p-video-2-pro": {
        "prompt", "image", "last_frame_image", "duration", "resolution", "mode",
        "aspect_ratio", "seed", "prompt_upsampler", "enable_copyright_filter",
    },
    "p-image": {
        "prompt", "aspect_ratio", "width", "height", "lora_weights", "lora_scale",
        "prompt_upsampling", "seed", "enable_copyright_filter",
    },
    "p-image-2": {
        "prompt", "images", "style_image", "mask_image", "precision", "mode",
        "aspect_ratio", "megapixels", "width", "height", "seed", "creativity",
        "output_format", "output_quality", "background", "prompt_upsampling",
        "enable_copyright_filter",
    },
}
PRUNA_MODEL_LIMITS = {
    "p-video": {
        "duration": (1, 20),
        "resolutions": {"720p", "1080p"},
        "fps": {24, 48},
    },
    "p-video-2": {
        "duration": (1, 20),
        "resolutions": {"720p", "1080p"},
        "fps": {24, 48},
    },
    "p-video-2-pro": {
        "duration": (5, 15),
        "resolutions": {"480p", "768p", "1080p", "2k", "4k"},
        "modes": {"speed", "quality", "cost"},
        "upsamplers": {"off", "turbo", "max"},
    },
    "p-image": {},
    "p-image-2": {
        "modes": {"quality", "speed", "cost", "max"},
        "megapixels": {0.25, 0.5, 1, 2, 4, 8},
        "formats": {"jpg", "png", "webp", "svg"},
        "backgrounds": {"auto", "transparent"},
        "precisions": {"balanced", "high"},
    },
}


class PrunaError(Exception):
    def __init__(self, message, status=500, payload=None):
        super().__init__(message)
        self.message = message
        self.status = status
        self.payload = payload


def pruna_rate_limited():
    now = time.time()
    client = request.headers.get("X-Forwarded-For", request.remote_addr or "unknown")
    client = client.split(",", 1)[0].strip()
    hits = [stamp for stamp in PRUNA_RATE_BUCKET.get(client, []) if now - stamp < PRUNA_RATE_WINDOW]
    if len(hits) >= PRUNA_RATE_LIMIT:
        PRUNA_RATE_BUCKET[client] = hits
        return True
    hits.append(now)
    PRUNA_RATE_BUCKET[client] = hits
    return False


def pruna_response_error(response):
    try:
        payload = response.json()
    except Exception:
        payload = {}
    if not isinstance(payload, dict):
        payload = {}
    message = payload.get("error") or payload.get("message") or payload.get("detail")
    if not message:
        message = response.text[:500] or "Pruna a refusé cette requête."
    if not isinstance(message, str):
        message = str(message)
    if response.status_code == 401:
        message = "Clé Pruna invalide. Vérifie PRUNA_API_KEY dans Render."
    elif response.status_code == 402:
        message = "Crédits Pruna insuffisants. Ajoute un moyen de paiement dans ton compte Pruna."
    elif response.status_code == 403:
        message = "Accès refusé par Pruna. Vérifie les autorisations de la clé API."
    elif response.status_code == 429:
        message = "Trop de requêtes Pruna. Attends quelques secondes avant de réessayer."
    return PrunaError(message, response.status_code, payload)


def pruna_request(method, path, **kwargs):
    if not PRUNA_API_KEY:
        raise PrunaError(
            "La clé PRUNA_API_KEY n'est pas configurée dans Render. Ajoute-la dans Environment puis redéploie.",
            503,
        )
    headers = dict(kwargs.pop("headers", {}) or {})
    headers["apikey"] = PRUNA_API_KEY
    headers.setdefault("User-Agent", "studio-doublage/1.0")
    try:
        response = requests.request(
            method,
            PRUNA_API_BASE + path,
            headers=headers,
            timeout=(15, 120),
            **kwargs,
        )
    except requests.RequestException:
        raise PrunaError("Impossible de joindre Pruna. Réessaie dans un instant.", 502)
    if not response.ok:
        raise pruna_response_error(response)
    return response


def is_pruna_file_url(value):
    if not isinstance(value, str):
        return False
    base = urlparse(PRUNA_API_BASE)
    candidate = urlparse(value)
    return (
        candidate.scheme == base.scheme
        and candidate.netloc == base.netloc
        and candidate.path.startswith("/v1/files/")
    )


def clean_pruna_input(model, raw):
    if not isinstance(raw, dict):
        raise PrunaError("Le champ input doit être un objet JSON.", 400)
    prompt = raw.get("prompt")
    if not isinstance(prompt, str) or not prompt.strip():
        raise PrunaError("Décris ton idée dans le champ prompt.", 400)
    if len(prompt.strip()) > 4000:
        raise PrunaError("Le prompt est trop long (4000 caractères maximum).", 400)

    allowed = PRUNA_MODEL_FIELDS[model]
    clean = {"prompt": prompt.strip()}
    url_fields = {"image", "audio", "last_frame_image", "style_image", "mask_image"}
    bool_fields = {
        "draft", "save_audio", "prompt_upsampling", "enable_copyright_filter",
    }
    int_fields = {"duration", "fps", "seed", "width", "height", "output_quality"}
    float_fields = {"lora_scale", "megapixels", "creativity"}

    for key, value in raw.items():
        if key not in allowed or key == "prompt" or value is None or value == "":
            continue
        if key == "images":
            if not isinstance(value, list) or not 1 <= len(value) <= 10:
                raise PrunaError("images doit contenir entre 1 et 10 URLs Pruna.", 400)
            if not all(is_pruna_file_url(item) for item in value):
                raise PrunaError("Les images doivent provenir de l'upload Pruna.", 400)
        elif key in url_fields:
            if not is_pruna_file_url(value):
                raise PrunaError(f"{key} doit provenir de l'upload Pruna.", 400)
        elif key in bool_fields:
            if not isinstance(value, bool):
                raise PrunaError(f"{key} doit être true ou false.", 400)
        elif key in int_fields:
            if isinstance(value, bool):
                raise PrunaError(f"{key} doit être un nombre entier.", 400)
            try:
                value = int(value)
            except (TypeError, ValueError):
                raise PrunaError(f"{key} doit être un nombre entier.", 400)
        elif key in float_fields:
            if isinstance(value, bool):
                raise PrunaError(f"{key} doit être un nombre.", 400)
            try:
                value = float(value)
            except (TypeError, ValueError):
                raise PrunaError(f"{key} doit être un nombre.", 400)
        elif not isinstance(value, str):
            raise PrunaError(f"{key} doit être du texte.", 400)
        clean[key] = value

    limits = PRUNA_MODEL_LIMITS[model]
    if "duration" in clean:
        minimum, maximum = limits["duration"]
        if not minimum <= clean["duration"] <= maximum:
            raise PrunaError(f"duration doit être compris entre {minimum} et {maximum} secondes.", 400)
    if "resolution" in clean and clean["resolution"] not in limits["resolutions"]:
        raise PrunaError("Résolution non prise en charge par ce modèle.", 400)
    if "fps" in clean and clean["fps"] not in limits["fps"]:
        raise PrunaError("fps doit être 24 ou 48.", 400)
    if "mode" in clean and clean["mode"] not in limits["modes"]:
        raise PrunaError("Mode non pris en charge par ce modèle.", 400)
    if "prompt_upsampler" in clean and clean["prompt_upsampler"] not in limits["upsamplers"]:
        raise PrunaError("prompt_upsampler doit être off, turbo ou max.", 400)
    if "aspect_ratio" in clean:
        valid_ratios = PRUNA_ASPECT_RATIOS | ({"custom"} if model == "p-image" else set())
        if model == "p-image-2":
            valid_ratios = valid_ratios | {"custom", "match_input_image"}
        if clean["aspect_ratio"] not in valid_ratios:
            raise PrunaError("Format d'image non pris en charge.", 400)
    if "seed" in clean and not 0 <= clean["seed"] <= 2147483647:
        raise PrunaError("seed doit être compris entre 0 et 2147483647.", 400)
    if model == "p-image-2":
        if clean.get("style_image") and clean.get("images"):
            raise PrunaError("style_image ne peut pas être combiné avec images.", 400)
        if clean.get("mask_image"):
            if len(clean.get("images", [])) != 1:
                raise PrunaError("mask_image nécessite exactement une image dans images.", 400)
            clean["precision"] = "high"
        if clean.get("precision") == "high" and len(clean.get("images", [])) != 1:
            raise PrunaError("precision=high nécessite exactement une image dans images.", 400)
        if clean.get("aspect_ratio") == "match_input_image" and not (clean.get("images") or clean.get("style_image")):
            raise PrunaError("match_input_image nécessite une image source.", 400)
        if "megapixels" in clean and clean["megapixels"] not in limits["megapixels"]:
            raise PrunaError("megapixels doit être 0.25, 0.5, 1, 2, 4 ou 8.", 400)
        if "output_format" in clean and clean["output_format"] not in limits["formats"]:
            raise PrunaError("Format de sortie non pris en charge.", 400)
        if clean.get("output_format") == "svg" and (clean.get("mode") == "max" or clean.get("megapixels", 1) > 1):
            raise PrunaError("SVG n’est pas disponible avec le mode Max ou au-delà de 1 mégapixel.", 400)
        if "background" in clean and clean["background"] not in limits["backgrounds"]:
            raise PrunaError("background doit être auto ou transparent.", 400)
        if clean.get("background") == "transparent" and (clean.get("mode") == "max" or clean.get("megapixels") == 8):
            raise PrunaError("Le fond transparent n’est pas disponible en 8 MP ni avec le mode Max.", 400)
        if "precision" in clean and clean["precision"] not in limits["precisions"]:
            raise PrunaError("precision doit être balanced ou high.", 400)
        if "creativity" in clean and not 0 <= clean["creativity"] <= 1:
            raise PrunaError("creativity doit être comprise entre 0 et 1.", 400)
        if "output_quality" in clean and not 1 <= clean["output_quality"] <= 100:
            raise PrunaError("output_quality doit être comprise entre 1 et 100.", 400)
    if model == "p-image" and "lora_scale" in clean and not -1 <= clean["lora_scale"] <= 3:
        raise PrunaError("lora_scale doit être comprise entre -1 et 3.", 400)
    if model == "p-image" and clean.get("lora_weights"):
        weights = clean["lora_weights"]
        if not (weights.startswith("huggingface.co/") or weights.startswith("https://huggingface.co/")):
            raise PrunaError("lora_weights doit être une URL Hugging Face.", 400)
    if "width" in clean or "height" in clean:
        maximum = 1440 if model == "p-image" else 3584
        for dimension in ("width", "height"):
            if dimension in clean and not 256 <= clean[dimension] <= maximum:
                raise PrunaError(f"{dimension} doit être compris entre 256 et {maximum}.", 400)
            if model == "p-image" and dimension in clean and clean[dimension] % 16 != 0:
                raise PrunaError(f"{dimension} doit être un multiple de 16 pour P-Image.", 400)
        if clean.get("aspect_ratio") != "custom":
            raise PrunaError("width et height nécessitent aspect_ratio=custom.", 400)
    if model in {"p-image", "p-image-2"} and clean.get("aspect_ratio") == "custom":
        if "width" not in clean or "height" not in clean:
            raise PrunaError("Un format personnalisé nécessite width et height.", 400)
        if model == "p-image-2" and clean.get("output_format") == "svg" and clean["width"] * clean["height"] > 1101004:
            raise PrunaError("Le SVG est limité à environ 1 mégapixel.", 400)

    # Les filtres de sécurité restent activés côté serveur.
    if model in {"p-video", "p-video-2"}:
        clean["disable_safety_filter"] = False
    elif model in {"p-video-2-pro", "p-image-2"}:
        clean["enable_safety_filter"] = True
    elif model == "p-image":
        clean["disable_safety_checker"] = False
    return clean


@app.errorhandler(PrunaError)
def handle_pruna_error(error):
    payload = {"error": error.message}
    if error.payload:
        payload["details"] = error.payload
    return jsonify(payload), error.status


@app.errorhandler(413)
def handle_upload_too_large(error):
    return jsonify({"error": f"Fichier trop volumineux ({PRUNA_MAX_UPLOAD_MB} Mo maximum)."}), 413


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
        "pruna_configured": bool(PRUNA_API_KEY),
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


@app.route("/api/pruna/health")
def pruna_health():
    return jsonify({
        "ok": True,
        "configured": bool(PRUNA_API_KEY),
        "models": sorted(PRUNA_MODEL_FIELDS),
        "max_upload_mb": PRUNA_MAX_UPLOAD_MB,
    })


@app.route("/api/pruna/upload", methods=["POST"])
def pruna_upload():
    if pruna_rate_limited():
        return jsonify({"error": "Trop d'uploads. Attends une minute avant de réessayer."}), 429
    uploaded = request.files.get("file") or request.files.get("content")
    if uploaded is None:
        raise PrunaError("Aucun fichier reçu.", 400)
    filename = secure_filename(uploaded.filename or "")
    extension = filename.rsplit(".", 1)[-1].lower() if "." in filename else ""
    if extension not in PRUNA_EXT_TYPES:
        raise PrunaError("Format accepté : JPG, PNG, WebP, FLAC, MP3 ou WAV.", 400)
    uploaded.stream.seek(0, os.SEEK_END)
    size = uploaded.stream.tell()
    uploaded.stream.seek(0)
    if size <= 0:
        raise PrunaError("Le fichier est vide.", 400)
    if size > PRUNA_MAX_UPLOAD_MB * 1024 * 1024:
        raise PrunaError(f"Fichier trop volumineux ({PRUNA_MAX_UPLOAD_MB} Mo maximum).", 413)
    response = pruna_request(
        "POST",
        "/v1/files",
        files={"content": (filename, uploaded.stream, PRUNA_EXT_TYPES[extension])},
    )
    return jsonify(response.json()), response.status_code


@app.route("/api/pruna/generate", methods=["POST"])
def pruna_generate():
    if pruna_rate_limited():
        return jsonify({"error": "Trop de générations. Attends une minute avant de réessayer."}), 429
    payload = request.get_json(silent=True) or {}
    if not isinstance(payload, dict):
        raise PrunaError("Le corps de la requête doit être un objet JSON.", 400)
    model = payload.get("model")
    if model not in PRUNA_MODEL_FIELDS:
        raise PrunaError("Modèle Pruna inconnu.", 400)
    cleaned = clean_pruna_input(model, payload.get("input"))
    response = pruna_request(
        "POST",
        "/v1/predictions",
        headers={"Content-Type": "application/json", "Model": model},
        json={"input": cleaned},
    )
    return jsonify(response.json()), response.status_code


@app.route("/api/pruna/status/<prediction_id>")
def pruna_status(prediction_id):
    if not PRUNA_PREDICTION_RE.fullmatch(prediction_id or ""):
        raise PrunaError("Identifiant de génération invalide.", 400)
    response = pruna_request("GET", "/v1/predictions/status/" + quote(prediction_id))
    return jsonify(response.json()), response.status_code


@app.route("/api/pruna/result/<prediction_id>")
def pruna_result(prediction_id):
    if not PRUNA_PREDICTION_RE.fullmatch(prediction_id or ""):
        raise PrunaError("Identifiant de génération invalide.", 400)
    cached = PRUNA_RESULT_CACHE.get(prediction_id)
    if cached and time.time() - cached[0] < 600:
        generation_url = cached[1]
    else:
        status_response = pruna_request("GET", "/v1/predictions/status/" + quote(prediction_id))
        status_data = status_response.json()
        if status_data.get("status") != "succeeded":
            return jsonify(status_data), 409
        generation_url = status_data.get("generation_url")
        if not generation_url:
            raise PrunaError("Le fichier Pruna a expiré. Lance une nouvelle génération.", 410)
        if not isinstance(generation_url, str):
            raise PrunaError("URL de résultat Pruna invalide.", 502)
        if len(PRUNA_RESULT_CACHE) > 500:
            cutoff = time.time() - 600
            fresh = {key: value for key, value in PRUNA_RESULT_CACHE.items() if value[0] >= cutoff}
            PRUNA_RESULT_CACHE.clear()
            PRUNA_RESULT_CACHE.update(fresh)
        PRUNA_RESULT_CACHE[prediction_id] = (time.time(), generation_url)
    absolute_url = urljoin(PRUNA_API_BASE + "/", generation_url)
    base = urlparse(PRUNA_API_BASE)
    target = urlparse(absolute_url)
    if target.scheme != base.scheme or target.netloc != base.netloc:
        raise PrunaError("URL de résultat Pruna invalide.", 502)
    headers = {"apikey": PRUNA_API_KEY, "User-Agent": "studio-doublage/1.0"}
    range_header = request.headers.get("Range")
    if range_header:
        headers["Range"] = range_header
    try:
        upstream = requests.get(absolute_url, headers=headers, stream=True, timeout=(15, 180))
    except requests.RequestException:
        raise PrunaError("Impossible de télécharger le résultat Pruna.", 502)
    if upstream.status_code == 404:
        PRUNA_RESULT_CACHE.pop(prediction_id, None)
        upstream.close()
        raise PrunaError("Le fichier Pruna a expiré. Lance une nouvelle génération.", 410)
    if not upstream.ok:
        error = pruna_response_error(upstream)
        upstream.close()
        raise error
    content_type = upstream.headers.get("Content-Type", "application/octet-stream")
    response_headers = {
        "Content-Type": content_type,
        "Cache-Control": "private, max-age=3600",
    }
    for header in ("Content-Length", "Content-Range", "Accept-Ranges"):
        if header in upstream.headers:
            response_headers[header] = upstream.headers[header]
    if request.args.get("download") == "1":
        extension = ".mp4" if content_type.startswith("video/") else ".jpg"
        if content_type in {"image/png", "image/webp", "image/svg+xml"}:
            extension = {"image/png": ".png", "image/webp": ".webp", "image/svg+xml": ".svg"}[content_type]
        response_headers["Content-Disposition"] = f'attachment; filename="pruna-{prediction_id}{extension}"'
    return Response(
        upstream.iter_content(chunk_size=65536),
        status=upstream.status_code,
        headers=response_headers,
    )


if __name__ == "__main__":
    app.run(
        host="0.0.0.0",
        port=int(os.environ.get("PORT", "5001")),
        debug=False,
    )
