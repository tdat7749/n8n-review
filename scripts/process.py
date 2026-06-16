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

Translation runs on the Gemini free tier (limited requests/day). If all API keys
run out mid-translation, translate_srt.py checkpoints and exits 3; we treat that
as a RESUMABLE PAUSE (video stays queued), not a failure.

Usage:  process.py [--url U] [--parts N] [--quality Q] [--max-seconds S] [--publish]
"""
import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor, as_completed

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import tracker  # noqa: E402
from pipelog import log, banner, Timer, human  # noqa: E402

SCRIPTS = os.path.dirname(os.path.abspath(__file__))
WORK_ROOT = os.environ.get("WORK_ROOT", "/data/work")
OUTPUT_ROOT = os.environ.get("OUTPUT_ROOT", "/data/output")
TTS_VOICE = os.environ.get("TTS_VOICE", "vi-VN-NamMinhNeural")

TRANSLATE_QUOTA_EXIT = 3   # translate_srt.py exit code = "paused, out of quota"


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
    """Run a stage script; raise on non-zero exit."""
    sh(["python3", os.path.join(SCRIPTS, script), *args])


def py_rc(script, *args):
    """Run a stage script; return its exit code (don't raise)."""
    return subprocess.run(["python3", os.path.join(SCRIPTS, script), *args],
                          stdin=subprocess.DEVNULL, stderr=sys.stderr).returncode


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--url", help="process THIS video link directly (skip queue)")
    ap.add_argument("--parts", type=int, default=0, help="max parts this run (0=all)")
    ap.add_argument("--quality", help="download quality: best|1080|720|low (default env QUALITY/best)")
    ap.add_argument("--max-seconds", type=int, help="TEST: only process first N seconds")
    ap.add_argument("--publish", action="store_true",
                    default=os.environ.get("PUBLISH", "0") == "1")
    args = ap.parse_args()

    if args.quality:
        os.environ["QUALITY"] = args.quality
    if args.max_seconds:
        os.environ["MAX_SECONDS"] = str(args.max_seconds)

    run_t0 = time.time()
    conn = tracker.db()
    if args.url:
        job = tracker.add_url(conn, args.url)   # submit one link directly
    else:
        tracker.cmd_sync(conn)                  # discover channels + videos files
        job = tracker.claim_next(conn)
    if not job:
        log("nothing pending — done")
        return

    vid_id = job["id"]
    video_key = job["video_id"]
    url = job["url"]
    wd = os.path.join(WORK_ROOT, video_key)
    os.makedirs(wd, exist_ok=True)
    tracker.set_work_dir(conn, vid_id, wd)
    banner(f"video #{vid_id}  {video_key}  (parts_done={job.get('parts_done', 0) or 0})")
    log(f"url: {url}")
    log(f"work dir: {wd}")

    try:
        video = os.path.join(wd, "video.mp4")
        audio = os.path.join(wd, "audio.wav")
        zh = os.path.join(wd, "zh.srt")
        vi = os.path.join(wd, "vi.srt")
        title_txt = os.path.join(wd, "title.txt")
        region_json = os.path.join(wd, "region.json")
        parts_json = os.path.join(wd, "parts.json")

        # 1) download (+ audio extract)
        if ensure(video) and ensure(audio):
            log("[1/6] download — skip (video.mp4 + audio.wav cached)")
        else:
            with Timer("[1/6] download + audio"):
                sh(["bash", os.path.join(SCRIPTS, "download.sh"), url, video_key],
                   stdout=sys.stderr)
        # 2) transcribe
        if ensure(zh):
            log("[2/6] transcribe — skip (zh.srt cached)")
        else:
            with Timer("[2/6] transcribe (zh, Whisper)"):
                py("transcribe.py", audio, zh)
        # 3) detect Chinese-subtitle region (AI, once)
        if ensure(region_json):
            log("[3/6] detect sub-region — skip (region.json cached)")
        else:
            with Timer("[3/6] detect Chinese-sub region (Gemini Vision)"):
                py("detect_sub_region.py", video, region_json)
        region = json.load(open(region_json, encoding="utf-8"))
        cover = ""
        if region.get("present"):
            cover = f"{region['x']},{region['y']},{region['w']},{region['h']}"
        # 4) translate + title  (resumable; may pause on quota)
        if ensure(vi):
            log("[4/6] translate — skip (vi.srt cached)")
        else:
            with Timer("[4/6] translate + title (Gemini, multi-key)"):
                rc = py_rc("translate_srt.py", zh, vi, title_txt)
            if rc == TRANSLATE_QUOTA_EXIT:
                banner("PAUSED — Gemini daily quota exhausted on all keys")
                log("translation checkpointed (vi_partial.json); video stays queued.")
                log("re-run after the daily quota resets, or add more keys to .env.")
                return                       # graceful stop — NOT a failure
            if rc != 0:
                raise RuntimeError(f"translate_srt.py failed (exit {rc})")
        title = (open(title_txt, encoding="utf-8").read().strip()
                 if ensure(title_txt) else (job.get("title") or "Review"))
        log(f"title: {title}")
        tracker.set_title(conn, vid_id, title)   # store VI title for stats/export
        # 5) split
        if ensure(parts_json):
            log("[5/6] split — skip (parts.json cached)")
        else:
            with Timer("[5/6] split into parts"):
                dur = probe_duration(video)
                out = sh_out(["python3", os.path.join(SCRIPTS, "split.py"), vi, str(dur), wd])
                parts = json.loads(out.strip().splitlines()[-1])
                json.dump(parts, open(parts_json, "w", encoding="utf-8"))
        parts = json.load(open(parts_json, encoding="utf-8"))
        total = len(parts)
        tracker.set_parts_total(conn, vid_id, total)

        out_dir = os.path.join(OUTPUT_ROOT, safe_name(title))
        os.makedirs(out_dir, exist_ok=True)

        def dst_for(k):
            return os.path.join(out_dir, f"Phần {k}.mp4" if total > 1 else "video.mp4")

        # Resume by ARCHIVED-FILE existence (not the parts_done counter), so
        # out-of-order completion from parallel rendering can't skip a part.
        pending = [p for p in parts if not ensure(dst_for(p["part"]))]
        already = total - len(pending)
        if args.parts > 0:
            pending = pending[:args.parts]          # cap parts this run
        workers = max(1, int(os.environ.get("PARTS_CONCURRENCY", "2")))
        banner(f"[6/6] render — {already}/{total} archived, {len(pending)} to do "
               f"(concurrency {workers})")

        part_title = lambda k: (f"{title} - Phần {k}/{total}" if total > 1 else title)

        def render_part(p):
            """Render+archive one part, then publish + Drive-backup it. Returns a
            result dict; DB writes happen in the main thread (sqlite isn't safe to
            share across threads)."""
            k = p["part"]
            final = os.path.join(wd, f"final_part{k}.mp4")
            t0 = time.time()
            log(f"part {k}/{total}: render ▶")
            cmd = ["python3", os.path.join(SCRIPTS, "dub_and_render.py"),
                   video, p["srt"], final,
                   "--start", str(p["start"]), "--end", str(p["end"]),
                   "--voice", TTS_VOICE]
            if cover:
                cmd += ["--cover-region", cover]
            sh(cmd)
            dst = dst_for(k)
            shutil.copy(final, dst)
            pt = part_title(k)
            uploads = {}

            # Publish to TikTok + YouTube via Zernio (one call → both platforms).
            if args.publish:
                ok = True
                try:
                    py("zernio_post.py", final, "--title", pt, "--description", title)
                except subprocess.CalledProcessError as e:
                    ok = False
                    log(f"part {k}: publish FAILED: {e}")
                st = "uploaded" if ok else "failed"
                if os.environ.get("ZERNIO_YT_ACCOUNT_ID"):
                    uploads["youtube"] = (st, None)
                if os.environ.get("ZERNIO_TT_ACCOUNT_ID"):
                    uploads["tiktok"] = (st, None)

            # Google Drive backup (gdrive_upload.py no-ops if GDRIVE_* unset).
            try:
                gout = sh_out(["python3", os.path.join(SCRIPTS, "gdrive_upload.py"),
                               dst, "--name", f"{safe_name(pt)}.mp4"])
                g = json.loads(gout.strip().splitlines()[-1])
                gs = g.get("status")
                if gs == "uploaded":
                    uploads["gdrive"] = ("uploaded", g.get("url"))
                elif gs == "skipped":
                    log(f"part {k}: gdrive backup skipped (not configured)")
                else:
                    uploads["gdrive"] = ("failed", None)
                    log(f"part {k}: gdrive backup FAILED: {g.get('error')}")
            except Exception as e:  # noqa: BLE001
                uploads["gdrive"] = ("failed", None)
                log(f"part {k}: gdrive backup error: {e}")

            log(f"part {k}/{total}: ✓ ({human(time.time() - t0)}) -> {dst}")
            return {"part": k, "file": dst, "title": pt, "uploads": uploads}

        def record(res):
            """Main-thread DB write of one part's tracking + upload statuses."""
            tracker.record_part(conn, vid_id, res["part"], total, res["title"], res["file"])
            for platform, (status, url) in res["uploads"].items():
                tracker.record_upload(conn, vid_id, res["part"], platform, status, url)

        # Make sure already-archived parts (from a resumed run) appear in tracking.
        for p in parts:
            if ensure(dst_for(p["part"])) and p not in pending:
                tracker.record_part(conn, vid_id, p["part"], total, part_title(p["part"]),
                                    dst_for(p["part"]))

        if pending:
            with ThreadPoolExecutor(max_workers=workers) as ex:
                futs = [ex.submit(render_part, p) for p in pending]
                for fut in as_completed(futs):
                    record(fut.result())  # re-raise on failure (done parts stay archived)

        # Contiguous-done high-water mark (for stats / display).
        done_count = 0
        for p in sorted(parts, key=lambda x: x["part"]):
            if ensure(dst_for(p["part"])):
                done_count += 1
            else:
                break
        tracker.set_parts_done(conn, vid_id, done_count)

        if done_count < total:                      # hit --parts budget
            banner(f"PARTIAL — {done_count}/{total} parts done; resume later")
            log(f"output so far: {out_dir}")
            return

        if args.publish:
            tracker.set_published(conn, vid_id,
                                  yt=bool(os.environ.get("ZERNIO_YT_ACCOUNT_ID")),
                                  tt=bool(os.environ.get("ZERNIO_TT_ACCOUNT_ID")))
        tracker.finish(conn, vid_id)

        # Free disk: the source + intermediates are no longer needed once the
        # video is fully done (parts are archived to ./output and backed up).
        # Resume relies on these files, so only delete AFTER finish.
        if os.environ.get("CLEANUP_AFTER_DONE", "1") == "1":
            removed = 0
            for fn in os.listdir(wd):
                if fn in ("video.mp4", "audio.wav") or \
                        (fn.startswith("final_part") and fn.endswith(".mp4")):
                    try:
                        os.remove(os.path.join(wd, fn)); removed += 1
                    except OSError:
                        pass
            log(f"cleanup: removed {removed} heavy file(s) from work dir "
                "(kept srt/json/audits)")

        # Refresh the upload-tracking sheets so they're current after every video.
        try:
            tracker.cmd_export(conn, os.path.join(OUTPUT_ROOT, "upload_tracking.csv"))
            tracker.cmd_export_parts(conn, os.path.join(OUTPUT_ROOT, "upload_tracking_parts.csv"))
        except Exception as e:  # noqa: BLE001
            log(f"[warn] could not refresh upload-tracking sheets: {e}")
        # --- summary ---------------------------------------------------------
        banner(f"DONE video #{vid_id} in {human(time.time() - run_t0)}")
        log(f"output: {out_dir}")
        audits = [f for f in os.listdir(wd) if "audit" in f.lower()]
        if audits:
            log(f"⚠ audit files (review gaps): {', '.join(audits)}")
        else:
            log("no audit files — translation/voice complete with no gaps")
    except Exception as e:  # noqa: BLE001
        tracker.fail(conn, vid_id, e)
        log(f"FAILED video #{vid_id}: {e}")
        raise


if __name__ == "__main__":
    main()
