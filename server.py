from flask import Flask, request, jsonify, Response
from flask_cors import CORS
import os
import yt_dlp
import requests

app = Flask(__name__)
CORS(app)

@app.route("/api/yt-info")
def yt_info():
    url = request.args.get("url")
    if not url:
        return jsonify({"error": "missing url"}), 400
    try:
        with yt_dlp.YoutubeDL({"quiet": True, "noplaylist": True}) as ydl:
            info = ydl.extract_info(url, download=False)
        formats = []
        for f in info.get("formats", []):
            if f.get("vcodec") != "none" and f.get("acodec") != "none":
                formats.append({
                    "format_id": f.get("format_id"),
                    "ext": f.get("ext"),
                    "width": f.get("width"),
                    "height": f.get("height"),
                    "filesize": f.get("filesize"),
                    "url": f.get("url"),
                })
        return jsonify({"title": info.get("title"), "duration": info.get("duration"), "formats": formats})
    except Exception as e:
        return jsonify({"error": str(e)}), 500

@app.route("/api/yt-download")
def yt_download():
    url = request.args.get("url")
    fmt = request.args.get("format_id")
    if not url:
        return jsonify({"error": "missing url"}), 400
    try:
        direct = None
        with yt_dlp.YoutubeDL({"quiet": True, "format": fmt or "bestvideo+bestaudio/best", "noplaylist": True}) as ydl:
            info = ydl.extract_info(url, download=False)
            target = None
            if fmt:
                for f in info.get("formats", []):
                    if f.get("format_id") == fmt:
                        target = f
                        break
            else:
                target = info
            direct = (target or {}).get("url") or info.get("url")
        if not direct:
            return jsonify({"error": "no direct url"}), 500
        r = requests.get(direct, stream=True, timeout=120)
        r.raise_for_status()
        headers = {"Content-Type": r.headers.get("Content-Type", "video/mp4")}
        return Response(r.iter_content(chunk_size=8192), headers=headers)
    except Exception as e:
        return jsonify({"error": str(e)}), 500

if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", "5001")), debug=False)
