#!/usr/bin/env python3
"""transcribe.py <audio.wav> <out.srt> [model]

Chinese speech -> timestamped SRT using faster-whisper (runs locally, free).
Model defaults to $WHISPER_MODEL or "medium". CPU int8 is fine for short clips.

Prints the output SRT path on stdout.
"""
import os
import sys
from faster_whisper import WhisperModel


def fmt_ts(t: float) -> str:
    h = int(t // 3600)
    m = int((t % 3600) // 60)
    s = int(t % 60)
    ms = int(round((t - int(t)) * 1000))
    if ms == 1000:  # rounding guard
        s += 1
        ms = 0
    return f"{h:02d}:{m:02d}:{s:02d},{ms:03d}"


def main() -> None:
    if len(sys.argv) < 3:
        sys.exit("usage: transcribe.py <audio.wav> <out.srt> [model]")
    audio, out_srt = sys.argv[1], sys.argv[2]
    model_size = sys.argv[3] if len(sys.argv) > 3 else os.environ.get("WHISPER_MODEL", "medium")

    # GPU when WHISPER_DEVICE=cuda (needs the CUDA/cuDNN image); else fast CPU.
    # On an RTX 3060 Ti (8GB) you can run large-v3 in float16 ~10-30x faster.
    device = os.environ.get("WHISPER_DEVICE", "cpu").lower()
    if device == "cuda":
        compute = os.environ.get("WHISPER_COMPUTE", "float16")
        model = WhisperModel(model_size, device="cuda", compute_type=compute)
    else:
        threads = int(os.environ.get("WHISPER_THREADS", "8"))
        model = WhisperModel(model_size, device="cpu", compute_type="int8",
                             cpu_threads=threads)

    segments, _info = model.transcribe(
        audio,
        language="zh",
        vad_filter=True,                       # drop long silences -> cleaner segments
        vad_parameters={"min_silence_duration_ms": 500},
        beam_size=5,
    )

    with open(out_srt, "w", encoding="utf-8") as f:
        for i, seg in enumerate(segments, start=1):
            text = seg.text.strip()
            if not text:
                continue
            f.write(f"{i}\n{fmt_ts(seg.start)} --> {fmt_ts(seg.end)}\n{text}\n\n")

    print(out_srt)


if __name__ == "__main__":
    main()
