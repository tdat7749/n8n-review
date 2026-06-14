# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## What this is

A self-hosted, fully-automated pipeline that takes a Chinese review/donghua video
(YouTube, Bilibili, Douyin, …), transcribes it, translates to Vietnamese, and
produces a Vietnamese voice-over + burned-in subtitle video (with the original
Chinese hardsub blurred out), archives it, and optionally publishes to TikTok +
YouTube via Zernio. It runs unattended on a schedule and resumes long videos
across runs.

There is **no Node/JS build or test suite** — the repo is a custom Docker image
(`Dockerfile`) bundling n8n + a media toolchain, plus a set of standalone Python
helper scripts in `scripts/`. n8n only triggers the orchestrator on a schedule;
all real work happens in the Python scripts.

## Commands

Everything runs inside the container. Build/start, then `exec` into it:

```bash
cp .env.example .env            # set GEMINI_API_KEY at minimum
docker compose build
docker compose up -d            # n8n UI at http://localhost:5678

# Process the next queued video (the main entrypoint):
docker compose exec n8n python3 /data/scripts/process.py

# Fast low-res test of one specific link (480p, first 3 min):
docker compose exec n8n python3 /data/scripts/process.py \
  --url "https://..." --quality low --max-seconds 180

# Queue / state inspection:
docker compose exec n8n python3 /data/scripts/tracker.py stats
docker compose exec n8n python3 /data/scripts/tracker.py requeue   # reset stuck 'queued' rows

# GPU build (NVIDIA host) — Whisper on CUDA, large-v3:
docker compose -f docker-compose.yml -f docker-compose.gpu.yml up -d --build
```

**Run a single stage in isolation** (each script is a standalone CLI, useful for
debugging — args are positional, output path printed on stdout):

```bash
docker compose exec n8n python3 /data/scripts/transcribe.py audio.wav zh.srt
docker compose exec n8n python3 /data/scripts/translate_srt.py zh.srt vi.srt title.txt
docker compose exec n8n python3 /data/scripts/detect_sub_region.py video.mp4 region.json
docker compose exec n8n python3 /data/scripts/dub_and_render.py video.mp4 vi.srt out.mp4 \
  --cover-region "0,0.82,1,0.14" --voice vi-VN-HoaiMyNeural
```

**Editing scripts does NOT require a rebuild** — `./scripts` is bind-mounted to
`/data/scripts` (live). Rebuild only when changing the `Dockerfile` (system
packages, pip tools, n8n version). Inputs `scripts/channels.txt` and
`scripts/videos.txt` are also live-mounted.

## Architecture

`process.py` is the orchestrator — **one video per run**, with a checkpoint per
stage. `tracker.py` is a SQLite state machine (imported as a module by
`process.py`, and also a standalone CLI). The remaining scripts are independent,
single-purpose stages chained by `process.py`:

```
tracker.claim_next → download.sh → transcribe.py → detect_sub_region.py →
translate_srt.py → split.py → [per part: dub_and_render.py → archive → zernio_post.py] → finish
```

### Resume / checkpointing (the central design constraint)

This is what makes the pipeline survive interruption on long videos. Two layers:

1. **Per-stage:** each stage writes a file into the work dir
   (`/data/work/<video_id>/`: `video.mp4`, `audio.wav`, `zh.srt`, `region.json`,
   `vi.srt`, `title.txt`, `parts.json`). `process.py` skips any stage whose output
   already exists (`ensure()` = file present and non-empty). Re-running continues
   from the first missing file.
2. **Per-part:** long videos are split into ~10–11 min parts. After each part
   renders+archives, `tracker.set_parts_done` bumps `parts_done` in the DB. A
   re-run resumes from `parts_done + 1`.

Status lifecycle in the `videos` table: `discovered → queued → in_progress →
done | failed`. `claim_next` prefers resuming an existing `in_progress` row over
starting a new `discovered` one. A stage exception marks the video `failed`
(with the error text) so the queue never hangs; the next run moves on.
`process.py --url` re-submits a link **fresh** (resets `parts_done`), whereas the
queue path preserves progress.

### tracker.py state model

- Channels in `channels.txt` (`url | label | flags`) are enumerated with
  `yt-dlp --flat-playlist` (metadata only). yt-dlp returns newest-first;
  `CRAWL_REVERSE=1` (default) flips to oldest-first processing order.
- Individual links in `videos.txt` are inserted under a synthetic `__file__`
  channel labelled `(file list)`, preserving file order.
- `video_id` comes from the URL (regex for common patterns, else an md5 hash);
  uniqueness is `(channel_id, video_id)`.
- The schema self-migrates: `db()` runs `CREATE TABLE IF NOT EXISTS` plus
  best-effort `ALTER TABLE ADD COLUMN` backfills, so an older `state.db` upgrades
  in place. WAL mode is on.

### Stage conventions (follow these when editing/adding scripts)

- **Output path on stdout, all logging/chatter to stderr.** `process.py` parses
  stdout (e.g. `split.py`'s JSON is read from the last stdout line). Never print
  diagnostics to stdout.
- **All subprocesses use `stdin=subprocess.DEVNULL`** — ffmpeg otherwise consumes
  the caller's stdin and corrupts orchestration.
- **Network calls retry with backoff** on transient errors: Gemini on 429/500/503,
  yt-dlp on 5xx, edge-tts on `NoAudioReceived`. Keep this — the pipeline is
  unattended. edge-tts falls back to short silence on a permanently-bad segment
  rather than failing the whole render.
- **Translation never falls back to Chinese.** `translate_srt.py` batches
  segments (`TRANSLATE_BATCH=100`) so long videos don't truncate; missing indices
  are written blank, not left in Chinese (edge-tts can't speak Chinese). The
  genre-term glossary and consistent-pronoun rules in `RULES` are load-bearing for
  quality — preserve them.

### The "AI blur cover" (no black bar)

`detect_sub_region.py` samples ~6 frames and asks **Gemini Vision** (one call,
cached to `region.json`) for the vertical band of the Chinese hardsub, returning
a normalized full-width box. `dub_and_render.py` `gblur`s exactly that band
(frosted look) and computes libass `MarginV` so the Vietnamese subtitle sits
**on** the blurred band. This is why captions look clean rather than stacked over
a black bar.

### dub_and_render.py audio pipeline

Per segment: synth Vietnamese MP3 (edge-tts, parallel via `ThreadPoolExecutor`,
`TTS_CONCURRENCY=8`) → time-stretch with an `atempo` chain (clamped 0.5–3.0) to
fit the subtitle's time slot → `adelay` to its absolute start → `amix` over the
ducked original audio (`ORIG_AUDIO_VOLUME`). When rendering a split part, the
source is trimmed to `[--start, --end]` and the part's SRT is already rebased to
part-local (0-based) time by `split.py`.

## Key environment knobs

Set in `.env` (consumed by `docker-compose.yml`, then read by the scripts):
`GEMINI_API_KEY` (required), `GEMINI_MODEL` (default `gemini-2.5-flash`),
`WHISPER_MODEL`/`WHISPER_DEVICE`/`WHISPER_THREADS`, `TTS_VOICE`/`TTS_CONCURRENCY`,
`QUALITY` (`best` = production, `low`/`480` = test), `YOUTUBE_USE_COOKIES`
(default 0 — YT often works *better* without cookies; bilibili/douyin *require*
`cookies/<site>.txt`), `SPLIT_TARGET_SECONDS`/`SPLIT_MAX_SECONDS`,
`SUB_FONT`/`SUB_UPPERCASE`/`SUB_BLUR_SIGMA`, `PUBLISH` + `ZERNIO_*`.

Volumes: `/data/work` (scratch + `state.db`), `/data/models` (Whisper weights
cache), `./output` (finished `<Vietnamese title>/` folders on the host).
