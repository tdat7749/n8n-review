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
stage. Two shared modules are imported by the stages: `tracker.py` (SQLite state
machine — also a standalone CLI) and `gemini.py` (every Gemini call, see below).
`pipelog.py` is the shared stderr logger (`log`/`banner`/`Timer`). The remaining
scripts are independent, single-purpose stages chained by `process.py`:

```
tracker.claim_next → download.sh → transcribe.py → detect_sub_region.py →
translate_srt.py → split.py →
   [per part: dub_and_render.py → archive → zernio_post.py (publish) →
              gdrive_upload.py (backup)] →
finish → delete source/intermediates (CLEANUP_AFTER_DONE) → export CSVs
```

Per-part publishing/backup status is tracked in the `parts` table (one row per
`(video, part)`, with status+timestamp+url per platform: youtube/tiktok/gdrive).
DB writes happen in the **main thread** (`render_part` returns a result dict;
sqlite isn't shared across the render threads). `gdrive_upload.py` is a no-op
that exits 0 with `{"status":"skipped"}` when `GDRIVE_*` env is absent — the local
`./output` copy is always kept. After a video is fully done, the source
`video.mp4`/`audio.wav`/`final_part*.mp4` are deleted from the work dir
(`CLEANUP_AFTER_DONE=1`) — this is why cleanup must run only *after* `finish`,
since resume relies on those files. Tracking sheets:
`output/upload_tracking.csv` (per video) + `upload_tracking_parts.csv` (per part).

### Resume / checkpointing (the central design constraint)

This is what makes the pipeline survive interruption on long videos. Two layers:

1. **Per-stage:** each stage writes a file into the work dir
   (`/data/work/<video_id>/`: `video.mp4`, `audio.wav`, `zh.srt`, `region.json`,
   `vi.srt`, `title.txt`, `parts.json`). `process.py` skips any stage whose output
   already exists (`ensure()` = file present and non-empty). Re-running continues
   from the first missing file.
2. **Per-part:** long videos are split into ~10–11 min parts, rendered **in
   parallel** (`PARTS_CONCURRENCY`). Resume is keyed on **archived-file
   existence** (`output/<title>/Phần k.mp4`), not the counter — so out-of-order
   completion from parallel rendering can't skip a part. `parts_done` is only a
   contiguous high-water mark for stats/display.
3. **Quota pause:** translation runs on the Gemini free tier. If every key hits
   its daily cap mid-video, `translate_srt.py` checkpoints (`vi_partial.json`)
   and exits `3`; `process.py` treats exit 3 as a **resumable pause** (video
   stays queued, not failed) — re-run after the quota resets.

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
- **Translation never falls back to Chinese.** `translate_srt.py` sends few big
  batches — batch size is computed by `gemini.compute_batch_size()` from the
  model's output-token budget (fewest requests to conserve daily quota; cap
  `TRANSLATE_BATCH_CAP=600`, hard override with `TRANSLATE_BATCH`). Missing
  indices are written blank, not left in Chinese (edge-tts can't speak Chinese);
  `TRANSLATE_RETRY_ROUNDS` extra passes fill gaps, anything still missing is
  recorded to `translate_audit.json`. The genre-term glossary + pronoun rules are
  load-bearing for quality and live in `scripts/translate_prompt.txt`
  (live-mounted; the embedded `DEFAULT_RULES` is only a fallback) — edit the file.

### Gemini access (`gemini.py`) — every Gemini call goes through here

Free-tier `gemini-2.5-flash` allows only ~20 requests **per day per key**, so
`gemini.py` loads **multiple keys** (`GEMINI_API_KEYS` list, or `GEMINI_API_KEY`,
or `scripts/gemini_keys.txt`) and rotates to the next when a key hits its daily
quota. It distinguishes the 429 *type* by the body's `quotaId`: `PerDay` →
exhaust this key and rotate; `PerMinute` → wait `retryDelay` and retry same key;
5xx/network → backoff. Per-key daily counts persist in `GEMINI_USAGE_DB`
(`/data/state/gemini_usage.json`, resets ~midnight US-Pacific). When all keys are
out it raises `QuotaExhausted` → the quota-pause path above.

### The "AI blur cover" (no black bar)

`detect_sub_region.py` samples ~6 frames and asks **Gemini Vision** (one call,
cached to `region.json`) for the vertical band of the Chinese hardsub, returning
a normalized full-width box. `dub_and_render.py` `gblur`s exactly that band
(frosted look) and computes libass `MarginV` so the Vietnamese subtitle sits
**on** the blurred band. This is why captions look clean rather than stacked over
a black bar.

### dub_and_render.py audio pipeline

Per segment: synth Vietnamese MP3 (edge-tts, parallel via `ThreadPoolExecutor`,
`TTS_CONCURRENCY` default **4** — kept low because high concurrency is the main
trigger of edge-tts `NoAudioReceived` throttling) → time-stretch with an `atempo`
chain (clamped 0.5–3.0) to
fit the subtitle's time slot → `adelay` to its absolute start → `amix` over the
ducked original audio (`ORIG_AUDIO_VOLUME`). When rendering a split part, the
source is trimmed to `[--start, --end]` and the part's SRT is already rebased to
part-local (0-based) time by `split.py`.

## Key environment knobs

Set in `.env` (consumed by `docker-compose.yml`, then read by the scripts):
`GEMINI_API_KEY`/`GEMINI_API_KEYS` (required), `GEMINI_MODEL` (default
`gemini-2.5-flash`), `WHISPER_MODEL`/`WHISPER_DEVICE`/`WHISPER_THREADS`,
`TTS_VOICE`/`TTS_CONCURRENCY`/`PARTS_CONCURRENCY`, `VIDEO_ENCODER` (`cpu`/`nvenc`),
`QUALITY` (`best` = production, `low`/`480` = test), `YOUTUBE_USE_COOKIES`
(default 0 — YT often works *better* without cookies; bilibili/douyin *require*
`cookies/<site>.txt`), `SPLIT_TARGET_SECONDS`/`SPLIT_MAX_SECONDS`,
`SUB_FONT`/`SUB_UPPERCASE`/`SUB_COVER_HEIGHT`/`SUB_BLUR_STEPS`, `PUBLISH` +
`ZERNIO_*`. Full annotated list is in `docker-compose.yml`.

Volumes: `./output/work` → `/data/work` (per-video scratch, host-visible),
`./output` → `/data/output` (finished `<Vietnamese title>/` folders),
`model_data` → `/data/models` (Whisper weights cache), and a **named** volume
`state_data` → `/data/state` holding `state.db` + `gemini_usage.json`.

## Non-obvious gotchas

- **`state.db` lives on a NAMED volume (ext4), not the bind mount** —
  `STATE_DB=/data/state/state.db`. SQLite WAL is unreliable over the Windows
  bind-mount (drvfs/9p), so do not move it under `/data/work` / `./output`.
- **n8n 2.0 disables the Execute Command node by default**; this whole pipeline is
  a Schedule → Execute Command(`process.py`) workflow, so `docker-compose.yml`
  sets `NODES_EXCLUDE=[]` to re-enable it. Safe only because this is a trusted,
  localhost-only, single-user box.
- **Debian base image, not the alpine n8n image** — `faster-whisper`/ctranslate2
  needs glibc wheels; alpine/musl breaks the install.
- **YouTube needs deno (bundled) but not cookies** — yt-dlp solves nsig/PO-tokens
  with deno; cookies often push it onto a bot/PO-token path that returns no
  formats (so `YOUTUBE_USE_COOKIES=0`). Bilibili/Douyin DO require cookies.
- **GPU path** (`docker-compose.gpu.yml`, `--build-arg GPU=1`) also moves the
  final encode to `h264_nvenc` (`VIDEO_ENCODER=nvenc`) and needs
  `NVIDIA_DRIVER_CAPABILITIES=all` for NVENC.

## Validating changes

No unit tests. Syntax-check edited Python with `py_compile`, then run the changed
stage standalone (see Commands) or a full `--quality low --max-seconds 180` pass:

```bash
docker compose exec n8n python3 -m py_compile /data/scripts/<edited>.py
```
