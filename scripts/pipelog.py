#!/usr/bin/env python3
"""pipelog.py — tiny shared logging helper for the pipeline scripts.

Every stage logs to STDERR (stdout is reserved for machine-readable output paths,
which process.py parses). Lines are timestamped and tagged with the calling
script so a long unattended run — or the captured n8n Execute Command output —
reads clearly:

    [2026-06-14 13:05:01] [translate_srt] starting…

Import pattern (matches how process.py imports tracker):
    import os, sys
    sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
    from pipelog import log, banner, Timer
"""
import os
import sys
import time
from datetime import datetime

# Tag = the importing script's filename (e.g. "translate_srt"), resolved once.
try:
    _TAG = os.path.splitext(os.path.basename(sys.argv[0]))[0] or "pipe"
except Exception:  # noqa: BLE001
    _TAG = "pipe"


def _ts() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def log(*parts, tag: str = None) -> None:
    """Timestamped line to stderr (flushed)."""
    msg = " ".join(str(p) for p in parts)
    print(f"[{_ts()}] [{tag or _TAG}] {msg}", file=sys.stderr, flush=True)


def banner(msg: str, tag: str = None) -> None:
    """A visually distinct stage header, to stderr."""
    line = "─" * max(8, min(60, len(msg) + 4))
    print(f"[{_ts()}] [{tag or _TAG}] ┌{line}", file=sys.stderr, flush=True)
    print(f"[{_ts()}] [{tag or _TAG}] │ {msg}", file=sys.stderr, flush=True)
    print(f"[{_ts()}] [{tag or _TAG}] └{line}", file=sys.stderr, flush=True)


def human(seconds: float) -> str:
    seconds = int(round(seconds))
    h, rem = divmod(seconds, 3600)
    m, s = divmod(rem, 60)
    if h:
        return f"{h}h{m:02d}m{s:02d}s"
    if m:
        return f"{m}m{s:02d}s"
    return f"{s}s"


class Timer:
    """Context manager that logs how long a labelled block took.

        with Timer("transcribe"):
            ...
    -> "[..] [tag] ▶ transcribe" then "[..] [tag] ✓ transcribe (done in 3m12s)"
    """

    def __init__(self, label: str, tag: str = None):
        self.label = label
        self.tag = tag
        self.t0 = None

    def __enter__(self):
        self.t0 = time.time()
        log(f"▶ {self.label}", tag=self.tag)
        return self

    def __exit__(self, exc_type, exc, tb):
        dt = human(time.time() - self.t0)
        if exc_type is None:
            log(f"✓ {self.label} (done in {dt})", tag=self.tag)
        else:
            log(f"✗ {self.label} (failed after {dt})", tag=self.tag)
        return False
