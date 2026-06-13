#!/usr/bin/env python3
"""dub_and_render.py <video.mp4> <vi.srt> <out.mp4> [options]

Builds the final video:
  1. Synthesises a Vietnamese voice clip per subtitle segment (edge-tts, free).
  2. Time-stretches each clip to fit its time slot (so voice stays in sync).
  3. Places every clip at its absolute start time and mixes it over the
     original audio (ducked to a low background volume by default).
  4. Burns the Vietnamese subtitles into the video and muxes the new audio.

Options:
  --voice NAME        edge-tts voice (default $TTS_VOICE or vi-VN-HoaiMyNeural)
  --orig-volume F     original audio level under the voice (default $ORIG_AUDIO_VOLUME or 0.12)
  --mute-original     drop original audio entirely (sets orig-volume to 0)
  --font NAME         subtitle font (default "Noto Sans"; must cover Vietnamese)

Prints the output path on stdout.
"""
import argparse
import math
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor, as_completed

SRT_TIME = re.compile(r"(\d+):(\d+):(\d+)[,.](\d+)\s*-->\s*(\d+):(\d+):(\d+)[,.](\d+)")


def run(cmd):
    """Run a command, sending its chatter to stderr; raise on failure.
    stdin=DEVNULL so ffmpeg never swallows the caller's stdin."""
    subprocess.run(cmd, check=True, stdout=sys.stderr, stderr=sys.stderr,
                   stdin=subprocess.DEVNULL)


def probe_duration(path: str) -> float:
    out = subprocess.check_output(
        ["ffprobe", "-v", "error", "-show_entries", "format=duration",
         "-of", "csv=p=0", path],
        stdin=subprocess.DEVNULL,
    )
    try:
        return float(out.decode().strip())
    except ValueError:
        return 0.0


def parse_srt(path: str):
    """Return list of dicts: {start, end, text} in seconds."""
    with open(path, encoding="utf-8") as f:
        blocks = re.split(r"\n\s*\n", f.read().strip())
    segs = []
    for b in blocks:
        lines = [l for l in b.splitlines() if l.strip()]
        if len(lines) < 2:
            continue
        m = SRT_TIME.search(b)
        if not m:
            continue
        h1, m1, s1, ms1, h2, m2, s2, ms2 = map(int, m.groups())
        start = h1 * 3600 + m1 * 60 + s1 + ms1 / 1000.0
        end = h2 * 3600 + m2 * 60 + s2 + ms2 / 1000.0
        # text = everything after the timestamp line
        ti = next(i for i, l in enumerate(lines) if "-->" in l)
        text = " ".join(lines[ti + 1:]).strip()
        if text and end > start:
            segs.append({"start": start, "end": end, "text": text})
    return segs


def atempo_chain(rate: float) -> str:
    """ffmpeg atempo accepts 0.5-2.0; chain factors to reach `rate`."""
    rate = max(0.5, min(rate, 3.0))
    factors = []
    r = rate
    while r > 2.0:
        factors.append(2.0)
        r /= 2.0
    while r < 0.5:
        factors.append(0.5)
        r /= 0.5
    factors.append(r)
    return ",".join(f"atempo={f:.4f}" for f in factors)


def make_burn_srt(src_srt, dst_srt, uppercase):
    """Copy an SRT for burning, optionally uppercasing only the text lines
    (timestamps untouched). Keeps the TTS text separate/original."""
    with open(src_srt, encoding="utf-8") as f:
        blocks = re.split(r"\n\s*\n", f.read().strip())
    out = []
    for b in blocks:
        lines = b.splitlines()
        ti = next((i for i, l in enumerate(lines) if "-->" in l), None)
        if ti is None:
            continue
        head = lines[: ti + 1]
        text = " ".join(l for l in lines[ti + 1:] if l.strip())
        if uppercase:
            text = text.upper()
        out.append("\n".join(head + [text]))
    with open(dst_srt, "w", encoding="utf-8") as f:
        f.write("\n\n".join(out) + "\n")


def synth_segment(text: str, voice: str, mp3_path: str, retries: int = 5):
    """edge-tts intermittently returns 'NoAudioReceived' from the MS endpoint;
    retry with backoff and verify the file actually has bytes."""
    last_err = None
    for attempt in range(1, retries + 1):
        try:
            subprocess.run(
                ["edge-tts", "--voice", voice, "--text", text, "--write-media", mp3_path],
                check=True, stdout=sys.stderr, stderr=sys.stderr,
                stdin=subprocess.DEVNULL,
            )
            if os.path.exists(mp3_path) and os.path.getsize(mp3_path) > 0:
                return
            last_err = "empty audio file"
        except subprocess.CalledProcessError as e:
            last_err = str(e)
        time.sleep(min(2 * attempt, 8))
    # All retries failed -> emit a short silence so ONE bad segment never kills
    # the whole render (critical for unattended runs).
    print(f"[warn] edge-tts gave up ({last_err}) on {text[:40]!r}; using silence",
          file=sys.stderr)
    subprocess.run(["ffmpeg", "-nostdin", "-y", "-f", "lavfi",
                    "-i", "anullsrc=r=24000:cl=mono", "-t", "0.6", mp3_path],
                   check=True, stdout=sys.stderr, stderr=sys.stderr, stdin=subprocess.DEVNULL)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("video")
    ap.add_argument("srt")
    ap.add_argument("out")
    ap.add_argument("--voice", default=os.environ.get("TTS_VOICE", "vi-VN-HoaiMyNeural"))
    ap.add_argument("--orig-volume", type=float,
                    default=float(os.environ.get("ORIG_AUDIO_VOLUME", "0.06")))
    ap.add_argument("--mute-original", action="store_true")
    ap.add_argument("--font", default=os.environ.get("SUB_FONT", "Be Vietnam Pro"))
    # Uppercase the burned subtitle text (matches the review-style look). Does
    # NOT affect the TTS text. Toggle with SUB_UPPERCASE / --no-uppercase.
    _upper_default = os.environ.get("SUB_UPPERCASE", "1") == "1"
    ap.add_argument("--uppercase", dest="upper", action="store_true", default=_upper_default)
    ap.add_argument("--no-uppercase", dest="upper", action="store_false")
    # Blur out the source's burned-in (Chinese) subtitle region (detected by
    # detect_sub_region.py). Pass normalized "x,y,w,h"; empty = no cover.
    ap.add_argument("--cover-region", default="",
                    help="normalized 'x,y,w,h' of the Chinese subtitle area to blur")
    # When rendering one part of a split video, trim the source to [start,end].
    # The provided SRT must already be rebased to part-local (0-based) time.
    ap.add_argument("--start", type=float, default=None)
    ap.add_argument("--end", type=float, default=None)
    args = ap.parse_args()

    orig_vol = 0.0 if args.mute_original else args.orig_volume
    segs = parse_srt(args.srt)
    if not segs:
        sys.exit("no subtitle segments parsed from " + args.srt)

    # Source-trim options applied to the video input (and only the video input).
    trimming = args.start is not None and args.end is not None
    window = (args.end - args.start) if trimming else None
    video_in = (["-ss", f"{args.start:.3f}", "-i", args.video, "-t", f"{window:.3f}"]
                if trimming else ["-i", args.video])

    # Keep all intermediates in a private temp dir (NOT next to the output file,
    # so the per-video output folder stays clean); removed at the end.
    tmp_root = tempfile.mkdtemp(prefix="render_")
    tts_dir = os.path.join(tmp_root, "tts")
    os.makedirs(tts_dir, exist_ok=True)

    # --- 1+2. synth each segment and fit it to its slot (IN PARALLEL) -------
    # edge-tts is network-bound, so doing segments one-by-one is the slowest
    # part. Run a thread pool (default 8) — huge speedup on long videos.
    def synth_and_fit(i, seg):
        raw_mp3 = os.path.join(tts_dir, f"seg_{i:04d}.mp3")
        synth_segment(seg["text"], args.voice, raw_mp3)
        dur = probe_duration(raw_mp3)
        slot = seg["end"] - seg["start"]
        fitted = os.path.join(tts_dir, f"seg_{i:04d}.wav")
        af = "aresample=48000"
        if dur > slot > 0:  # too long -> speed up to fit
            af = f"{atempo_chain(dur / slot)},aresample=48000"
        run(["ffmpeg", "-nostdin", "-y", "-i", raw_mp3, "-af", af, fitted])
        return seg["start"], fitted

    workers = max(1, int(os.environ.get("TTS_CONCURRENCY", "8")))
    clips = [None] * len(segs)  # keep original order
    with ThreadPoolExecutor(max_workers=workers) as ex:
        futs = {ex.submit(synth_and_fit, i, seg): i for i, seg in enumerate(segs)}
        for fut in as_completed(futs):
            clips[futs[fut]] = fut.result()

    # --- 3. mix voice clips over (ducked) original audio --------------------
    # When trimming, the mix canvas is the part length, not the whole source.
    video_dur = window if trimming else probe_duration(args.video)
    inputs = list(video_in)
    for _, wav in clips:
        inputs += ["-i", wav]

    # Pad original audio to full video length so the mix never gets truncated.
    fc = [f"[0:a]volume={orig_vol},apad,atrim=0:{video_dur:.3f},asetpts=N/SR/TB[bg]"]
    labels = ["[bg]"]
    for idx, (start, _wav) in enumerate(clips, start=1):
        delay_ms = int(round(start * 1000))
        fc.append(f"[{idx}:a]adelay={delay_ms}:all=1[v{idx}]")
        labels.append(f"[v{idx}]")
    fc.append(
        "".join(labels)
        + f"amix=inputs={len(labels)}:normalize=0:dropout_transition=0,"
          "dynaudnorm[mix]"
    )
    mixed = os.path.join(tmp_root, "mixed.m4a")
    run(["ffmpeg", "-y", *inputs,
         "-filter_complex", ";".join(fc),
         "-map", "[mix]", "-c:a", "aac", "-b:a", "192k", mixed])

    # --- 4. (optional) cover original hardsubs, burn VI subtitles, mux audio --
    # Parse the cover region; if valid, BLUR that exact area (frosted look,
    # no solid black) to erase the Chinese hardsub, then draw VI subs on top.
    region = None
    try:
        rx, ry, rw, rh = (float(v) for v in args.cover_region.split(","))
        if rw > 0 and rh > 0:
            region = (rx, ry, rw, rh)
    except (ValueError, AttributeError):
        region = None

    # Place the Vietnamese subtitle ONTO the blurred band: libass scales MarginV
    # in a 288px script space, so MarginV ~= distance(px) from the bottom edge to
    # the band's bottom -> the text sits inside the frosted area, not below it.
    if region:
        _, ry, _, rh = region
        margin_v = max(8, round((1.0 - (ry + rh)) * 288) + 8)
    else:
        margin_v = 28
    # Bold + italic + thick black outline, white fill — the "review" caption look.
    style = (f"Fontname={args.font},FontSize=20,Bold=1,Italic=1,"
             "PrimaryColour=&H00FFFFFF,OutlineColour=&H00000000,"
             f"BorderStyle=1,Outline=4,Shadow=1,Alignment=2,MarginV={margin_v}")
    burn_srt = os.path.join(tmp_root, "burn.srt")
    make_burn_srt(args.srt, burn_srt, args.upper)
    srt_for_filter = burn_srt.replace("\\", "/").replace(":", r"\:")
    subs = f"subtitles='{srt_for_filter}':force_style='{style}'"

    if region:
        rx, ry, rw, rh = region
        sigma = os.environ.get("SUB_BLUR_SIGMA", "24")
        fc_v = (
            f"[0:v]crop=iw*{rw}:ih*{rh}:iw*{rx}:ih*{ry},"
            f"gblur=sigma={sigma}:steps=3[cb];"
            f"[0:v][cb]overlay=x=W*{rx}:y=H*{ry}[bg];"
            f"[bg]{subs}[v]"
        )
    else:
        fc_v = f"[0:v]{subs}[v]"

    run(["ffmpeg", "-y", *video_in, "-i", mixed,
         "-filter_complex", fc_v,
         "-map", "[v]", "-map", "1:a",
         "-c:v", "libx264", "-preset", "medium", "-crf", "18",
         "-c:a", "aac", "-b:a", "192k",
         "-movflags", "+faststart", "-shortest", args.out])

    shutil.rmtree(tmp_root, ignore_errors=True)
    print(args.out)


if __name__ == "__main__":
    main()
