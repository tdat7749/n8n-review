# ZH→VI Auto Movie-Review Pipeline (self-hosted)

Fully automated pipeline: take a Chinese review/donghua video (YouTube, Bilibili,
Douyin, …) → transcribe → translate to Vietnamese → generate a **Vietnamese
voice-over + burned-in subtitles** (with the original Chinese hardsub blurred out)
→ archive locally → optionally publish to TikTok + YouTube via Zernio.

Everything is orchestrated by **`process.py`** and tracked in SQLite so it runs
hands-off on a schedule and **resumes long videos** across runs.

> ⚠️ **Copyright:** re-uploading others' videos to monetized platforms carries
> strike/ban risk. Only process content you have rights to.

---

## How it works

```
videos.txt / channels.txt           (your input: links or channels)
        │  (n8n Schedule  OR  cron  OR  manual)
        ▼
process.py  — one video per run, checkpointed & resumable:
  1 download    download.sh   yt-dlp (domain-aware: cookies/format per site) + audio
  2 transcribe  transcribe.py faster-whisper → zh.srt
  3 detect      detect_sub_region.py  Gemini Vision → Chinese hardsub band (region.json)
  4 translate   translate_srt.py      Gemini (batched) → vi.srt + Vietnamese title
  5 split       split.py      ~10–11 min parts on sentence boundaries
  6 render      dub_and_render.py  edge-tts voice-over (parallel) + BLUR the Chinese
                band + burn VI subtitles (bold/uppercase, sitting on the blur)
  7 archive     → ./output/<Vietnamese title>/  (+ optional Zernio publish)
  8 track       tracker.py → state.db (parts_done; resume / skip-done / fail-safe)
```

Per-stage **checkpointing**: each step is skipped if its output already exists, so an
interrupted long video continues from where it stopped. A video that errors is marked
`failed` and the queue moves on (never hangs).

---

## Files

```
Dockerfile                    Custom n8n image: n8n + ffmpeg + yt-dlp + faster-whisper
                              + edge-tts + deno (YouTube JS) + VN fonts. ARG GPU=1 adds CUDA libs.
docker-compose.yml            Service, volumes, all config env
docker-compose.gpu.yml        Override to run Whisper on an NVIDIA GPU
.env.example                  Copy to .env and fill in
fonts/                        Subtitle fonts (Be Vietnam Pro; drop your own .ttf here)
cookies/                      Per-site cookies: bilibili.txt, douyin.txt, youtube.txt …
output/                       Finished videos: <Vietnamese title>/...
scripts/
  channels.txt                Channel/account URLs (processed oldest→newest)
  videos.txt                  Individual video links (processed top→bottom)
  process.py                  Orchestrator (run this)
  tracker.py                  SQLite state: discover, claim, resume, stats
  download.sh                 Domain-aware yt-dlp download + audio extract
  transcribe.py               faster-whisper → zh.srt (CPU or CUDA)
  detect_sub_region.py        Gemini Vision → Chinese subtitle region
  translate_srt.py            Gemini batched translate + Vietnamese title
  split.py                    Plan balanced ~10–11 min parts
  dub_and_render.py           Voice-over + blur cover + burned VI subtitles
  zernio_post.py              Publish a part to TikTok + YouTube via Zernio
  build_vi_srt.py             (CLI helper)
```

---

## Setup

1. **Build & start** (CPU):
   ```bash
   cp .env.example .env        # then edit (GEMINI_API_KEY at minimum)
   docker compose build
   docker compose up -d        # n8n at http://localhost:5678
   ```
2. **Add inputs** — edit `scripts/channels.txt` and/or `scripts/videos.txt` (live-mounted,
   no rebuild).
3. **Cookies** (only where needed): export Netscape `cookies.txt` and save as
   `cookies/<site>.txt` (e.g. `bilibili.txt`, `douyin.txt`). Bilibili/Douyin **require**
   cookies; YouTube usually doesn't (see Troubleshooting).

## Run it

- **Manual / test:**
  ```bash
  # process whatever is next in the queue
  docker compose exec n8n python3 /data/scripts/process.py
  # or a specific link, fast low-res 3-min test:
  docker compose exec n8n python3 /data/scripts/process.py \
    --url "https://..." --quality low --max-seconds 180
  ```
- **Automated:** import `workflows/movie-review-pipeline.json` into n8n — it's a single
  **Schedule → `process.py`** node. Enable the trigger. (Or use cron on the host.)
- **State:** `docker compose exec n8n python3 /data/scripts/tracker.py stats`.
  Reset a stuck row: `tracker.py requeue`.

### Test vs Production quality
- **Production (default):** `QUALITY=best` → largest available resolution; whole video.
- **Test:** `--quality low` (480p) `--max-seconds 180` (first 3 min) → fast.

## GPU (your desktop later)
Whisper is the CPU bottleneck. On an NVIDIA GPU (e.g. RTX 3060 Ti 8GB) it's ~10–30×
faster and runs `large-v3` (better accuracy → better translation):
```bash
# host needs NVIDIA driver + NVIDIA Container Toolkit
docker compose -f docker-compose.yml -f docker-compose.gpu.yml build
docker compose -f docker-compose.yml -f docker-compose.gpu.yml up -d
```
That sets `WHISPER_DEVICE=cuda`, `WHISPER_MODEL=large-v3`, `gpus: all`. Code already
supports it; no rewrite needed. (Validate `nvidia-smi` works in the container.)

## Publishing (Zernio → TikTok + YouTube)
Zernio posts through its own audited apps, so no own-app audit. In `.env` set
`ZERNIO_API_KEY` + `ZERNIO_YT_ACCOUNT_ID` + `ZERNIO_TT_ACCOUNT_ID`
(`zernio_post.py --list-accounts` to find ids). Then set `PUBLISH=1` (start TikTok with
`ZERNIO_TIKTOK_PRIVACY=SELF_ONLY` to test privately).

---

## Key behaviours
- **AI blur cover (no black bar):** `detect_sub_region.py` asks Gemini Vision where the
  Chinese hardsub band is (once per video); `dub_and_render.py` blurs exactly that band
  (frosted look) and places the Vietnamese subtitle **on** it.
- **Batched translation:** segments are translated 100 at a time so big videos never
  truncate (which used to leak untranslated Chinese into the output). Never falls back to
  Chinese; genre terms (võ hồn / hồn sư / tông môn …) and consistent pronouns enforced.
- **Resume:** `parts_done` is tracked per video; re-runs continue from the next undone
  part. `--url` re-submits a video fresh.
- **Robust unattended:** retries on download 5xx and Gemini 429/503; edge-tts runs in
  parallel and falls back to silence on a bad segment; polite `--sleep-requests`.

## Troubleshooting
| Symptom | Fix |
|---|---|
| YouTube `429` / "confirm you're not a bot" | You're being rate-limited. Wait for cooldown; avoid re-downloading the same video; for heavy use set `YOUTUBE_USE_COOKIES=1` + a fresh logged-in `cookies/youtube.txt`. |
| YouTube formats missing | deno is bundled for this; ensure you didn't disable it. |
| Bilibili `412 blocked` | needs `cookies/bilibili.txt` (logged-in works best). |
| Subtitles show boxes for Vietnamese | font issue — `fonts/` ships Be Vietnam Pro; set `SUB_FONT`. |
| Whisper slow | use GPU, or `WHISPER_MODEL=small`. |
| A video stuck `failed` | inspect `tracker.py stats`; `tracker.py mark --id N --status discovered` to retry. |

## Config (`.env`)
`GEMINI_API_KEY`, `WHISPER_MODEL` (medium / large-v3), `WHISPER_DEVICE` (cpu/cuda),
`WHISPER_THREADS`, `TTS_VOICE` (vi-VN-NamMinhNeural / vi-VN-HoaiMyNeural),
`TTS_CONCURRENCY`, `ORIG_AUDIO_VOLUME`, `SUB_FONT`, `SUB_UPPERCASE`, `SUB_BLUR_SIGMA`,
`SPLIT_TARGET_SECONDS`, `SPLIT_MAX_SECONDS`, `QUALITY`, `YOUTUBE_USE_COOKIES`,
`TRANSLATE_BATCH`, `PUBLISH`, `ZERNIO_*`.
