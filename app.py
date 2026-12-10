#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Phone-first video / audio / playlist downloader.

Front: one HTML page. Back: yt-dlp subprocess jobs + download endpoints.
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
from concurrent.futures import ThreadPoolExecutor

from flask import Flask, abort, jsonify, request, send_file

YTDLP = os.environ.get("YTDLP_BIN", "/opt/yt-dlp/yt-dlp")
DENO = os.environ.get("DENO_BIN", "/opt/deno/deno")
FFMPEG = os.environ.get("FFMPEG_BIN", "")
ROOT = os.environ.get("DL_ROOT", "/tmp/dl")
MAX_ITEMS = int(os.environ.get("MAX_ITEMS", "0"))          # 0 = whole playlist
JOB_TTL = int(os.environ.get("JOB_TTL", "14400"))
SIZE_WORKERS = int(os.environ.get("SIZE_WORKERS", "5"))
QUALITIES = [2160, 1440, 1080, 720, 480, 360, 240, 144]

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
SIZES = {}
LOCK = threading.Lock()
PROBE_SEM = threading.BoundedSemaphore(2)   # memory cap: 1 GB container
DL_SEM = threading.BoundedSemaphore(1)
import hashlib
import hmac
SESSION_SECRET = os.environ.get("SESSION_SECRET", "")
ENROLL_HASH = os.environ.get("ENROLL_HASH", "")     # sha256 of a one-time token
ENROLL_EXP = float(os.environ.get("ENROLL_EXP", "0") or 0)
ENROLL_USED = set()
FAILS = {}
LOCKED_HTML = """<!doctype html><html lang=ar dir=rtl><meta charset=utf-8>
<meta name=viewport content="width=device-width,initial-scale=1">
<body style="margin:0;min-height:100vh;display:grid;place-items:center;background:#0b0d17;color:#fff;font-family:system-ui">
<form method=post action=/enroll style="width:min(340px,88vw);display:grid;gap:14px">
<h2 style="margin:0">ادخل كود الدخول</h2>
<input name=c autofocus autocomplete=off autocapitalize=characters spellcheck=false style="padding:16px;border-radius:14px;border:1px solid #333;background:#151826;color:#fff;font-size:20px;letter-spacing:3px;text-align:center">
<button style="padding:16px;border-radius:14px;border:0;background:linear-gradient(90deg,#8b5cf6,#3b82f6);color:#fff;font-size:18px">دخول</button>
<div style="color:#ff6b6b">%s</div></form></body></html>"""


def _tok():
    return hmac.new(SESSION_SECRET.encode(), b"ok", hashlib.sha256).hexdigest()


@app.before_request
def _gate():
    if request.path in ("/healthz", "/enroll"):
        return None
    if SESSION_SECRET and hmac.compare_digest(request.cookies.get("s", ""), _tok()):
        return None
    if request.path == "/":
        return LOCKED_HTML % "", 401
    return ("Private", 403)


@app.post("/enroll")
def enroll():
    ip = request.headers.get("X-Forwarded-For", request.remote_addr or "").split(",")[0]
    n, t = FAILS.get(ip, (0, 0))
    if n >= 5 and time.time() - t < 300:
        return LOCKED_HTML % "محاولات كتير. استنى ٥ دقايق.", 429
    code = re.sub(r"[^A-Z0-9]", "", request.form.get("c", "").upper())
    h = hashlib.sha256(code.encode()).hexdigest()
    with LOCK:
        ok = bool(SESSION_SECRET and ENROLL_HASH and time.time() < ENROLL_EXP and
                  h not in ENROLL_USED and hmac.compare_digest(h, ENROLL_HASH))
        if ok:
            ENROLL_USED.add(h)
    if not ok:
        FAILS[ip] = (n + 1, time.time())
        return LOCKED_HTML % "الكود غلط أو خلص.", 401
    FAILS.pop(ip, None)
    resp = app.make_response(("", 303))
    resp.headers["Location"] = "/"
    resp.set_cookie("s", _tok(), max_age=2592000, httponly=True, secure=True,
                    samesite="Lax")
    return resp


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
    ("Unable to recognize playlist", "اللينك ده مش قائمة تشغيل حقيقية."),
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
    return last[:200] or "حصل خطأ غير معروف."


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
    with PROBE_SEM:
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
        raise RuntimeError("حط لينك الأول.")
    if not re.match(r"^https?://", u, re.I):
        u = "https://" + u
    return u


def fmt_size(n):
    if not n:
        return ""
    n = float(n)
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1024 or unit == "GB":
            if unit in ("B", "KB"):
                return "%.0f %s" % (n, unit)
            return "%.1f %s" % (n, unit)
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


EST_MBPS = {2160: 14.0, 1440: 6.0, 1080: 3.0, 720: 1.8, 480: 1.0,
            360: 0.75, 240: 0.55, 144: 0.40}


def est_size(duration, h):
    try:
        return int(float(duration or 0) * EST_MBPS.get(h, 0) * 1000000 / 8)
    except Exception:
        return 0


def video_qualities(info):
    """Exact per-quality size (video + best audio) for one video."""
    out = {}
    audio_best = 0
    for f in info.get("formats") or []:
        size = f.get("filesize") or f.get("filesize_approx") or 0
        if f.get("vcodec") in (None, "none"):
            audio_best = max(audio_best, size)
            continue
        h = f.get("height")
        if not h or not size:
            continue
        if size > out.get(h, 0):
            out[h] = size
    quals = []
    for h in QUALITIES:
        cands = [s for hh, s in out.items() if hh <= h]
        if cands:
            quals.append({"height": h, "label": "%dp" % h,
                          "size": max(cands) + audio_best,
                          "size_h": fmt_size(max(cands) + audio_best)})
    if not quals and out:
        for h in sorted(out, reverse=True):
            quals.append({"height": h, "label": "%dp" % h,
                          "size": out[h] + audio_best,
                          "size_h": fmt_size(out[h] + audio_best)})
    return quals, audio_best


@app.get("/healthz")
def healthz():
    du = shutil.disk_usage(ROOT)
    return jsonify(ok=True, cookies=HAS_COOKIES, ytdlp=os.path.exists(YTDLP),
                   disk_free_gb=round(du.free / 1e9, 1), enrolled=bool(ENROLL_USED))


def entry_thumb(e):
    for t in reversed(e.get("thumbnails") or []):
        if t.get("url"):
            return t["url"]
    if e.get("id"):
        return "https://i.ytimg.com/vi/%s/mqdefault.jpg" % e["id"]
    return ""


def flat_entries(info):
    out = []
    for e in info.get("entries") or []:
        if not e:
            continue
        out.append({
            "id": e.get("id") or "",
            "title": e.get("title") or "",
            "url": e.get("url") or e.get("webpage_url") or "",
            "duration": e.get("duration") or 0,
            "thumb": entry_thumb(e),
        })
    return out


@app.post("/api/info")
def api_info():
    data = request.get_json(silent=True) or {}
    try:
        url = clean_url(data.get("url"))
        args = ["--flat-playlist"]
        if MAX_ITEMS:
            args += ["--playlist-end", str(MAX_ITEMS)]
        info = run_json(args + [url], timeout=240)
    except RuntimeError as exc:
        return jsonify(error=str(exc)), 400
    except subprocess.TimeoutExpired:
        return jsonify(error="التحليل خد وقت طويل. جرّب تاني."), 504
    except Exception as exc:  # noqa
        return jsonify(error=human_err(str(exc))), 400

    if info.get("_type") == "playlist":
        entries = flat_entries(info)
        totals = {str(h): 0 for h in EST_MBPS}
        for e in entries:
            e["est"] = {}
            for h in EST_MBPS:
                v = est_size(e.get("duration"), h)
                e["est"][str(h)] = v
                totals[str(h)] += v
        return jsonify({
            "totals": totals,
            "kind": "playlist",
            "title": info.get("title") or "قائمة تشغيل",
            "uploader": info.get("uploader") or info.get("channel") or "",
            "count": len(entries),
            "url": url,
            "thumbnail": entries[0]["thumb"] if entries else "",
            "entries": entries[:600],
        })

    quals, audio_best = video_qualities(info)
    dur = info.get("duration") or 0
    payload = {
        "kind": "video",
        "id": info.get("id") or "",
        "title": info.get("title") or "فيديو",
        "uploader": info.get("uploader") or info.get("channel") or "",
        "duration": dur,
        "thumbnail": info.get("thumbnail") or "",
        "url": url,
        "qualities": quals,
        "audio": {
            "m4a": fmt_size(audio_best),
            "mp3": fmt_size(dur * 192000 / 8) if dur else "",
        },
        "playlist": None,
    }
    if not payload["qualities"]:
        payload["qualities"] = [{"height": 0, "label": "أفضل جودة",
                                 "size": 0, "size_h": ""}]
    if "list=" in url:
        pl_url = url.split("&list=")[0] + "&list=" + url.split("&list=")[1].split("&")[0]
        try:
            pl = run_json(["--flat-playlist", "--yes-playlist", pl_url], timeout=120)
            if pl.get("_type") == "playlist" and pl.get("entries"):
                payload["playlist"] = {"url": pl_url,
                                       "count": len(pl["entries"]),
                                       "title": pl.get("title") or ""}
        except Exception:
            pass
    return jsonify(payload)


# ---------------------------------------------------------------- size probe

def size_one(entry):
    rec = {"sizes": {}, "audio": 0}
    try:
        info = run_json(["--no-playlist", "--flat-playlist", entry["url"]], timeout=90)
    except Exception:
        rec["err"] = True
        return rec
    audio = 0
    vs = {}
    for f in info.get("formats") or []:
        size = f.get("filesize") or f.get("filesize_approx") or 0
        if not size:
            continue
        if f.get("vcodec") in (None, "none"):
            audio = max(audio, size)
        elif f.get("height"):
            vs[f["height"]] = max(vs.get(f["height"], 0), size)
    rec["audio"] = audio
    for h in QUALITIES:
        cands = [s for hh, s in vs.items() if hh <= h]
        if cands:
            rec["sizes"][str(h)] = max(cands) + audio
    return rec


def run_sizes(jid, entries):
    def one(entry):
        rec = size_one(entry)
        with LOCK:
            job = SIZES.get(jid)
            if job:
                job["entries"][entry["id"]] = rec
                job["done"] += 1
                job["pct"] = int(job["done"] * 100 / max(1, job["total"]))
    with ThreadPoolExecutor(max_workers=SIZE_WORKERS) as ex:
        list(ex.map(one, entries))
    job = SIZES.get(jid)
    if not job:
        return
    totals = {}
    missing = 0
    for h in QUALITIES:
        s = 0
        for rec in job["entries"].values():
            v = rec.get("sizes", {}).get(str(h))
            if v:
                s += v
        totals[str(h)] = s
    for e in entries:
        rec = job["entries"].get(e["id"]) or {}
        if not rec.get("sizes"):
            missing += 1
    job["totals"] = totals
    job["missing"] = missing
    job["status"] = "done"
    job["pct"] = 100


@app.post("/api/sizes")
def api_sizes():
    data = request.get_json(silent=True) or {}
    try:
        url = clean_url(data.get("url"))
        args = ["--flat-playlist"]
        if MAX_ITEMS:
            args += ["--playlist-end", str(MAX_ITEMS)]
        info = run_json(args + [url], timeout=240)
    except RuntimeError as exc:
        return jsonify(error=str(exc)), 400
    except Exception as exc:  # noqa
        return jsonify(error=human_err(str(exc))), 400
    entries = flat_entries(info)
    if not entries:
        return jsonify(error="مفيش فيديوهات في القائمة دي."), 400
    jid = uuid.uuid4().hex[:12]
    with LOCK:
        SIZES[jid] = {"id": jid, "status": "running", "pct": 0, "done": 0,
                      "total": len(entries), "entries": {}, "totals": {},
                      "created": time.time()}
    threading.Thread(target=run_sizes, args=(jid, entries), daemon=True).start()
    return jsonify(id=jid, total=len(entries))


@app.post("/api/sample")
def api_sample():
    data = request.get_json(silent=True) or {}
    items = [it for it in (data.get("items") or []) if it.get("url")][:3]
    out = {}

    def one(it):
        try:
            info = run_json(["--no-playlist", "--flat-playlist", it["url"]], timeout=90)
        except Exception:
            return
        audio = 0
        vs = {}
        for f in info.get("formats") or []:
            size = f.get("filesize") or f.get("filesize_approx") or 0
            if not size:
                continue
            if f.get("vcodec") in (None, "none"):
                audio = max(audio, size)
            elif f.get("height"):
                vs[f["height"]] = max(vs.get(f["height"], 0), size)
        rec = {}
        for h in QUALITIES:
            c = [sz for hh, sz in vs.items() if hh <= h]
            if c:
                rec[str(h)] = max(c) + audio
        out[it.get("id") or it["url"]] = {"sizes": rec,
                                          "duration": info.get("duration") or 0}

    with ThreadPoolExecutor(max_workers=2) as ex:
        list(ex.map(one, items))
    return jsonify(entries=out)


@app.get("/api/sizes/<jid>")
def api_sizes_status(jid):
    job = SIZES.get(jid)
    if not job:
        return jsonify(error="الجلسة دي مش موجودة. ابدأ تاني."), 404
    return jsonify(job)


# ---------------------------------------------------------------- download jobs

def job_update(jid, **kw):
    with LOCK:
        if jid in JOBS:
            JOBS[jid].update(kw)


def run_job(jid, workdir, url, kind, height, afmt):
    job_update(jid, status="queued", speed="في الدور…")
    with DL_SEM:
        _run_job(jid, workdir, url, kind, height, afmt)


def _run_job(jid, workdir, url, kind, height, afmt):
    job_update(jid, status="running", speed="")
    is_pl = kind.startswith("playlist")
    is_audio = kind in ("audio", "playlist_audio")
    outtmpl = "%(title).150B.%(ext)s"
    args = ["--newline", "--no-part", "--no-mtime",
            "--progress-template",
            "PROG|%(progress.downloaded_bytes)s|%(progress.total_bytes)s|"
            "%(progress.total_bytes_estimate)s|%(progress.speed)s|%(progress.eta)s|"
            "%(progress.status)s",
            "-o", os.path.join(workdir, outtmpl)]
    if is_pl:
        args += ["--yes-playlist", "--ignore-errors"]
        if MAX_ITEMS:
            args += ["--playlist-end", str(MAX_ITEMS)]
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
            base = (JOBS[jid].get("title") or "playlist").strip()[:80] or "playlist"
            name = re.sub(r'[\\/:*?"<>|]+', "_", base) + ".zip"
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
                   files=len(files), size=os.path.getsize(path),
                   size_h=fmt_size(os.path.getsize(path)), speed="", eta="")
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
        time.sleep(900)
        now = time.time()
        for store in (JOBS, SIZES):
            for jid in list(store):
                job = store.get(jid)
                if job and now - job["created"] > JOB_TTL and \
                        job.get("status") in ("done", "error"):
                    shutil.rmtree(os.path.join(ROOT, jid), ignore_errors=True)
                    with LOCK:
                        store.pop(jid, None)


threading.Thread(target=janitor, daemon=True).start()


@app.get("/")
def index():
    return PAGE


PAGE = open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "index.html"),
            encoding="utf-8").read()

if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", "8080")), threaded=True)
