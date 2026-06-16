#!/usr/bin/env python3
"""app.py — FastAPI + HTMX dashboard for the ZH→VI pipeline.

A thin control panel over the existing pieces: it reads `tracker.py`'s state.db
for the queue + per-part upload status, and spawns `process.py` for runs. It does
NOT reimplement any pipeline logic.

Run:  uvicorn app:app --host 0.0.0.0 --port 8080   (see docker-compose `ui` service)

One run at a time (MVP): "Run now" launches process.py for the next pending
video as a subprocess and streams its log file to the page. No built-in
scheduler yet (that's the phase-2 "full control panel").
"""
import os
import subprocess
import sys
import threading
import time
from datetime import datetime, timezone

from fastapi import FastAPI, Form, Request
from fastapi.responses import HTMLResponse, RedirectResponse, PlainTextResponse
from fastapi.templating import Jinja2Templates

SCRIPTS = os.environ.get("SCRIPTS_DIR", "/data/scripts")
LOG_DIR = os.environ.get("UI_LOG_DIR", "/data/state/ui-logs")
CHANNELS_FILE = os.environ.get("CHANNELS_FILE", "/data/scripts/channels.txt")
HERE = os.path.dirname(os.path.abspath(__file__))

sys.path.insert(0, SCRIPTS)
import tracker  # noqa: E402  (uses STATE_DB from env, same as the pipeline)

app = FastAPI(title="ZH→VI Pipeline")
templates = Jinja2Templates(directory=os.path.join(HERE, "templates"))
os.makedirs(LOG_DIR, exist_ok=True)

# --- single background run -------------------------------------------------
_run = {"proc": None, "log": None, "label": None, "started": None}
_lock = threading.Lock()


def _running():
    p = _run["proc"]
    return p is not None and p.poll() is None


def _spawn(args, label):
    """Launch process.py with args; tee output to a timestamped log file."""
    with _lock:
        if _running():
            return False
        ts = datetime.now().strftime("%Y%m%d-%H%M%S")
        log_path = os.path.join(LOG_DIR, f"run-{ts}.log")
        lf = open(log_path, "w", encoding="utf-8")
        proc = subprocess.Popen(
            ["python3", os.path.join(SCRIPTS, "process.py"), *args],
            stdout=lf, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL)
        _run.update(proc=proc, log=log_path, label=label,
                    started=datetime.now(timezone.utc).isoformat(timespec="seconds"))
        return True


# --- pages -----------------------------------------------------------------
@app.get("/", response_class=HTMLResponse)
def index(request: Request):
    conn = tracker.db()
    return templates.TemplateResponse("index.html", {
        "request": request,
        "counts": tracker.status_counts(conn),
        "queue": tracker.list_queue(conn),
        "running": _running(),
        "run": _run,
    })


@app.get("/queue", response_class=HTMLResponse)
def queue(request: Request):
    """HTMX partial: the queue table + status pills (polled every few seconds)."""
    conn = tracker.db()
    return templates.TemplateResponse("_queue.html", {
        "request": request,
        "counts": tracker.status_counts(conn),
        "queue": tracker.list_queue(conn),
        "running": _running(),
        "run": _run,
    })


@app.get("/parts/{video_id}", response_class=HTMLResponse)
def parts(request: Request, video_id: int):
    """HTMX partial: per-part upload status for one video (expand row)."""
    conn = tracker.db()
    return templates.TemplateResponse("_parts.html", {
        "request": request, "parts": tracker.list_parts(conn, video_id)})


@app.get("/log", response_class=PlainTextResponse)
def log(tail: int = 200):
    """Tail the current/last run's log (HTMX polls this)."""
    path = _run["log"]
    if not path or not os.path.isfile(path):
        return "No run yet."
    with open(path, encoding="utf-8", errors="replace") as f:
        lines = f.readlines()
    head = f"[{'RUNNING' if _running() else 'finished'}] {_run.get('label') or ''}\n"
    return head + "".join(lines[-tail:])


# --- actions ---------------------------------------------------------------
@app.post("/add-video")
def add_video(url: str = Form(...)):
    url = url.strip()
    if url:
        tracker.enqueue_url(tracker.db(), url)
    return RedirectResponse("/", status_code=303)


@app.post("/add-channel")
def add_channel(url: str = Form(...), label: str = Form("")):
    url = url.strip()
    if url:
        line = f"{url} | {label.strip()}\n" if label.strip() else f"{url}\n"
        with open(CHANNELS_FILE, "a", encoding="utf-8") as f:
            f.write(line)
        # enumerate the new channel in the background (network call)
        subprocess.Popen(["python3", os.path.join(SCRIPTS, "tracker.py"), "sync"],
                         stdin=subprocess.DEVNULL)
    return RedirectResponse("/", status_code=303)


@app.post("/run")
def run():
    _spawn([], "process next pending video")
    return RedirectResponse("/", status_code=303)


@app.post("/run-url")
def run_url(url: str = Form(...)):
    url = url.strip()
    if url:
        _spawn(["--url", url], f"process {url}")
    return RedirectResponse("/", status_code=303)


@app.post("/retry/{video_id}")
def retry(video_id: int):
    conn = tracker.db()
    conn.execute("UPDATE videos SET status='discovered', error=NULL WHERE id=?", (video_id,))
    conn.commit()
    return RedirectResponse("/", status_code=303)


@app.post("/requeue")
def requeue():
    tracker.cmd_requeue(tracker.db())
    return RedirectResponse("/", status_code=303)
