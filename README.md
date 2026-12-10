# ytdlp-page

A small, phone-first page for downloading a YouTube video, its audio, or a whole
playlist. One HTML page on the front, `yt-dlp` jobs on the back.

- `app.py` — Flask app: `/api/info`, `/api/job`, `/api/job/<id>`, `/api/file/<id>`
- `index.html` — the page (Arabic, RTL, one-handed)
- `bootstrap.py` — what the container runs on start: installs deps, downloads the
  `yt-dlp` binary and `deno` (needed to solve YouTube's JS challenge), then starts
  gunicorn. The YouTube cookies come from an environment variable, never from here.

Nothing secret lives in this repo.
