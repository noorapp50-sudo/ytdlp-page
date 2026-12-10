#!/usr/bin/env python3
"""Container bootstrap: pip deps, app files, yt-dlp binary, deno, then gunicorn."""
import os
import shutil
import subprocess
import sys
import time
import urllib.request
import zipfile

REPO = "noorapp50-sudo/ytdlp-page"
API = "https://api.github.com/repos/" + REPO + "/contents/"
APP_DIR = "/app"
YTDLP = "/opt/yt-dlp/yt-dlp"
DENO = "/opt/deno/deno"


def fetch_repo_file(name, path, tries=5):
    """Fetch a file from the repo through the GitHub contents API (no CDN cache)."""
    import base64 as _b64
    import json as _json
    for i in range(tries):
        try:
            req = urllib.request.Request(API + name,
                                         headers={"User-Agent": "curl/8.5",
                                                  "Accept": "application/vnd.github+json"})
            with urllib.request.urlopen(req, timeout=60) as r:
                meta = _json.load(r)
            data = _b64.b64decode(meta["content"])
            if len(data) > 500:
                with open(path, "wb") as fh:
                    fh.write(data)
                return path
        except Exception as exc:
            print("repo fetch failed:", name, exc, flush=True)
        time.sleep(2 + i * 3)
    # fall back to the raw endpoint
    dl("https://raw.githubusercontent.com/" + REPO + "/main/" + name + "?v=" +
       str(int(time.time())), path)
    return path


def dl(url, path, tries=5):
    for i in range(tries):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "curl/8.5"})
            with urllib.request.urlopen(req, timeout=180) as r, open(path, "wb") as f:
                shutil.copyfileobj(r, f)
            if os.path.getsize(path) > 1000:
                return path
        except Exception as exc:
            print("download failed:", url, exc, flush=True)
        time.sleep(2 + i * 3)
    raise SystemExit("download failed: " + url)


def main():
    os.makedirs(APP_DIR, exist_ok=True)
    for name in ("app.py", "index.html"):
        fetch_repo_file(name, os.path.join(APP_DIR, name))
    print("app files ok", flush=True)

    subprocess.run([sys.executable, "-m", "pip", "install", "-q", "--no-cache-dir",
                    "flask", "imageio-ffmpeg", "gunicorn"], check=True)
    print("pip ok", flush=True)

    if not os.path.exists(YTDLP):
        os.makedirs("/opt/yt-dlp", exist_ok=True)
        dl("https://github.com/yt-dlp/yt-dlp/releases/latest/download/yt-dlp_linux", YTDLP)
        os.chmod(YTDLP, 0o755)
    print("yt-dlp:", subprocess.run([YTDLP, "--version"], capture_output=True,
                                    text=True).stdout.strip(), flush=True)

    if not os.path.exists(DENO):
        os.makedirs("/opt/deno", exist_ok=True)
        z = "/tmp/deno.zip"
        dl("https://github.com/denoland/deno/releases/latest/download/"
           "deno-x86_64-unknown-linux-gnu.zip", z)
        with zipfile.ZipFile(z) as zf:
            zf.extractall("/opt/deno")
        os.chmod(DENO, 0o755)
    print("deno:", subprocess.run([DENO, "--version"], capture_output=True,
                                  text=True).stdout.splitlines()[:1], flush=True)

    env = dict(os.environ)
    env["YTDLP_BIN"] = YTDLP
    env["DENO_BIN"] = DENO
    try:
        import imageio_ffmpeg
        env["FFMPEG_BIN"] = imageio_ffmpeg.get_ffmpeg_exe()
    except Exception as exc:
        print("ffmpeg lookup failed:", exc, flush=True)
    port = env.get("PORT", "8080")
    cmd = ["gunicorn", "-b", "0.0.0.0:" + port, "-w", "1", "--threads", "16",
           "-t", "900", "--chdir", APP_DIR, "app:app"]
    print("starting:", " ".join(cmd), flush=True)
    os.execvpe(cmd[0], cmd, env)


main()
