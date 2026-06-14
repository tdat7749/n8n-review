#!/usr/bin/env python3
"""gemini.py — one place every Gemini API call goes through.

Why this exists
---------------
The free tier of gemini-2.5-flash allows only a handful of requests PER DAY per
API key (we observed ~20). A long video needs many translate requests, so we:

  * load MULTIPLE keys and ROTATE to the next one when a key hits its daily quota,
  * keep a persistent per-key daily request count (resets at ~midnight US Pacific,
    when Google resets the quota) so we can estimate remaining budget, and
  * distinguish the 429 *type* from the error body's quotaId:
        - "...PerDay..."   -> the key is out for today  -> rotate to the next key
        - "...PerMinute..."/token-rate -> transient     -> wait retryDelay, retry
        - 5xx / network                                 -> backoff, retry same key
  * raise QuotaExhausted when ALL keys are out for the day, so the caller can
    checkpoint and resume later instead of crashing.

The local daily counts are an ESTIMATE used for planning/logging; the live 429
(by quotaId) is the ground truth that actually triggers rotation.

Keys are loaded (first non-empty wins, all combined):
  GEMINI_API_KEYS   comma / whitespace / newline separated
  GEMINI_API_KEY    single (back-compat)
  $GEMINI_KEYS_FILE or scripts/gemini_keys.txt   one per line (# comments ok)
"""
import hashlib
import json
import math
import os
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from pipelog import log  # noqa: E402

MODEL = os.environ.get("GEMINI_MODEL", "gemini-2.5-flash")
ENDPOINT = "https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent?key={key}"

USAGE_DB = os.environ.get("GEMINI_USAGE_DB", "/data/state/gemini_usage.json")
RPD_PER_KEY = int(os.environ.get("GEMINI_RPD_PER_KEY", "20"))      # daily requests/key (free tier)
RPM_PER_KEY = int(os.environ.get("GEMINI_RPM_PER_KEY", "10"))      # requests/min/key -> pacing
# Quota resets at midnight US Pacific; approximate with a fixed UTC offset so we
# don't depend on the tz database being present in the slim image.
RESET_UTC_OFFSET = int(os.environ.get("GEMINI_RESET_UTC_OFFSET", "-8"))

# --- batch-sizing algorithm knobs (see compute_batch_size) -----------------
MAX_OUTPUT_TOKENS = int(os.environ.get("TRANSLATE_MAX_OUTPUT_TOKENS", "65536"))
TOKEN_SAFETY = float(os.environ.get("TRANSLATE_TOKEN_SAFETY", "0.8"))
EST_TOKENS_PER_SEG = float(os.environ.get("TRANSLATE_EST_TOKENS_PER_SEG", "55"))
BATCH_CAP = int(os.environ.get("TRANSLATE_BATCH_CAP", "600"))


class QuotaExhausted(Exception):
    """Raised when every key has hit its per-day quota — caller should checkpoint."""


class GeminiError(Exception):
    """Non-retryable hard error (bad request, auth, etc.)."""


# --- key loading -----------------------------------------------------------
def _split(s):
    out = []
    for chunk in s.replace("\n", ",").replace(" ", ",").split(","):
        c = chunk.strip()
        if c and not c.startswith("#"):
            out.append(c)
    return out


def load_keys():
    keys = []
    if os.environ.get("GEMINI_API_KEYS"):
        keys = _split(os.environ["GEMINI_API_KEYS"])
    elif os.environ.get("GEMINI_API_KEY"):
        keys = _split(os.environ["GEMINI_API_KEY"])
    else:
        path = os.environ.get("GEMINI_KEYS_FILE",
                              os.path.join(os.path.dirname(os.path.abspath(__file__)), "gemini_keys.txt"))
        if os.path.isfile(path):
            with open(path, encoding="utf-8") as f:
                keys = _split(f.read())
    # de-dupe, preserve order
    seen, uniq = set(), []
    for k in keys:
        if k not in seen:
            seen.add(k); uniq.append(k)
    if not uniq:
        sys.exit("[gemini] no API keys (set GEMINI_API_KEYS or GEMINI_API_KEY)")
    return uniq


def _fp(key):
    return hashlib.sha1(key.encode()).hexdigest()[:8]


def _today():
    return (datetime.now(timezone.utc) + timedelta(hours=RESET_UTC_OFFSET)).strftime("%Y-%m-%d")


# --- usage persistence -----------------------------------------------------
def _load_usage():
    try:
        with open(USAGE_DB, encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, ValueError):
        data = {}
    if data.get("date") != _today():            # new day -> reset all counts
        data = {"date": _today(), "keys": {}}
    data.setdefault("keys", {})
    return data


def _save_usage(data):
    try:
        os.makedirs(os.path.dirname(USAGE_DB) or ".", exist_ok=True)
        tmp = USAGE_DB + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(data, f)
        os.replace(tmp, USAGE_DB)
    except OSError as e:
        log(f"[gemini] WARN could not persist usage ({e}); counting in-memory only")


def _entry(data, key):
    return data["keys"].setdefault(_fp(key), {"count": 0, "exhausted": False})


def budget_remaining(keys=None):
    """Estimated translate/detect requests left today across all keys."""
    keys = keys or load_keys()
    data = _load_usage()
    total = 0
    for k in keys:
        e = _entry(data, k)
        total += 0 if e["exhausted"] else max(0, RPD_PER_KEY - e["count"])
    return total


# --- batch-sizing algorithm ------------------------------------------------
def compute_batch_size():
    """Largest segments-per-request that keeps the JSON answer safely under the
    model's output-token limit — so a whole video is the FEWEST requests possible
    (to conserve the daily quota) without truncating. Hard-capped by BATCH_CAP."""
    by_tokens = int((MAX_OUTPUT_TOKENS * TOKEN_SAFETY) / max(1.0, EST_TOKENS_PER_SEG))
    return max(1, min(BATCH_CAP, by_tokens))


def plan_requests(num_segments):
    b = compute_batch_size()
    return b, math.ceil(num_segments / b) if num_segments else 0


# --- the call --------------------------------------------------------------
_last_call = {}   # fingerprint -> monotonic time of last request (RPM pacing)


def _pace(key):
    if RPM_PER_KEY <= 0:
        return
    min_interval = 60.0 / RPM_PER_KEY
    last = _last_call.get(_fp(key))
    if last is not None:
        wait = min_interval - (time.monotonic() - last)
        if wait > 0:
            time.sleep(wait)
    _last_call[_fp(key)] = time.monotonic()


def _retry_delay(body, default):
    """Pull RetryInfo.retryDelay (e.g. '30s') from a 429 body, capped at 60s."""
    try:
        for d in body["error"]["details"]:
            if d.get("@type", "").endswith("RetryInfo"):
                return min(60.0, float(str(d["retryDelay"]).rstrip("s")))
    except (KeyError, TypeError, ValueError):
        pass
    return default


def _is_per_day(body):
    try:
        for d in body["error"]["details"]:
            for v in d.get("violations", []):
                if "PerDay" in v.get("quotaId", ""):
                    return True
    except (KeyError, TypeError):
        pass
    return False


def _is_bad_key(code, body):
    """True if the key itself is invalid/expired/forbidden (rotate past it),
    as opposed to a malformed request (which would fail on every key)."""
    if code == 403:
        return True
    if code in (400, 401):
        raw = json.dumps(body)
        return "API_KEY_INVALID" in raw or "PERMISSION_DENIED" in raw
    return False


def call(payload, tag="", model=None):
    """POST a generateContent payload, rotating keys on per-day quota. Returns the
    parsed response dict. Raises QuotaExhausted if all keys are out for today."""
    model = model or MODEL
    keys = load_keys()
    data = _load_usage()
    body_bytes = json.dumps(payload).encode()
    bad = 0   # keys rejected as invalid/expired this call

    for ki, key in enumerate(keys, start=1):
        e = _entry(data, key)
        if e["exhausted"]:
            continue
        url = ENDPOINT.format(model=model, key=key)
        for attempt in range(1, 6):
            _pace(key)
            try:
                req = urllib.request.Request(
                    url, data=body_bytes,
                    headers={"Content-Type": "application/json"}, method="POST")
                with urllib.request.urlopen(req) as r:
                    resp = json.loads(r.read().decode())
                e["count"] += 1
                _save_usage(data)
                log(f"[gemini] key #{ki} (used {e['count']}/{RPD_PER_KEY}) {tag}".rstrip())
                return resp
            except urllib.error.HTTPError as ex:
                raw = ex.read().decode("utf-8", "replace")
                try:
                    jbody = json.loads(raw)
                except ValueError:
                    jbody = {}
                if ex.code == 429:
                    if _is_per_day(jbody):
                        e["exhausted"] = True
                        e["count"] = max(e["count"], RPD_PER_KEY)
                        _save_usage(data)
                        log(f"[gemini] key #{ki} DAILY quota exhausted -> rotating")
                        break  # next key
                    delay = _retry_delay(jbody, min(5 * attempt, 30))
                    log(f"[gemini] key #{ki} rate-limited (per-minute); waiting {delay:.0f}s")
                    time.sleep(delay)
                    continue
                if ex.code in (500, 503) and attempt < 5:
                    log(f"[gemini] key #{ki} HTTP {ex.code}; retry {attempt}")
                    time.sleep(min(5 * attempt, 30))
                    continue
                if _is_bad_key(ex.code, jbody):
                    log(f"[gemini] key #{ki} rejected (invalid/expired) -> skipping")
                    bad += 1
                    break  # next key
                raise GeminiError(f"Gemini HTTP {ex.code}: {raw[:300]}")
            except urllib.error.URLError as ex:
                log(f"[gemini] key #{ki} network error ({ex}); retry {attempt}")
                time.sleep(min(5 * attempt, 30))
        # fell through this key's attempts (rotated, exhausted, or bad key)
    _save_usage(data)
    raise QuotaExhausted(
        f"no usable key: {len(keys)} total, {bad} invalid/expired, rest out of "
        f"daily quota (~{RPD_PER_KEY}/key)")
