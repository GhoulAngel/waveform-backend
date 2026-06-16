"""
Waveform Backend — server.py

Endpoints:
  GET  /search?q=<query>&limit=10   → returns YouTube search results with metadata
  GET  /stream?vid=<youtube_id>     → extracts audio, streams mp3 back to client
  GET  /health                      → uptime check

Deploy to Railway:
  1. Push this folder to a GitHub repo
  2. Connect repo to Railway, set start command: python server.py
  3. Railway auto-installs requirements.txt and gives you a public HTTPS URL

The server never stores audio — it extracts on demand and streams directly.
The phone saves the mp3 permanently after receiving it.
"""

import os
import io
import json
import threading
import subprocess
import tempfile
import urllib.request
import urllib.parse
from http.server import HTTPServer, BaseHTTPRequestHandler, ThreadingHTTPServer

# ─── Config ───────────────────────────────────────────────────────────────────

PORT = int(os.environ.get("PORT", 8080))

# Optional: set this env var on Railway to restrict access to your app only
# Leave empty to allow all requests (fine for personal use)
API_KEY = os.environ.get("WAVEFORM_API_KEY", "")

# YouTube Data API v3 key — free, 10,000 units/day, more than enough for personal use
# Get one at: https://console.cloud.google.com → Enable YouTube Data API v3
# Set as env var on Railway: YOUTUBE_API_KEY=your_key_here
YT_API_KEY = os.environ.get("YOUTUBE_API_KEY", "")


# ─── YouTube Search ───────────────────────────────────────────────────────────

def search_youtube(query, limit=12):
    """
    Search YouTube via the Data API v3.
    Returns a list of video dicts with id, title, channel, thumbnail, duration.

    Falls back to yt-dlp search if no API key is set (slower but keyless).
    """
    if YT_API_KEY:
        return _search_via_api(query, limit)
    else:
        return _search_via_ytdlp(query, limit)


def _search_via_api(query, limit):
    """Fast path — YouTube Data API v3, instant results."""
    params = urllib.parse.urlencode({
        "part": "snippet",
        "q": query,
        "type": "video",
        "maxResults": limit,
        "videoCategoryId": "10",  # Music category
        "key": YT_API_KEY,
    })
    url = f"https://www.googleapis.com/youtube/v3/search?{params}"

    with urllib.request.urlopen(url, timeout=10) as resp:
        data = json.loads(resp.read())

    video_ids = [item["id"]["videoId"] for item in data.get("items", [])]

    # Fetch durations in one batch call
    durations = _fetch_durations(video_ids)

    results = []
    for item in data.get("items", []):
        vid = item["id"]["videoId"]
        snippet = item["snippet"]
        results.append({
            "id": vid,
            "title": snippet["title"],
            "channel": snippet["channelTitle"],
            "thumbnail": _best_thumbnail(snippet.get("thumbnails", {})),
            "duration": durations.get(vid, ""),
            "url": f"https://youtube.com/watch?v={vid}",
        })

    return results


def _fetch_durations(video_ids):
    """Batch-fetch video durations from the videos endpoint."""
    if not video_ids:
        return {}
    params = urllib.parse.urlencode({
        "part": "contentDetails",
        "id": ",".join(video_ids),
        "key": YT_API_KEY,
    })
    url = f"https://www.googleapis.com/youtube/v3/videos?{params}"
    try:
        with urllib.request.urlopen(url, timeout=10) as resp:
            data = json.loads(resp.read())
        durations = {}
        for item in data.get("items", []):
            durations[item["id"]] = _parse_iso_duration(item["contentDetails"]["duration"])
        return durations
    except Exception:
        return {}


def _parse_iso_duration(iso):
    """Convert PT4M32S → '4:32'"""
    import re
    match = re.match(r"PT(?:(\d+)H)?(?:(\d+)M)?(?:(\d+)S)?", iso)
    if not match:
        return ""
    h, m, s = (int(x or 0) for x in match.groups())
    if h:
        return f"{h}:{m:02d}:{s:02d}"
    return f"{m}:{s:02d}"


def _best_thumbnail(thumbnails):
    """Pick highest quality available thumbnail."""
    for key in ("maxres", "standard", "high", "medium", "default"):
        if key in thumbnails:
            return thumbnails[key]["url"]
    return ""


def _search_via_ytdlp(query, limit):
    """
    Fallback: use yt-dlp to search YouTube without an API key.
    Slower (~2-3s) but requires no credentials.
    """
    cmd = [
        "yt-dlp",
        f"ytsearch{limit}:{query}",
        "--print", "%(id)s\t%(title)s\t%(uploader)s\t%(thumbnail)s\t%(duration_string)s",
        "--no-playlist",
        "--no-download",
        "--quiet",
    ]
    result = subprocess.run(cmd, capture_output=True, text=True, timeout=20)
    results = []
    for line in result.stdout.strip().splitlines():
        parts = line.split("\t")
        if len(parts) < 5:
            continue
        vid, title, channel, thumbnail, duration = parts[:5]
        results.append({
            "id": vid,
            "title": title,
            "channel": channel,
            "thumbnail": thumbnail,
            "duration": duration,
            "url": f"https://youtube.com/watch?v={vid}",
        })
    return results


# ─── Audio Extraction ─────────────────────────────────────────────────────────

def extract_audio_to_bytes(youtube_id):
    """
    Run yt-dlp on a specific video ID.
    Extracts audio, converts to mp3 (192kbps), returns raw bytes.
    Entire operation happens in a temp dir that gets cleaned up automatically.
    """
    with tempfile.TemporaryDirectory() as tmpdir:
        out_template = os.path.join(tmpdir, "audio.%(ext)s")
        cmd = [
            "yt-dlp",
            f"https://youtube.com/watch?v={youtube_id}",
            "--extract-audio",
            "--audio-format", "mp3",
            "--audio-quality", "192K",
            "--output", out_template,
            "--no-playlist",
            "--quiet",
            # Embed thumbnail as album art in the mp3
            "--embed-thumbnail",
            # Embed title/artist metadata
            "--embed-metadata",
            # Use the fastest available downloader
            "--concurrent-fragments", "4",
        ]
        subprocess.run(cmd, check=True, timeout=120)

        mp3_path = os.path.join(tmpdir, "audio.mp3")
        if not os.path.exists(mp3_path):
            # yt-dlp sometimes uses .mp3 directly, sometimes intermediate
            for f in os.listdir(tmpdir):
                if f.endswith(".mp3"):
                    mp3_path = os.path.join(tmpdir, f)
                    break

        with open(mp3_path, "rb") as f:
            return f.read()


# ─── HTTP Handler ─────────────────────────────────────────────────────────────

class WaveformHandler(BaseHTTPRequestHandler):

    def log_message(self, format, *args):
        print(f"[{self.address_string()}] {format % args}")

    def send_json(self, data, status=200):
        body = json.dumps(data).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Access-Control-Allow-Origin", "*")
        self.end_headers()
        self.wfile.write(body)

    def send_error_json(self, message, status=400):
        self.send_json({"error": message}, status)

    def check_auth(self):
        if not API_KEY:
            return True
        return self.headers.get("X-API-Key") == API_KEY

    def do_OPTIONS(self):
        self.send_response(204)
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Headers", "X-API-Key")
        self.end_headers()

    def do_GET(self):
        if not self.check_auth():
            self.send_error_json("Unauthorized", 401)
            return

        parsed = urllib.parse.urlparse(self.path)
        params = dict(urllib.parse.parse_qsl(parsed.query))
        path = parsed.path

        if path == "/health":
            self.send_json({"status": "ok"})

        elif path == "/search":
            query = params.get("q", "").strip()
            if not query:
                self.send_error_json("Missing query parameter: q")
                return
            limit = min(int(params.get("limit", 12)), 25)
            try:
                results = search_youtube(query, limit)
                self.send_json({"results": results})
            except Exception as e:
                self.send_error_json(f"Search failed: {str(e)}", 500)

        elif path == "/stream":
            vid = params.get("vid", "").strip()
            if not vid or len(vid) != 11:
                self.send_error_json("Missing or invalid YouTube video ID")
                return
            try:
                mp3_bytes = extract_audio_to_bytes(vid)
                self.send_response(200)
                self.send_header("Content-Type", "audio/mpeg")
                self.send_header("Content-Length", str(len(mp3_bytes)))
                self.send_header("Access-Control-Allow-Origin", "*")
                self.end_headers()
                self.wfile.write(mp3_bytes)
            except subprocess.TimeoutExpired:
                self.send_error_json("Extraction timed out", 504)
            except subprocess.CalledProcessError as e:
                self.send_error_json(f"Extraction failed: {str(e)}", 500)
            except Exception as e:
                self.send_error_json(f"Unexpected error: {str(e)}", 500)

        else:
            self.send_error_json("Not found", 404)


# ─── Entry point ──────────────────────────────────────────────────────────────

if __name__ == "__main__":
    server = ThreadingHTTPServer(("0.0.0.0", PORT), WaveformHandler)
    server.allow_reuse_address = True
    print(f"Waveform backend running on port {PORT} (threaded)")
    print(f"API key protection: {'enabled' if API_KEY else 'disabled (set WAVEFORM_API_KEY to enable)'}")
    print(f"YouTube API: {'Data API v3' if YT_API_KEY else 'yt-dlp fallback (set YOUTUBE_API_KEY for faster search)'}")
    server.serve_forever()
