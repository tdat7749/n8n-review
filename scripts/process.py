#!/usr/bin/env python3
"""process.py — resumable orchestrator for one video per run.

Pulls the next pending video from the tracker (channels.txt + videos.txt),
then runs the pipeline with a CHECKPOINT per stage so an interrupted long video
resumes exactly where it stopped (no redoing finished parts):

  download -> audio -> transcribe(zh) -> detect Chinese-sub region (AI) ->
  translate(+title) -> split -> [per part: render -> archive -> publish] -> done

Each finished part bumps parts_done in the DB. If the process dies mid-video,
the next run re-claims the same (in_progress) video and continues from
parts_done+1. When a video is fully done it advances to the next one.

Usage:  process.py [--parts N] [--publish]
  --parts N   process at most N remaining parts this run (0 = all, default)
  --publish   also publish each part via Zernio (else PUBLISH env: 1/0)

Env: GEMINI_API_KEY, TTS_VOICE, ZERNIO_* (for publish), STATE_DB, etc.
"""
import argparse
import json
import os
import re
import shutil
import subprocess
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import tracker  # noqa: E402

SCRIPTS = os.path.dirname(os.path.abspath(__file__))
WORK_ROOT = os.environ.get("WORK_ROOT", "/data/work")
OUTPUT_ROOT = os.environ.get("OUTPUT_ROOT", "/data/output")
TTS_VOICE = os.environ.get("TTS_VOICE", "vi-VN-NamMinhNeural")


def log(*a):
    print(*a, file=sys.stderr, flush=True)


def sh(cmd, **kw):
    """Run, inheriting stderr, stdin=DEVNULL (so ffmpeg never eats stdin)."""
    return subprocess.run(cmd, check=True, stdin=subprocess.DEVNULL,
                          stderr=sys.stderr, **kw)


def sh_out(cmd):
    return subprocess.run(cmd, check=True, stdin=subprocess.DEVNULL,
                          stdout=subprocess.PIPE, stderr=sys.stderr).stdout.decode()


def probe_duration(path):
    out = sh_out(["ffprobe", "-v", "error", "-show_entries", "format=duration",
                  "-of", "csv=p=0", path])
    try:
        return float(out.strip())
    except ValueError:
        return 0.0


def safe_name(s):
    s = re.sub(r'[\\/:*?"<>|]+', " ", s).strip()
    s = re.sub(r"\s+", " ", s)
    return s[:80] or "video"


def ensure(path):
    return os.path.exists(path) and os.path.getsize(path) > 0


def py(script, *args):
    sh(["python3", os.path.join(SCRIPTS, script), *args])


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--url", help="process THIS video link directly (skip queue)")
    ap.add_argument("--parts", type=int, default=0, help="max parts this run (0=all)")
    ap.add_argument("--quality", help="download quality: best|1080|720|low (default env QUALITY/best)")
    ap.add_argument("--max-seconds", type=int, help="TEST: only process first N seconds")
    ap.add_argument("--publish", action="store_true",
                    default=os.environ.get("PUBLISH", "0") == "1")
    args = ap.parse_args()

    # Production downloads the largest/highest-quality stream by default; pass
    # --quality low + --max-seconds for fast low-res short test downloads.
    if args.quality:
        os.environ["QUALITY"] = args.quality
    if args.max_seconds:
        os.environ["MAX_SECONDS"] = str(args.max_seconds)

    conn = tracker.db()
    if args.url:
        job = tracker.add_url(conn, args.url)   # submit one link directly
    else:
        tracker.cmd_sync(conn)                  # discover channels + videos files
        job = tracker.claim_next(conn)
    if not job:
        log("[process] nothing pending — done")
        return

    vid_id = job["id"]
    video_key = job["video_id"]
    url = job["url"]
    wd = os.path.join(WORK_ROOT, video_key)
    os.makedirs(wd, exist_ok=True)
    tracker.set_work_dir(conn, vid_id, wd)
    log(f"[process] video #{vid_id} {video_key}  parts_done={job.get('parts_done',0)}")

    try:
        video = os.path.join(wd, "video.mp4")
        audio = os.path.join(wd, "audio.wav")
        zh = os.path.join(wd, "zh.srt")
        vi = os.path.join(wd, "vi.srt")
        title_txt = os.path.join(wd, "title.txt")
        region_json = os.path.join(wd, "region.json")
        parts_json = os.path.join(wd, "parts.json")

        # 1) download (+ audio extract) — download.sh writes both into wd
        if not (ensure(video) and ensure(audio)):
            log("[1] download + audio")
            sh(["bash", os.path.join(SCRIPTS, "download.sh"), url, video_key],
               stdout=sys.stderr)
        # 2) transcribe
        if not ensure(zh):
            log("[2] transcribe (zh)")
            py("transcribe.py", audio, zh)
        # 3) detect Chinese-subtitle region (AI, once)
        if not ensure(region_json):
            log("[3] detect Chinese-sub region (Gemini Vision)")
            py("detect_sub_region.py", video, region_json)
        region = json.load(open(region_json, encoding="utf-8"))
        cover = ""
        if region.get("present"):
            cover = f"{region['x']},{region['y']},{region['w']},{region['h']}"
        # 4) translate + title
        if not ensure(vi):
            log("[4] translate + title (Gemini)")
            py("translate_srt.py", zh, vi, title_txt)
        title = (open(title_txt, encoding="utf-8").read().strip()
                 if ensure(title_txt) else (job.get("title") or "Review"))
        # 5) split
        if not ensure(parts_json):
            log("[5] split")
            dur = probe_duration(video)
            out = sh_out(["python3", os.path.join(SCRIPTS, "split.py"), vi, str(dur), wd])
            parts = json.loads(out.strip().splitlines()[-1])
            json.dump(parts, open(parts_json, "w", encoding="utf-8"))
        parts = json.load(open(parts_json, encoding="utf-8"))
        total = len(parts)
        tracker.set_parts_total(conn, vid_id, total)

        out_dir = os.path.join(OUTPUT_ROOT, safe_name(title))
        os.makedirs(out_dir, exist_ok=True)

        done = job.get("parts_done", 0) or 0
        budget = args.parts if args.parts > 0 else total
        processed = 0
        for p in parts:
            k = p["part"]
            if k <= done:
                continue
            if processed >= budget:
                log(f"[process] hit --parts budget; {done}/{total} done, resume later")
                return
            log(f"[6] part {k}/{total}: render")
            final = os.path.join(wd, f"final_part{k}.mp4")
            cmd = ["python3", os.path.join(SCRIPTS, "dub_and_render.py"),
                   video, p["srt"], final,
                   "--start", str(p["start"]), "--end", str(p["end"]),
                   "--voice", TTS_VOICE]
            if cover:
                cmd += ["--cover-region", cover]
            sh(cmd)

            suffix = f" - Phần {k}/{total}" if total > 1 else ""
            dst = os.path.join(out_dir, f"Phần {k}.mp4" if total > 1 else "video.mp4")
            shutil.copy(final, dst)
            log(f"      archived -> {dst}")

            if args.publish:
                log(f"      publish part {k} via Zernio")
                py("zernio_post.py", final, "--title", f"{title}{suffix}",
                   "--description", title)

            tracker.set_parts_done(conn, vid_id, k)
            processed += 1

        tracker.finish(conn, vid_id)
        log(f"[process] DONE video #{vid_id} ({total} part(s)) -> {out_dir}")
    except Exception as e:  # noqa: BLE001
        tracker.fail(conn, vid_id, e)
        log(f"[process] FAILED video #{vid_id}: {e}")
        raise


if __name__ == "__main__":
    main()
