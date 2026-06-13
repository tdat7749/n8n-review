#!/usr/bin/env python3
"""zernio_post.py — publish a local video to TikTok + YouTube via the Zernio API.

Zernio posts through its own (already audited) platform apps, so you do NOT need
your own TikTok app or to pass TikTok's audit. You only need:
  - a Zernio API key
  - your connected account ids (run with --list-accounts to find them)

Flow: presign upload -> PUT bytes -> create one post targeting both platforms.

Usage
  zernio_post.py --list-accounts
  zernio_post.py <file.mp4> --title "..." --description "..."

Env
  ZERNIO_API_KEY          required (sk_...)
  ZERNIO_YT_ACCOUNT_ID    YouTube account _id   (optional; omit to skip YouTube)
  ZERNIO_TT_ACCOUNT_ID    TikTok account _id    (optional; omit to skip TikTok)
  ZERNIO_TIKTOK_PRIVACY   default PUBLIC_TO_EVERYONE (use SELF_ONLY to test)
"""
import argparse
import json
import os
import sys
import urllib.error
import urllib.request

API = "https://zernio.com/api/v1"


def _key():
    k = os.environ.get("ZERNIO_API_KEY")
    if not k:
        sys.exit("ZERNIO_API_KEY is not set")
    return k


def api_json(method, path, payload=None):
    data = json.dumps(payload).encode() if payload is not None else None
    req = urllib.request.Request(
        API + path, data=data, method=method,
        headers={"Authorization": f"Bearer {_key()}", "Content-Type": "application/json"},
    )
    try:
        with urllib.request.urlopen(req) as r:
            return json.loads(r.read().decode())
    except urllib.error.HTTPError as e:
        sys.exit(f"Zernio {method} {path} failed [{e.code}]: {e.read().decode('utf-8','replace')}")


def put_file(upload_url, path):
    with open(path, "rb") as f:
        body = f.read()
    req = urllib.request.Request(
        upload_url, data=body, method="PUT",
        headers={"Content-Type": "video/mp4", "Content-Length": str(len(body))},
    )
    try:
        with urllib.request.urlopen(req) as r:
            return r.status
    except urllib.error.HTTPError as e:
        sys.exit(f"Zernio upload PUT failed [{e.code}]: {e.read().decode('utf-8','replace')}")


def list_accounts():
    res = api_json("GET", "/accounts")
    print(json.dumps(res, ensure_ascii=False, indent=2))


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("file", nargs="?", help="path to the .mp4 to publish")
    ap.add_argument("--title", default="")
    ap.add_argument("--description", default="")
    ap.add_argument("--list-accounts", action="store_true")
    args = ap.parse_args()

    if args.list_accounts:
        list_accounts()
        return
    if not args.file:
        sys.exit("provide a video file, or use --list-accounts")

    yt = os.environ.get("ZERNIO_YT_ACCOUNT_ID")
    tt = os.environ.get("ZERNIO_TT_ACCOUNT_ID")
    platforms = []
    if yt:
        platforms.append({"platform": "youtube", "accountId": yt})
    if tt:
        platforms.append({"platform": "tiktok", "accountId": tt})
    if not platforms:
        sys.exit("set ZERNIO_YT_ACCOUNT_ID and/or ZERNIO_TT_ACCOUNT_ID")

    # 1) presign -> 2) upload bytes -> 3) publish
    pre = api_json("POST", "/media/presign", {
        "filename": os.path.basename(args.file),
        "contentType": "video/mp4",
    })
    upload_url = pre.get("uploadUrl") or pre.get("url")
    public_url = pre.get("publicUrl") or pre.get("mediaUrl")
    if not upload_url or not public_url:
        sys.exit(f"unexpected presign response: {json.dumps(pre)}")
    put_file(upload_url, args.file)

    caption = (f"{args.title}\n\n{args.description}").strip()[:2200]
    post = {
        "content": caption,
        "publishNow": True,
        "mediaItems": [{"type": "video", "url": public_url}],
        "platforms": platforms,
    }
    if tt:
        post["tiktokSettings"] = {
            "privacy_level": os.environ.get("ZERNIO_TIKTOK_PRIVACY", "PUBLIC_TO_EVERYONE"),
            "allow_comment": True,
            "allow_duet": True,
            "allow_stitch": True,
            "content_preview_confirmed": True,
            "express_consent_given": True,
        }
    res = api_json("POST", "/posts", post)
    print(json.dumps({"publicUrl": public_url, "post": res}, ensure_ascii=False))


if __name__ == "__main__":
    main()
