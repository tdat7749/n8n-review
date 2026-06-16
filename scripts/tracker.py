#!/usr/bin/env python3
"""tracker.py — channel crawl state + resume (SQLite).

Reads a list of channel/account URLs from channels.txt, enumerates each
channel's videos with yt-dlp (metadata only), and records them oldest->newest
in a SQLite database so runs resume from the last processed video.

Commands
  sync                          Enumerate all channels, insert newly found videos.
  next  [--limit N]             Print next N pending videos as JSON, mark them 'queued'.
  run   [--limit N]             sync, then next  (what the n8n workflow calls).
  mark  --id ID --status S      Update a video's status (done|failed|discovered).
        [--parts N] [--error M]
  requeue                       Reset stuck 'queued' rows back to 'discovered'.
  stats                         Print a status summary.
  export [--out PATH]           Write an upload-tracking CSV (per-platform) for Excel.

Env
  STATE_DB        default /data/work/state.db
  CHANNELS_FILE   default /data/scripts/channels.txt
  COOKIE_DIR      default /data/cookies
  CRAWL_REVERSE   default 1  (1 = treat yt-dlp's native order as newest-first and
                              flip to oldest-first; 0 = keep native order)
"""
import argparse
import json
import os
import re
import sqlite3
import hashlib
import subprocess
import sys
from datetime import datetime, timezone

STATE_DB = os.environ.get("STATE_DB", "/data/work/state.db")
CHANNELS_FILE = os.environ.get("CHANNELS_FILE", "/data/scripts/channels.txt")
VIDEOS_FILE = os.environ.get("VIDEOS_FILE", "/data/scripts/videos.txt")
COOKIE_DIR = os.environ.get("COOKIE_DIR", "/data/cookies")
DEFAULT_REVERSE = os.environ.get("CRAWL_REVERSE", "1") != "0"

COOKIE_SITES = ["douyin", "bilibili", "kuaishou", "weibo", "xiaohongshu", "xigua"]


def now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def log(*a):
    print(*a, file=sys.stderr)


# --- database --------------------------------------------------------------
def db() -> sqlite3.Connection:
    os.makedirs(os.path.dirname(STATE_DB), exist_ok=True)
    conn = sqlite3.connect(STATE_DB)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS channels (
            id          INTEGER PRIMARY KEY,
            url         TEXT UNIQUE,
            label       TEXT,
            reverse     INTEGER DEFAULT 1,
            last_synced TEXT
        );
        CREATE TABLE IF NOT EXISTS videos (
            id            INTEGER PRIMARY KEY,
            channel_id    INTEGER NOT NULL,
            video_id      TEXT NOT NULL,
            url           TEXT,
            title         TEXT,
            upload_date   TEXT,
            position      INTEGER,
            status        TEXT DEFAULT 'discovered',
            parts         INTEGER DEFAULT 0,
            parts_total   INTEGER DEFAULT 0,
            parts_done    INTEGER DEFAULT 0,
            work_dir      TEXT,
            error         TEXT,
            discovered_at TEXT,
            processed_at  TEXT,
            UNIQUE(channel_id, video_id)
        );
        CREATE INDEX IF NOT EXISTS idx_videos_status ON videos(status, position, id);

        -- Per-PART upload tracking: one row per (video, part), with a status +
        -- timestamp + url per destination platform (youtube / tiktok / gdrive).
        CREATE TABLE IF NOT EXISTS parts (
            id          INTEGER PRIMARY KEY,
            video_id    INTEGER NOT NULL,     -- FK videos.id
            part        INTEGER NOT NULL,
            total_parts INTEGER,
            title       TEXT,
            file        TEXT,
            rendered_at TEXT,
            yt_status     TEXT DEFAULT 'pending', yt_at     TEXT, yt_url     TEXT,
            tt_status     TEXT DEFAULT 'pending', tt_at     TEXT, tt_url     TEXT,
            gdrive_status TEXT DEFAULT 'pending', gdrive_at TEXT, gdrive_url TEXT,
            UNIQUE(video_id, part)
        );
        CREATE INDEX IF NOT EXISTS idx_parts_video ON parts(video_id, part);
        """
    )
    # Backfill columns for DBs created by an older schema (ignore if present).
    for col, ddl in (("parts_total", "INTEGER DEFAULT 0"),
                     ("parts_done", "INTEGER DEFAULT 0"),
                     ("work_dir", "TEXT"),
                     ("yt_done", "INTEGER DEFAULT 0"),    # uploaded to YouTube
                     ("tt_done", "INTEGER DEFAULT 0"),    # uploaded to TikTok
                     ("published_at", "TEXT")):
        try:
            conn.execute(f"ALTER TABLE videos ADD COLUMN {col} {ddl}")
        except sqlite3.OperationalError:
            pass
    conn.commit()
    return conn


# --- channel enumeration ---------------------------------------------------
def cookie_args(url: str):
    host = re.sub(r"^https?://([^/]+)/.*", r"\1", url).lower()
    for name in COOKIE_SITES:
        path = os.path.join(COOKIE_DIR, f"{name}.txt")
        if name in host and os.path.isfile(path):
            return ["--cookies", path]
    return []


def enumerate_channel(url: str):
    """Return a list of {video_id, url, title, upload_date} in yt-dlp native order."""
    cmd = [
        "yt-dlp", "--flat-playlist", "--dump-json", "--no-warnings",
        "--ignore-errors", *cookie_args(url), url,
    ]
    proc = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    entries = []
    for line in proc.stdout.decode("utf-8", "replace").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            e = json.loads(line)
        except json.JSONDecodeError:
            continue
        vid = e.get("id")
        if not vid:
            continue
        entries.append({
            "video_id": str(vid),
            "url": e.get("webpage_url") or e.get("url") or vid,
            "title": e.get("title") or "",
            "upload_date": e.get("upload_date") or "",
        })
    if not entries:
        log(f"[warn] no entries for {url}\n{proc.stderr.decode('utf-8','replace')[-500:]}")
    return entries


def read_channels_file():
    """Parse channels.txt -> list of (url, label, reverse)."""
    if not os.path.isfile(CHANNELS_FILE):
        log(f"[warn] channels file not found: {CHANNELS_FILE}")
        return []
    out = []
    with open(CHANNELS_FILE, encoding="utf-8") as f:
        for raw in f:
            line = raw.split("#", 1)[0].strip()
            if not line:
                continue
            # "url | label | newest-first"
            parts = [p.strip() for p in line.split("|")]
            url = parts[0]
            label = parts[1] if len(parts) > 1 and parts[1] else url
            reverse = DEFAULT_REVERSE
            flags = " ".join(parts[2:]).lower()
            if "newest-first" in flags or "norev" in flags:
                reverse = False
            out.append((url, label, reverse))
    return out


def video_id_from_url(url: str) -> str:
    m = re.search(r"(?:v=|youtu\.be/|/video/|/watch/|/video/av)([A-Za-z0-9_-]{6,})", url)
    if m:
        return m.group(1)
    return "u" + hashlib.md5(url.encode()).hexdigest()[:12]


def read_videos_file():
    """Parse videos.txt -> list of individual video URLs (order preserved)."""
    if not os.path.isfile(VIDEOS_FILE):
        return []
    urls = []
    with open(VIDEOS_FILE, encoding="utf-8") as f:
        for raw in f:
            line = raw.split("#", 1)[0].strip()
            if line:
                urls.append(line.split("|")[0].strip())
    return urls


def sync_videos_file(conn):
    """Insert individual video URLs from videos.txt under a '(file list)' channel,
    preserving file order (which is the oldest->newest processing order)."""
    urls = read_videos_file()
    if not urls:
        return 0
    conn.execute("INSERT INTO channels(url,label,reverse) VALUES('__file__','(file list)',0) "
                 "ON CONFLICT(url) DO NOTHING")
    ch_id = conn.execute("SELECT id FROM channels WHERE url='__file__'").fetchone()["id"]
    pos = conn.execute("SELECT COALESCE(MAX(position),0) m FROM videos WHERE channel_id=?",
                       (ch_id,)).fetchone()["m"]
    new = 0
    for u in urls:
        vid = video_id_from_url(u)
        if conn.execute("SELECT 1 FROM videos WHERE channel_id=? AND video_id=?",
                        (ch_id, vid)).fetchone():
            continue
        pos += 1
        conn.execute("INSERT INTO videos(channel_id,video_id,url,position,status,discovered_at) "
                     "VALUES(?,?,?,?,'discovered',?)", (ch_id, vid, u, pos, now()))
        new += 1
    conn.commit()
    log(f"[sync] (file list): {len(urls)} listed, {new} new")
    return new


# --- orchestrator helpers (imported by process.py) -------------------------
def add_url(conn, url):
    """Ensure a single given URL exists as a video (under '(file list)') and
    return it marked in_progress — used when a link is submitted directly."""
    conn.execute("INSERT INTO channels(url,label,reverse) VALUES('__file__','(file list)',0) "
                 "ON CONFLICT(url) DO NOTHING")
    ch_id = conn.execute("SELECT id FROM channels WHERE url='__file__'").fetchone()["id"]
    vid = video_id_from_url(url)
    row = conn.execute("SELECT * FROM videos WHERE channel_id=? AND video_id=?",
                       (ch_id, vid)).fetchone()
    if not row:
        pos = conn.execute("SELECT COALESCE(MAX(position),0) m FROM videos WHERE channel_id=?",
                           (ch_id,)).fetchone()["m"] + 1
        conn.execute("INSERT INTO videos(channel_id,video_id,url,position,status,discovered_at) "
                     "VALUES(?,?,?,?,'discovered',?)", (ch_id, vid, url, pos, now()))
    # Explicit resubmit = process fresh: reset progress so a previously-done
    # video re-renders (queue-based resume keeps parts_done via claim_next).
    conn.execute("UPDATE videos SET status='in_progress', parts_done=0, parts_total=0, "
                 "error=NULL WHERE channel_id=? AND video_id=?", (ch_id, vid))
    conn.commit()
    return dict(conn.execute("SELECT * FROM videos WHERE channel_id=? AND video_id=?",
                             (ch_id, vid)).fetchone())


def enqueue_url(conn, url):
    """Add a link to the queue as 'discovered' (NOT in_progress) — used by the UI
    'add video' action. Returns (video_db_id, was_new)."""
    conn.execute("INSERT INTO channels(url,label,reverse) VALUES('__file__','(file list)',0) "
                 "ON CONFLICT(url) DO NOTHING")
    ch_id = conn.execute("SELECT id FROM channels WHERE url='__file__'").fetchone()["id"]
    vid = video_id_from_url(url)
    row = conn.execute("SELECT id FROM videos WHERE channel_id=? AND video_id=?",
                       (ch_id, vid)).fetchone()
    if row:
        return row["id"], False
    pos = conn.execute("SELECT COALESCE(MAX(position),0) m FROM videos WHERE channel_id=?",
                       (ch_id,)).fetchone()["m"] + 1
    conn.execute("INSERT INTO videos(channel_id,video_id,url,position,status,discovered_at) "
                 "VALUES(?,?,?,?,'discovered',?)", (ch_id, vid, url, pos, now()))
    conn.commit()
    return conn.execute("SELECT id FROM videos WHERE channel_id=? AND video_id=?",
                        (ch_id, vid)).fetchone()["id"], True


def list_queue(conn, limit=500):
    """Rows for the dashboard queue table (newest activity first-ish)."""
    rows = conn.execute(
        "SELECT v.id, c.label AS channel, v.video_id, v.url, v.title, v.status, "
        "v.parts_total, v.parts_done, v.error, v.processed_at "
        "FROM videos v JOIN channels c ON c.id=v.channel_id "
        "ORDER BY CASE v.status WHEN 'in_progress' THEN 0 WHEN 'discovered' THEN 1 "
        "WHEN 'queued' THEN 2 WHEN 'failed' THEN 3 ELSE 4 END, v.position, v.id LIMIT ?",
        (limit,)).fetchall()
    return [dict(r) for r in rows]


def list_parts(conn, video_id):
    """Per-part upload status rows for one video (for the expand view)."""
    rows = conn.execute(
        "SELECT part, total_parts, title, file, rendered_at, "
        "yt_status, yt_at, yt_url, tt_status, tt_at, tt_url, "
        "gdrive_status, gdrive_at, gdrive_url FROM parts "
        "WHERE video_id=? ORDER BY part", (video_id,)).fetchall()
    return [dict(r) for r in rows]


def status_counts(conn):
    rows = conn.execute("SELECT status, COUNT(*) n FROM videos GROUP BY status").fetchall()
    return {r["status"]: r["n"] for r in rows}


def claim_next(conn):
    """Return the next video to work on (resume an in_progress one first, else
    the next discovered), marking it in_progress. None if nothing pending."""
    r = conn.execute("SELECT * FROM videos WHERE status='in_progress' "
                     "ORDER BY position, id LIMIT 1").fetchone()
    if not r:
        r = conn.execute("SELECT * FROM videos WHERE status='discovered' "
                         "ORDER BY position, id LIMIT 1").fetchone()
    if not r:
        return None
    conn.execute("UPDATE videos SET status='in_progress' WHERE id=?", (r["id"],))
    conn.commit()
    return dict(r)


def set_work_dir(conn, vid, wd):
    conn.execute("UPDATE videos SET work_dir=? WHERE id=?", (wd, vid)); conn.commit()


def set_parts_total(conn, vid, n):
    conn.execute("UPDATE videos SET parts_total=? WHERE id=?", (n, vid)); conn.commit()


def set_parts_done(conn, vid, d):
    conn.execute("UPDATE videos SET parts_done=MAX(parts_done, ?) WHERE id=?", (d, vid)); conn.commit()


def finish(conn, vid):
    conn.execute("UPDATE videos SET status='done', processed_at=? WHERE id=?", (now(), vid)); conn.commit()


def fail(conn, vid, err):
    conn.execute("UPDATE videos SET status='failed', error=?, processed_at=? WHERE id=?",
                 (str(err)[:500], now(), vid)); conn.commit()


def set_title(conn, vid, title):
    """Store the Vietnamese title so the export/stats show it."""
    conn.execute("UPDATE videos SET title=? WHERE id=?", (title, vid)); conn.commit()


def set_published(conn, vid, yt=False, tt=False):
    """Record which platforms a finished video was uploaded to (for the export)."""
    conn.execute("UPDATE videos SET yt_done=?, tt_done=?, published_at=? WHERE id=?",
                 (1 if yt else 0, 1 if tt else 0, now(), vid)); conn.commit()


# --- per-part upload tracking ----------------------------------------------
_PLATFORM_COLS = {"youtube": "yt", "tiktok": "tt", "gdrive": "gdrive"}


def record_part(conn, video_id, part, total, title, file):
    """Upsert a part row (created when the part is rendered/archived)."""
    conn.execute(
        "INSERT INTO parts(video_id,part,total_parts,title,file,rendered_at) "
        "VALUES(?,?,?,?,?,?) ON CONFLICT(video_id,part) DO UPDATE SET "
        "total_parts=excluded.total_parts, title=excluded.title, "
        "file=excluded.file, rendered_at=excluded.rendered_at",
        (video_id, part, total, title, file, now()))
    conn.commit()


def record_upload(conn, video_id, part, platform, status, url=None):
    """Set a part's per-platform upload status/time/url.
    platform: 'youtube' | 'tiktok' | 'gdrive'; status: uploaded|failed|skipped."""
    p = _PLATFORM_COLS.get(platform)
    if not p:
        return
    conn.execute(
        f"UPDATE parts SET {p}_status=?, {p}_at=?, {p}_url=? WHERE video_id=? AND part=?",
        (status, now(), url, video_id, part))
    conn.commit()


# --- commands --------------------------------------------------------------
def cmd_sync(conn):
    channels = read_channels_file()
    total_new = 0
    total_new += sync_videos_file(conn)
    for url, label, reverse in channels:
        conn.execute(
            "INSERT INTO channels(url,label,reverse) VALUES(?,?,?) "
            "ON CONFLICT(url) DO UPDATE SET label=excluded.label, reverse=excluded.reverse",
            (url, label, 1 if reverse else 0),
        )
        ch = conn.execute("SELECT id FROM channels WHERE url=?", (url,)).fetchone()
        ch_id = ch["id"]

        entries = enumerate_channel(url)
        if reverse:
            entries = list(reversed(entries))  # native newest-first -> oldest-first

        row = conn.execute(
            "SELECT COALESCE(MAX(position),0) AS m FROM videos WHERE channel_id=?", (ch_id,)
        ).fetchone()
        pos = row["m"]

        new_here = 0
        for e in entries:
            exists = conn.execute(
                "SELECT 1 FROM videos WHERE channel_id=? AND video_id=?",
                (ch_id, e["video_id"]),
            ).fetchone()
            if exists:
                continue
            pos += 1
            conn.execute(
                "INSERT INTO videos(channel_id,video_id,url,title,upload_date,position,"
                "status,discovered_at) VALUES(?,?,?,?,?,?,'discovered',?)",
                (ch_id, e["video_id"], e["url"], e["title"], e["upload_date"], pos, now()),
            )
            new_here += 1
        conn.execute("UPDATE channels SET last_synced=? WHERE id=?", (now(), ch_id))
        conn.commit()
        log(f"[sync] {label}: {len(entries)} listed, {new_here} new")
        total_new += new_here
    return total_new


def cmd_next(conn, limit):
    rows = conn.execute(
        "SELECT v.id, v.video_id, v.url, v.title, v.position, c.label AS channel "
        "FROM videos v JOIN channels c ON c.id=v.channel_id "
        "WHERE v.status='discovered' ORDER BY v.position ASC, v.id ASC LIMIT ?",
        (limit,),
    ).fetchall()
    out = []
    for r in rows:
        conn.execute("UPDATE videos SET status='queued' WHERE id=?", (r["id"],))
        out.append({
            "id": r["id"], "video_id": r["video_id"], "url": r["url"],
            "title": r["title"], "channel": r["channel"], "position": r["position"],
        })
    conn.commit()
    print(json.dumps(out, ensure_ascii=False))


def cmd_mark(conn, vid_id, status, parts, error):
    conn.execute(
        "UPDATE videos SET status=?, parts=COALESCE(?,parts), error=?, processed_at=? WHERE id=?",
        (status, parts, error, now(), vid_id),
    )
    conn.commit()
    log(f"[mark] video #{vid_id} -> {status}")


def cmd_requeue(conn):
    n = conn.execute(
        "UPDATE videos SET status='discovered' WHERE status='queued'"
    ).rowcount
    conn.commit()
    log(f"[requeue] {n} stuck rows reset to discovered")


def cmd_stats(conn):
    rows = conn.execute(
        "SELECT c.label, v.status, COUNT(*) n FROM videos v "
        "JOIN channels c ON c.id=v.channel_id GROUP BY c.label, v.status ORDER BY c.label"
    ).fetchall()
    for r in rows:
        print(f"{r['label']:30s} {r['status']:12s} {r['n']}")


def cmd_export(conn, path):
    """Write an upload-tracking sheet (CSV, opens in Excel) of every video and
    which platforms it has been uploaded to."""
    import csv
    rows = conn.execute(
        "SELECT v.id, c.label AS channel, v.video_id, v.title, v.url, v.status, "
        "v.parts_total, v.parts_done, v.yt_done, v.tt_done, v.published_at, v.processed_at "
        "FROM videos v JOIN channels c ON c.id=v.channel_id ORDER BY v.position, v.id"
    ).fetchall()
    os.makedirs(os.path.dirname(os.path.abspath(path)) or ".", exist_ok=True)
    cols = ["id", "channel", "video_id", "title", "url", "status",
            "parts_total", "parts_done", "youtube_uploaded", "tiktok_uploaded",
            "published_at", "processed_at"]
    # utf-8-sig so Excel renders Vietnamese titles correctly.
    with open(path, "w", encoding="utf-8-sig", newline="") as f:
        w = csv.writer(f)
        w.writerow(cols)
        for r in rows:
            w.writerow([r["id"], r["channel"], r["video_id"], r["title"], r["url"],
                        r["status"], r["parts_total"], r["parts_done"],
                        "yes" if r["yt_done"] else "no",
                        "yes" if r["tt_done"] else "no",
                        r["published_at"] or "", r["processed_at"] or ""])
    log(f"[export] {len(rows)} videos -> {path}")


def cmd_export_parts(conn, path):
    """Per-PART upload-tracking sheet: one row per part with each platform's
    status + timestamp + url (YouTube / TikTok / Google Drive)."""
    import csv
    rows = conn.execute(
        "SELECT c.label AS channel, v.video_id, v.title AS video_title, "
        "p.part, p.total_parts, p.file, p.rendered_at, "
        "p.yt_status, p.yt_at, p.yt_url, p.tt_status, p.tt_at, p.tt_url, "
        "p.gdrive_status, p.gdrive_at, p.gdrive_url "
        "FROM parts p JOIN videos v ON v.id=p.video_id "
        "JOIN channels c ON c.id=v.channel_id "
        "ORDER BY v.position, v.id, p.part"
    ).fetchall()
    os.makedirs(os.path.dirname(os.path.abspath(path)) or ".", exist_ok=True)
    cols = ["channel", "video_id", "video_title", "part", "total_parts", "file",
            "rendered_at", "youtube_status", "youtube_at", "youtube_url",
            "tiktok_status", "tiktok_at", "tiktok_url",
            "gdrive_status", "gdrive_at", "gdrive_url"]
    with open(path, "w", encoding="utf-8-sig", newline="") as f:
        w = csv.writer(f)
        w.writerow(cols)
        keys = ("channel", "video_id", "video_title", "part", "total_parts", "file",
                "rendered_at", "yt_status", "yt_at", "yt_url",
                "tt_status", "tt_at", "tt_url",
                "gdrive_status", "gdrive_at", "gdrive_url")
        for r in rows:
            w.writerow([r[k] if r[k] is not None else "" for k in keys])
    log(f"[export-parts] {len(rows)} parts -> {path}")


def main():
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("sync")
    p_next = sub.add_parser("next"); p_next.add_argument("--limit", type=int, default=1)
    p_run = sub.add_parser("run"); p_run.add_argument("--limit", type=int, default=1)
    p_mark = sub.add_parser("mark")
    p_mark.add_argument("--id", type=int, required=True)
    p_mark.add_argument("--status", required=True)
    p_mark.add_argument("--parts", type=int, default=None)
    p_mark.add_argument("--error", default=None)
    sub.add_parser("requeue")
    sub.add_parser("stats")
    p_exp = sub.add_parser("export")
    p_exp.add_argument("--out", default="/data/output/upload_tracking.csv",
                       help="CSV path (default /data/output/upload_tracking.csv)")
    p_expp = sub.add_parser("export-parts")
    p_expp.add_argument("--out", default="/data/output/upload_tracking_parts.csv",
                        help="per-part CSV (default /data/output/upload_tracking_parts.csv)")
    args = ap.parse_args()

    conn = db()
    if args.cmd == "sync":
        cmd_sync(conn)
    elif args.cmd == "next":
        cmd_next(conn, args.limit)
    elif args.cmd == "run":
        cmd_sync(conn)
        cmd_next(conn, args.limit)
    elif args.cmd == "mark":
        cmd_mark(conn, args.id, args.status, args.parts, args.error)
    elif args.cmd == "requeue":
        cmd_requeue(conn)
    elif args.cmd == "stats":
        cmd_stats(conn)
    elif args.cmd == "export":
        cmd_export(conn, args.out)
    elif args.cmd == "export-parts":
        cmd_export_parts(conn, args.out)


if __name__ == "__main__":
    main()
