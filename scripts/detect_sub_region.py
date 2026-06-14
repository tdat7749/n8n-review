#!/usr/bin/env python3
"""detect_sub_region.py <video.mp4> [out.json]

Uses Gemini Vision to locate the burned-in Chinese subtitle band in a video.
The subtitle position is constant across a video, so we sample a few frames,
ask Gemini once for the tight bounding box, and cache it (region.json). This is
fully automatic — no manual region picking — which is what an unattended
pipeline needs.

Prints JSON: {"present": bool, "x":..,"y":..,"w":..,"h":..}  (normalized 0..1)

Env: GEMINI_API_KEYS / GEMINI_API_KEY (see gemini.py), optional GEMINI_MODEL.
"""
import base64
import json
import os
import subprocess
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import gemini  # noqa: E402
from pipelog import log  # noqa: E402


def probe_duration(path):
    out = subprocess.check_output(
        ["ffprobe", "-v", "error", "-show_entries", "format=duration",
         "-of", "csv=p=0", path], stdin=subprocess.DEVNULL)
    try:
        return float(out.decode().strip())
    except ValueError:
        return 0.0


def grab_frames(video, n=6, width=960):
    dur = probe_duration(video)
    tmp = tempfile.mkdtemp(prefix="frames_")
    paths = []
    # sample widely; some frames may be between captions, that's fine
    fracs = [0.12, 0.28, 0.42, 0.55, 0.7, 0.85][:n] or [0.5]
    for i, fr in enumerate(fracs):
        t = max(0.0, dur * fr)
        p = os.path.join(tmp, f"f{i}.jpg")
        subprocess.run(
            ["ffmpeg", "-nostdin", "-y", "-loglevel", "error", "-ss", f"{t:.2f}",
             "-i", video, "-frames:v", "1", "-vf", f"scale={width}:-1", p],
            check=True, stdin=subprocess.DEVNULL)
        if os.path.exists(p):
            paths.append(p)
    return paths


def detect(video):
    frames = grab_frames(video)
    if not frames:
        return {"present": False}
    log(f"sampled {len(frames)} frame(s); asking Gemini Vision for the hardsub band")

    parts = []
    for p in frames:
        with open(p, "rb") as f:
            b64 = base64.b64encode(f.read()).decode()
        parts.append({"inline_data": {"mime_type": "image/jpeg", "data": b64}})
    parts.append({"text": (
        "These frames are from the SAME Chinese short video. Look CAREFULLY at "
        "the bottom third of each frame. It very likely has burned-in Chinese "
        "subtitle/caption text (hardcoded). The caption can be SHORT (just a few "
        "Chinese characters) and fairly small. If ANY frame shows Chinese caption "
        "text near the bottom, set present=true. Report only the VERTICAL band of "
        "that caption line as normalized [0,1]: y=top edge, h=height (assume it "
        "spans full width). Give a tight band around the text with a tiny margin. "
        "Set present=false ONLY if none of the frames show any Chinese caption "
        "text. Ignore corner logos/watermarks."
    )})

    payload = {
        "contents": [{"parts": parts}],
        "generationConfig": {
            "temperature": 0.0,
            "responseMimeType": "application/json",
            "responseSchema": {
                "type": "OBJECT",
                "properties": {
                    "present": {"type": "BOOLEAN"},
                    "y": {"type": "NUMBER"}, "h": {"type": "NUMBER"},
                },
                "required": ["present"],
            },
        },
    }
    resp = gemini.call(payload, tag="detect sub-region")
    obj = json.loads(resp["candidates"][0]["content"]["parts"][0]["text"])
    if not obj.get("present"):
        log("no Chinese hardsub band detected")
        return {"present": False}

    def c(v):
        return max(0.0, min(1.0, float(v)))
    # Full-width band at the detected vertical position (robust: captions are
    # centered with varying width, so cover the whole line). Pad vertically.
    y = c(obj.get("y", 0.82))
    h = c(obj.get("h", 0.10))
    pad = 0.02
    y2 = c(y - pad)
    h2 = min(c(h + 2 * pad + (y - y2)), 1 - y2)
    log(f"hardsub band: y={round(y2,4)} h={round(h2,4)} (full width)")
    return {"present": True, "x": 0.0, "y": round(y2, 4),
            "w": 1.0, "h": round(h2, 4)}


def main():
    if len(sys.argv) < 2:
        sys.exit("usage: detect_sub_region.py <video.mp4> [out.json]")
    region = detect(sys.argv[1])
    if len(sys.argv) >= 3:
        with open(sys.argv[2], "w", encoding="utf-8") as f:
            json.dump(region, f)
    print(json.dumps(region, ensure_ascii=False))


if __name__ == "__main__":
    main()
