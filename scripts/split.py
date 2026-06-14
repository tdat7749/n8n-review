#!/usr/bin/env python3
"""split.py <vi.srt> <total_duration_seconds> <work_dir>

Decides how to cut a long video into ~10-11 minute parts and writes a rebased
SRT per part (timestamps shifted so each part starts at 0). Cuts always land on
subtitle (sentence) boundaries so a line is never split across parts.

Parts are balanced: num_parts = ceil(total / target), each ~equal length and
<= the max. A short video (<= max) yields a single part covering [0, total].

Env
  SPLIT_TARGET_SECONDS  default 630  (10.5 min) — desired part length
  SPLIT_MAX_SECONDS     default 660  (11 min)   — split only if longer than this

Prints a JSON array to stdout:
  [{"part":1,"total_parts":N,"start":0.0,"end":631.2,"srt":"/path/vi.part1.srt"}, ...]
"""
import json
import math
import os
import re
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from pipelog import log  # noqa: E402

SRT_TIME = re.compile(
    r"(\d+):(\d+):(\d+)[,.](\d+)\s*-->\s*(\d+):(\d+):(\d+)[,.](\d+)"
)
TARGET = float(os.environ.get("SPLIT_TARGET_SECONDS", "630"))
MAXLEN = float(os.environ.get("SPLIT_MAX_SECONDS", "660"))


def fmt_ts(t: float) -> str:
    if t < 0:
        t = 0.0
    h = int(t // 3600)
    m = int((t % 3600) // 60)
    s = int(t % 60)
    ms = int(round((t - int(t)) * 1000))
    if ms == 1000:
        s += 1
        ms = 0
    return f"{h:02d}:{m:02d}:{s:02d},{ms:03d}"


def parse_srt(path):
    with open(path, encoding="utf-8") as f:
        blocks = re.split(r"\n\s*\n", f.read().strip())
    segs = []
    for b in blocks:
        m = SRT_TIME.search(b)
        if not m:
            continue
        g = list(map(int, m.groups()))
        start = g[0] * 3600 + g[1] * 60 + g[2] + g[3] / 1000.0
        end = g[4] * 3600 + g[5] * 60 + g[6] + g[7] / 1000.0
        lines = b.splitlines()
        ti = next(i for i, l in enumerate(lines) if "-->" in l)
        text = " ".join(l for l in lines[ti + 1:] if l.strip()).strip()
        if text and end > start:
            segs.append({"start": start, "end": end, "text": text})
    return segs


def write_part_srt(path, segs, offset):
    """Write segs with timestamps rebased by -offset, renumbered from 1."""
    with open(path, "w", encoding="utf-8") as f:
        for i, s in enumerate(segs, 1):
            f.write(f"{i}\n{fmt_ts(s['start'] - offset)} --> "
                    f"{fmt_ts(s['end'] - offset)}\n{s['text']}\n\n")


def main():
    if len(sys.argv) != 4:
        sys.exit("usage: split.py <vi.srt> <total_duration> <work_dir>")
    srt_path, total, work_dir = sys.argv[1], float(sys.argv[2]), sys.argv[3]
    segs = parse_srt(srt_path)
    if not segs:
        sys.exit("no segments in " + srt_path)

    # Short enough -> single part.
    if total <= MAXLEN or len(segs) < 2:
        log(f"{total:.0f}s <= max {MAXLEN:.0f}s -> 1 part")
        out_srt = os.path.join(work_dir, "vi.part1.srt")
        write_part_srt(out_srt, segs, 0.0)
        print(json.dumps([{
            "part": 1, "total_parts": 1, "start": 0.0, "end": round(total, 3),
            "srt": out_srt,
        }], ensure_ascii=False))
        return

    num = max(2, math.ceil(total / TARGET))
    ideal = total / num
    log(f"{total:.0f}s -> {num} parts (~{ideal:.0f}s each, target {TARGET:.0f}s)")

    parts = []
    cur, part_start = [], 0.0
    for seg in segs:
        cur.append(seg)
        target_end = ideal * (len(parts) + 1)
        if seg["end"] >= target_end and len(parts) < num - 1 and cur:
            parts.append((part_start, seg["end"], cur))
            part_start, cur = seg["end"], []
    if cur:  # final part runs to the end of the video
        parts.append((part_start, total, cur))

    result = []
    total_parts = len(parts)
    for i, (start, end, psegs) in enumerate(parts, 1):
        out_srt = os.path.join(work_dir, f"vi.part{i}.srt")
        write_part_srt(out_srt, psegs, start)
        result.append({
            "part": i, "total_parts": total_parts,
            "start": round(start, 3), "end": round(end, 3), "srt": out_srt,
        })
    print(json.dumps(result, ensure_ascii=False))


if __name__ == "__main__":
    main()
