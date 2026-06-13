#!/usr/bin/env python3
"""build_vi_srt.py <zh.srt> <translations.json> <out_vi.srt>

Standalone helper for CLI testing (the n8n Code node does the same thing).
translations.json is a list like: [{"index": 1, "vi": "..."}, ...]
Rebuilds an SRT reusing the original timestamps, swapping in Vietnamese text.
Prints the output path.
"""
import json
import re
import sys

SRT_TIME = re.compile(r"\d+:\d+:\d+[,.]\d+\s*-->\s*\d+:\d+:\d+[,.]\d+")


def main():
    if len(sys.argv) != 4:
        sys.exit("usage: build_vi_srt.py <zh.srt> <translations.json> <out_vi.srt>")
    zh_path, tr_path, out_path = sys.argv[1:4]

    with open(tr_path, encoding="utf-8") as f:
        trans = {int(o["index"]): o["vi"] for o in json.load(f)}

    with open(zh_path, encoding="utf-8") as f:
        blocks = re.split(r"\n\s*\n", f.read().strip())

    out_blocks = []
    for b in blocks:
        lines = b.splitlines()
        if len(lines) < 2:
            continue
        idx = int(lines[0])
        time_line = next((l for l in lines if SRT_TIME.search(l)), None)
        if not time_line:
            continue
        vi = trans.get(idx) or " ".join(lines[2:]).strip()
        out_blocks.append(f"{idx}\n{time_line}\n{vi}")

    with open(out_path, "w", encoding="utf-8") as f:
        f.write("\n\n".join(out_blocks) + "\n")
    print(out_path)


if __name__ == "__main__":
    main()
