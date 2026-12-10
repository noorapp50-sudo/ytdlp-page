#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Small phone-first YouTube / video downloader.

Front: one HTML page. Back: yt-dlp subprocess jobs + a download endpoint.
"""
import base64
import json
import os
import re
import shutil
import subprocess
import threading
import time
import uuid
import zipfile

from flask import Flask, abort, jsonify, request, send_file

YTDLP = os.environ.get("YTDLP_BIN", "/opt/yt-dlp/yt-dlp")
DENO = os.environ.get("DENO_BIN", "/opt/deno/deno")
FFMPEG = os.environ.get("FFMPEG_BIN", "")
ROOT = os.environ.get("DL_ROOT", "/tmp/dl")
MAX_ITEMS = int(os.environ.get("MAX_ITEMS", "100"))
JOB_TTL = int(os.environ.get("JOB_TTL", "7200"))

os.makedirs(ROOT, exist_ok=True)
COOKIES = os.path.join(ROOT, "_cookies.txt")
if os.environ.get("COOKIES_B64"):
    try:
        with open(COOKIES, "wb") as fh:
            fh.write(base64.b64decode(os.environ["COOKIES_B64"]))
    except Exception:
        pass
HAS_COOKIES = os.path.exists(COOKIES) and os.path.getsize(COOKIES) > 100

app = Flask(__name__)
JOBS = {}
LOCK = threading.Lock()

ERR_MAP = [
    ("Sign in to confirm", "يوتيوب رفض الطلب (تحقق تسجيل الدخول). جرّب تاني بعد شوية."),
    ("confirm you", "يوتيوب رفض الطلب (تحقق تسجيل الدخول). جرّب تاني بعد شوية."),
    ("Private video", "الفيديو ده خاص (Private)."),
    ("members-only", "الفيديو لأعضاء القناة بس."),
    ("age-restricted", "الفيديو مقيّد بالعمر، مش هيقدر يتحمل."),
    ("confirm your age", "الفيديو مقيّد بالعمر، مش هيقدر يتحمل."),
    ("Failed to parse", "اللينك مش صحيح. اتأكد إنه لينك فيديو كامل."),
    ("invalid character", "اللينك فيه حروف غريبة. اتأكد إنك لصقت اللينك صح."),
    ("Video unavailable", "الفيديو مش متاح أو اتحذف."),
    ("video is unavailable", "الفيديو مش متاح أو اتحذف."),
    ("not available", "الفيديو مش متاح."),
    ("Unsupported URL", "اللينك ده مش مدعوم."),
    ("is not a valid URL", "اللينك مش صحيح."),
    ("No video formats found", "مفيش صيغ متاحة للفيديو ده."),
    ("HTTP Error 404", "الصفحة مش موجودة (404)."),
]


def human_err(text):
    low = text or ""
    for needle, msg in ERR_MAP:
        if needle.lower() in low.lower():
            return msg
    tail = [ln for ln in low.strip().splitlines() if ln.strip()]
    last = tail[-1] if tail else ""
    last = re.sub(r"^ERROR:\s*", "", last)
    last = re.sub(r"\[[a-z:]+\]\s*", "", last)
    return last[:220] or "حصل خطأ غير معروف."


def base_cmd(args, cookies=True):
    cmd = [YTDLP, "--ignore-config", "--no-color", "--no-warnings"]
    if os.path.exists(DENO):
        cmd += ["--js-runtimes", "deno:" + DENO]
    if FFMPEG and os.path.exists(FFMPEG):
        cmd += ["--ffmpeg-location", FFMPEG]
    if cookies and HAS_COOKIES:
        cmd += ["--cookies", COOKIES]
    return cmd + args


def run_json(args, timeout=180):
    proc = subprocess.run(base_cmd(["-J", "--no-progress"] + args),
                          capture_output=True, text=True, timeout=timeout)
    if proc.returncode != 0:
        raise RuntimeError(human_err(proc.stderr))
    try:
        return json.loads(proc.stdout)
    except Exception:
        raise RuntimeError("مش قادر أقرأ بيانات الفيديو.")


def clean_url(raw):
    u = (raw or "").strip()
    if not u:
        raise RuntimeError("اكتب لينك الأول.")
    if not re.match(r"^https?://", u, re.I):
        u = "https://" + u
    return u


def fmt_size(n):
    if not n:
        return ""
    n = float(n)
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1024 or unit == "GB":
            return ("%.0f %s" % (n, unit)) if unit in ("B", "KB") else ("%.1f %s" % (n, unit))
        n /= 1024.0


def fmt_speed(v):
    try:
        b = float(v)
    except Exception:
        return ""
    if not b or b <= 0:
        return ""
    return fmt_size(b) + "/s"


def fmt_eta(v):
    v = (v or "").strip()
    return "" if v in ("", "NA", "None") else v


def video_qualities(info):
    out = {}
    audio_best = 0
    for f in info.get("formats") or []:
        if f.get("vcodec") in (None, "none"):
            size = f.get("filesize") or f.get("filesize_approx") or 0
            audio_best = max(audio_best, size)
            continue
        h = f.get("height")
        if not h:
            continue
        size = f.get("filesize") or f.get("filesize_approx") or 0
        fps = f.get("fps") or 0
        cur = out.get(h)
        if cur is None or size > cur["size"]:
            out[h] = {"height": h, "size": size, "fps": fps, "ext": f.get("ext")}
    quals = sorted(out.values(), key=lambda x: -x["height"])
    for q in quals:
        total = (q["size"] or 0) + (audio_best or 0)
        q["label"] = "%dp" % q["height"]
        q["approx"] = fmt_size(total)
    return quals


@app.get("/healthz")
def healthz():
    return jsonify(ok=True, cookies=HAS_COOKIES, ytdlp=os.path.exists(YTDLP))


@app.post("/api/info")
def api_info():
    data = request.get_json(silent=True) or {}
    try:
        url = clean_url(data.get("url"))
        info = run_json(["--flat-playlist", "--playlist-end", str(MAX_ITEMS), url])
    except RuntimeError as exc:
        return jsonify(error=str(exc)), 400
    except subprocess.TimeoutExpired:
        return jsonify(error="التحليل خد وقت طويل. جرّب تاني."), 504
    except Exception as exc:  # noqa
        return jsonify(error=human_err(str(exc))), 400

    if info.get("_type") == "playlist":
        entries = info.get("entries") or []
        thumb = ""
        for e in entries[:1]:
            for t in (e.get("thumbnails") or [])[-1:]:
                if t.get("url"):
                    thumb = t["url"]
        return jsonify({
            "kind": "playlist",
            "title": info.get("title") or "قائمة تشغيل",
            "uploader": info.get("uploader") or info.get("channel") or "",
            "count": len(entries),
            "capped": len(entries) >= MAX_ITEMS,
            "max": MAX_ITEMS,
            "url": url,
            "thumbnail": thumb,
            "items": [(e.get("title") or "")[:90] for e in entries[:8]],
            "qualities": [{"height": h, "label": "%dp" % h, "approx": ""}
                          for h in (2160, 1440, 1080, 720, 480, 360)],
        })

    title = info.get("title") or "فيديو"
    payload = {
        "kind": "video",
        "title": title,
        "uploader": info.get("uploader") or info.get("channel") or "",
        "duration": info.get("duration") or 0,
        "thumbnail": info.get("thumbnail") or "",
        "url": url,
        "webpage_url": info.get("webpage_url") or url,
        "qualities": video_qualities(info),
    }
    if not payload["qualities"]:
        payload["qualities"] = [{"height": 0, "label": "أفضل جودة", "approx": "", "size": 0}]

    if "list=" in url:
        pl_url = url.split("&list=")[0] + "&list=" + url.split("&list=")[1].split("&")[0]
        try:
            pl = run_json(["--flat-playlist", "--yes-playlist",
                           "--playlist-end", str(MAX_ITEMS), pl_url], timeout=90)
            if pl.get("_type") == "playlist" and pl.get("entries"):
                payload["playlist"] = {"url": pl_url,
                                       "count": len(pl["entries"]),
                                       "title": pl.get("title") or ""}
        except Exception:
            pass
    return jsonify(payload)


@app.post("/api/playlist")
def api_playlist():
    data = request.get_json(silent=True) or {}
    try:
        url = clean_url(data.get("url"))
        info = run_json(["--flat-playlist", "--playlist-end", str(MAX_ITEMS), url])
    except RuntimeError as exc:
        return jsonify(error=str(exc)), 400
    except Exception as exc:  # noqa
        return jsonify(error=human_err(str(exc))), 400
    if info.get("_type") != "playlist":
        return jsonify(error="اللينك ده مش قائمة تشغيل."), 400
    entries = info.get("entries") or []
    return jsonify({
        "kind": "playlist",
        "title": info.get("title") or "قائمة",
        "count": len(entries),
        "capped": len(entries) >= MAX_ITEMS,
        "max": MAX_ITEMS,
        "url": url,
        "items": [{"title": (e.get("title") or "")[:90]} for e in entries[:12]],
        "qualities": [{"height": h, "label": "%dp" % h, "approx": ""}
                      for h in (2160, 1440, 1080, 720, 480, 360)],
    })


def job_update(jid, **kw):
    with LOCK:
        if jid in JOBS:
            JOBS[jid].update(kw)


def run_job(jid, workdir, url, kind, height, afmt):
    job_update(jid, status="running")
    is_pl = kind.startswith("playlist")
    is_audio = kind in ("audio", "playlist_audio")
    outtmpl = ("%(playlist_index)03d - %(title).90B.%(ext)s" if is_pl
               else "%(title).120B.%(ext)s")
    args = ["--newline", "--no-part", "--no-mtime",
            "--progress-template",
            "PROG|%(progress.downloaded_bytes)s|%(progress.total_bytes)s|"
            "%(progress.total_bytes_estimate)s|%(progress.speed)s|%(progress.eta)s|"
            "%(progress.status)s",
            "-o", os.path.join(workdir, outtmpl)]
    if is_pl:
        args += ["--yes-playlist", "--playlist-end", str(MAX_ITEMS), "--ignore-errors"]
    else:
        args += ["--no-playlist"]
    if is_audio:
        args += ["-f", "bestaudio/b", "-x", "--audio-format", afmt,
                 "--audio-quality", "0"]
    else:
        if height and int(height) > 0:
            h = int(height)
            args += ["-f", "bv*[ext=mp4][vcodec^=avc1][height<=%d]+ba[ext=m4a]/"
                     "bv*[ext=mp4][height<=%d]+ba[ext=m4a]/"
                     "bv*[height<=%d]+ba/b[height<=%d]/b" % (h, h, h, h)]
        else:
            args += ["-f", "bv*[ext=mp4][vcodec^=avc1]+ba[ext=m4a]/"
                     "bv*[ext=mp4]+ba[ext=m4a]/bv*+ba/b"]
        args += ["--merge-output-format", "mp4/mkv"]
    args.append(url)

    cmd = base_cmd(args)
    item = ""
    try:
        proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                text=True, bufsize=1)
        for line in proc.stdout:
            line = line.rstrip("\n")
            if line.startswith("PROG|"):
                parts = line.split("|")
                try:
                    got = float(parts[1] or 0)
                    total = float(parts[2] or 0) or float(parts[3] or 0)
                    pct = int(got * 100 / total) if total else 0
                    if parts[6] == "finished":
                        pct = 100
                    job_update(jid, pct=min(pct, 100), speed=fmt_speed(parts[4]),
                               eta=fmt_eta(parts[5]), item=item)
                except Exception:
                    pass
            else:
                m = re.search(r"Downloading item (\d+) of (\d+)", line)
                if m:
                    item = "%s/%s" % (m.group(1), m.group(2))
                    job_update(jid, item=item, pct=0, speed="", eta="")
                elif line.startswith("ERROR:"):
                    job_update(jid, error=human_err(line))
        proc.wait()
        files = [os.path.join(workdir, f) for f in sorted(os.listdir(workdir))
                 if not f.endswith((".part", ".ytdl", ".tmp")) and
                 os.path.isfile(os.path.join(workdir, f))]
        files = [f for f in files if os.path.getsize(f) > 1024]
        if not files:
            job_update(jid, status="error",
                       error=JOBS[jid].get("error") or "مفيش ملف اتنزل. جرّب لينك تاني.")
            return
        if len(files) == 1:
            path, name = files[0], os.path.basename(files[0])
        else:
            base = (JOBS[jid].get("title") or "playlist").strip()[:60] or "playlist"
            name = re.sub(r"[^\w\u0600-\u06FF .-]+", "_", base) + ".zip"
            path = os.path.join(workdir, name)
            with zipfile.ZipFile(path, "w", zipfile.ZIP_STORED, allowZip64=True) as zf:
                for f in files:
                    zf.write(f, arcname=os.path.basename(f))
            for f in files:
                try:
                    os.remove(f)
                except OSError:
                    pass
        job_update(jid, status="done", pct=100, file=path, name=name,
                   size=os.path.getsize(path), size_h=fmt_size(os.path.getsize(path)),
                   speed="", eta="")
    except Exception as exc:  # noqa
        job_update(jid, status="error", error=human_err(str(exc)))


@app.post("/api/job")
def api_job():
    data = request.get_json(silent=True) or {}
    try:
        url = clean_url(data.get("url"))
    except RuntimeError as exc:
        return jsonify(error=str(exc)), 400
    kind = data.get("kind") or "video"
    if kind not in ("video", "audio", "playlist", "playlist_audio"):
        kind = "video"
    height = data.get("height") or 0
    afmt = data.get("afmt") or "mp3"
    if afmt not in ("mp3", "m4a"):
        afmt = "mp3"
    jid = uuid.uuid4().hex[:12]
    workdir = os.path.join(ROOT, jid)
    os.makedirs(workdir, exist_ok=True)
    with LOCK:
        JOBS[jid] = {"id": jid, "status": "queued", "pct": 0, "speed": "", "eta": "",
                     "item": "", "title": data.get("title") or "", "error": "",
                     "file": None, "name": "", "size": 0, "size_h": "",
                     "created": time.time(), "kind": kind}
    threading.Thread(target=run_job, args=(jid, workdir, url, kind, height, afmt),
                     daemon=True).start()
    return jsonify(id=jid)


@app.get("/api/job/<jid>")
def api_job_status(jid):
    job = JOBS.get(jid)
    if not job:
        return jsonify(error="الجلسة دي مش موجودة (السيرفر اترست?). ابدأ تاني."), 404
    return jsonify({k: v for k, v in job.items() if k != "file"})


@app.get("/api/file/<jid>")
def api_file(jid):
    job = JOBS.get(jid)
    if not job or not job.get("file") or not os.path.exists(job["file"]):
        abort(404)
    return send_file(job["file"], as_attachment=True, download_name=job["name"],
                     conditional=True, max_age=0)


def janitor():
    while True:
        time.sleep(600)
        now = time.time()
        for jid in list(JOBS):
            job = JOBS.get(jid)
            if job and now - job["created"] > JOB_TTL and job["status"] in ("done", "error"):
                shutil.rmtree(os.path.join(ROOT, jid), ignore_errors=True)
                with LOCK:
                    JOBS.pop(jid, None)


threading.Thread(target=janitor, daemon=True).start()


@app.get("/")
def index():
    return PAGE


PAGE = open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "index.html"),
            encoding="utf-8").read()

if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", "8080")), threaded=True)
