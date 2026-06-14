#!/usr/bin/env bash
# download.sh <source_url> [job_id]
#
# Domain-aware downloader. Detects the platform from the URL and applies the
# right cookies / format / extractor options, because each site downloads
# differently. Quality is controlled by the QUALITY env:
#   QUALITY=best (default, PRODUCTION) -> highest available resolution
#   QUALITY=1080|1440|2160            -> cap at that height
#   QUALITY=low (or 480)              -> small/fast, for TESTING
#
# Extracts a 16kHz mono WAV for transcription and prints one JSON line:
#   {job_id, work_dir, domain, quality, video, audio, width, height, duration, title}
set -euo pipefail

# Timestamped logging to stderr (stdout is reserved for the final JSON line).
log(){ printf '[%s] [download] %s\n' "$(date +'%Y-%m-%d %H:%M:%S')" "$*" >&2; }

URL="${1:?usage: download.sh <url> [job_id]}"
JOB_ID="${2:-$(date +%Y%m%d-%H%M%S)-$RANDOM}"
WORK_ROOT="${WORK_ROOT:-/data/work}"
COOKIE_DIR="${COOKIE_DIR:-/data/cookies}"
QUALITY="${QUALITY:-best}"
WORK_DIR="$WORK_ROOT/$JOB_ID"
mkdir -p "$WORK_DIR"

HOST="$(printf '%s' "$URL" | sed -E 's#^https?://([^/]+)/.*#\1#' | tr 'A-Z' 'a-z')"

# --- 1. detect domain ------------------------------------------------------
DOMAIN=generic
case "$HOST" in
  *youtube.com|*youtu.be)            DOMAIN=youtube ;;
  *bilibili.com|*b23.tv)             DOMAIN=bilibili ;;
  *douyin.com|*iesdouyin.com)        DOMAIN=douyin ;;
  *tiktok.com)                       DOMAIN=tiktok ;;
  *kuaishou.com|*chenzhongtech.com)  DOMAIN=kuaishou ;;
  *xiaohongshu.com|*xhslink.com)     DOMAIN=xiaohongshu ;;
  *ixigua.com)                       DOMAIN=xigua ;;
  *weibo.com|*weibo.cn)              DOMAIN=weibo ;;
esac
log "domain=$DOMAIN quality=$QUALITY host=$HOST"

# --- 2. quality -> yt-dlp format ('best' = no height cap = largest frame) ---
case "$QUALITY" in
  best|BEST)   FMT='bv*+ba/b' ;;
  low|LOW|480) FMT='bv*[height<=480]+ba/b[height<=480]/b' ;;
  *)           FMT="bv*[height<=${QUALITY}]+ba/b[height<=${QUALITY}]/b" ;;
esac

# --- 3. cookies for the detected domain (cookies/<domain>.txt) -------------
# Bilibili/Douyin NEED cookies (else 412/blocked). YouTube usually works BETTER
# WITHOUT cookies — supplying them often triggers a PO-token/bot path that
# returns no playable formats — so skip YT cookies unless YOUTUBE_USE_COOKIES=1.
# Cookies are copied to a writable temp so yt-dlp can refresh them even though
# the mounted cookies dir is read-only.
COOKIE_ARGS=()
COOKIE_FILE="$COOKIE_DIR/$DOMAIN.txt"
USE_COOKIE=1
if [ "$DOMAIN" = "youtube" ] && [ "${YOUTUBE_USE_COOKIES:-0}" != "1" ]; then
  USE_COOKIE=0
fi
if [ "$USE_COOKIE" = "1" ] && [ -f "$COOKIE_FILE" ]; then
  TMP_COOKIE="$(mktemp /tmp/cookie.XXXXXX.txt)"
  cp "$COOKIE_FILE" "$TMP_COOKIE"
  COOKIE_ARGS=(--cookies "$TMP_COOKIE")
fi

# --- 4. per-domain extractor tweaks (hook for site-specific handling) ------
EXTRA=()
case "$DOMAIN" in
  youtube)    ;;   # default yt-dlp handling exposes the full format ladder
  bilibili)   ;;   # uses cookies; add bilibili extractor-args here if needed
  douyin|tiktok) EXTRA+=(--add-header "Referer:https://www.${DOMAIN}.com/") ;;
esac

# --- 5. download -----------------------------------------------------------
# TESTING: MAX_SECONDS>0 downloads only the first N seconds (fast). PRODUCTION
# leaves it unset/0 to fetch the whole video.
MAX_SECONDS="${MAX_SECONDS:-0}"
SECT=()
if [[ "$MAX_SECONDS" =~ ^[0-9]+$ ]] && [ "$MAX_SECONDS" -gt 0 ]; then
  SECT=(--download-sections "*0-${MAX_SECONDS}")
fi

VIDEO_OUT="$WORK_DIR/video.%(ext)s"
[ "${#SECT[@]}" -gt 0 ] && log "TEST mode: first ${MAX_SECONDS}s only"
log "downloading with yt-dlp (format: $FMT) …"
# Prefer H.264 (faster/most compatible) then highest resolution. Retry the whole
# download a few times — googlevideo throws transient 5xx mid-stream.
attempt=0
until yt-dlp \
        "${COOKIE_ARGS[@]}" "${EXTRA[@]}" "${SECT[@]}" \
        --no-playlist --retries 10 --fragment-retries 10 --retry-sleep 3 \
        --concurrent-fragments 4 \
        --sleep-requests 1 --min-sleep-interval 1 --max-sleep-interval 4 \
        -f "$FMT" -S "vcodec:h264,res,fps" --merge-output-format mp4 \
        --print-to-file '%(title)s' "$WORK_DIR/title.txt" \
        -o "$VIDEO_OUT" "$URL" 1>&2; do
  attempt=$((attempt + 1))
  if [ "$attempt" -ge 3 ]; then echo "[download] failed after $attempt attempts" >&2; exit 1; fi
  echo "[download] transient error, retry $attempt..." >&2
  sleep 8
done

VIDEO_FILE="$(ls "$WORK_DIR"/video.* | grep -viE 'title|\.wav$' | head -n1)"
if [ "${VIDEO_FILE##*.}" != "mp4" ]; then
  ffmpeg -nostdin -y -i "$VIDEO_FILE" -c:v libx264 -c:a aac "$WORK_DIR/video.mp4" 1>&2
  VIDEO_FILE="$WORK_DIR/video.mp4"
fi

# --- 6. audio for whisper + probe metadata ---------------------------------
log "extracting 16kHz mono WAV for transcription …"
AUDIO_FILE="$WORK_DIR/audio.wav"
ffmpeg -nostdin -y -i "$VIDEO_FILE" -vn -ac 1 -ar 16000 "$AUDIO_FILE" 1>&2

WH="$(ffprobe -v error -select_streams v:0 -show_entries stream=width,height -of csv=p=0 "$VIDEO_FILE" | head -n1)"
WIDTH="${WH%%,*}"; HEIGHT="${WH##*,}"
DURATION="$(ffprobe -v error -show_entries format=duration -of csv=p=0 "$VIDEO_FILE" | cut -d. -f1)"
TITLE="$(head -n1 "$WORK_DIR/title.txt" 2>/dev/null || echo '')"
log "downloaded ${WIDTH:-?}x${HEIGHT:-?}, ${DURATION:-?}s -> $VIDEO_FILE"

python3 - "$JOB_ID" "$WORK_DIR" "$DOMAIN" "$QUALITY" "$VIDEO_FILE" "$AUDIO_FILE" \
              "${WIDTH:-0}" "${HEIGHT:-0}" "${DURATION:-0}" "$TITLE" <<'PY'
import json, sys
(job_id, work_dir, domain, quality, video, audio,
 width, height, duration, title) = sys.argv[1:11]
print(json.dumps({
    "job_id": job_id, "work_dir": work_dir, "domain": domain, "quality": quality,
    "video": video, "audio": audio,
    "width": int(width or 0), "height": int(height or 0),
    "duration": int(duration or 0), "title": title,
}, ensure_ascii=False))
PY
