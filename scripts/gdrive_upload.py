#!/usr/bin/env python3
"""gdrive_upload.py <file> [--name NAME]

Back up a finished video to Google Drive (the local copy is always kept). This
is a FALLBACK/optional step: if the Drive credentials aren't in .env it does
nothing and exits 0 — the pipeline just keeps the local file.

Auth uses an OAuth **refresh token** (works with a normal Gmail account, unlike a
service account which has no Drive storage quota). One-time setup, then it
refreshes its own access token forever:
  GDRIVE_CLIENT_ID, GDRIVE_CLIENT_SECRET, GDRIVE_REFRESH_TOKEN  (all required)
  GDRIVE_FOLDER_ID   (optional; upload into this Drive folder)

Prints one JSON line: {"status":"uploaded","id":..,"url":..} | {"status":"skipped"}
| {"status":"failed","error":..}. Always exits 0 so a backup failure never breaks
the pipeline (status carries the outcome). urllib only — no extra deps.
"""
import argparse
import json
import os
import sys
import urllib.error
import urllib.parse
import urllib.request

TOKEN_URL = "https://oauth2.googleapis.com/token"
UPLOAD_URL = "https://www.googleapis.com/upload/drive/v3/files?uploadType=resumable&supportsAllDrives=true"


def out(obj):
    print(json.dumps(obj, ensure_ascii=False))


def get_access_token(cid, csecret, refresh):
    data = urllib.parse.urlencode({
        "client_id": cid, "client_secret": csecret,
        "refresh_token": refresh, "grant_type": "refresh_token",
    }).encode()
    req = urllib.request.Request(TOKEN_URL, data=data, method="POST")
    with urllib.request.urlopen(req) as r:
        return json.loads(r.read().decode())["access_token"]


def upload(path, name, token, folder_id):
    # 1) start a resumable session with the file metadata
    meta = {"name": name}
    if folder_id:
        meta["parents"] = [folder_id]
    req = urllib.request.Request(
        UPLOAD_URL, data=json.dumps(meta).encode(), method="POST",
        headers={"Authorization": f"Bearer {token}",
                 "Content-Type": "application/json; charset=UTF-8"})
    with urllib.request.urlopen(req) as r:
        session = r.headers["Location"]
    # 2) upload the bytes (parts are ~100-300MB; single PUT is fine)
    with open(path, "rb") as f:
        body = f.read()
    put = urllib.request.Request(
        session, data=body, method="PUT",
        headers={"Content-Type": "video/mp4", "Content-Length": str(len(body))})
    with urllib.request.urlopen(put) as r:
        info = json.loads(r.read().decode())
    fid = info.get("id")
    return fid, f"https://drive.google.com/file/d/{fid}/view"


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("file")
    ap.add_argument("--name", default=None, help="Drive filename (default basename)")
    args = ap.parse_args()

    cid = os.environ.get("GDRIVE_CLIENT_ID")
    csecret = os.environ.get("GDRIVE_CLIENT_SECRET")
    refresh = os.environ.get("GDRIVE_REFRESH_TOKEN")
    folder = os.environ.get("GDRIVE_FOLDER_ID")

    if not (cid and csecret and refresh):
        out({"status": "skipped", "reason": "GDRIVE_* not set (local copy kept)"})
        return
    if not os.path.isfile(args.file):
        out({"status": "failed", "error": f"file not found: {args.file}"})
        return

    name = args.name or os.path.basename(args.file)
    try:
        token = get_access_token(cid, csecret, refresh)
        fid, url = upload(args.file, name, token, folder)
        out({"status": "uploaded", "id": fid, "url": url})
    except urllib.error.HTTPError as e:
        out({"status": "failed", "error": f"HTTP {e.code}: {e.read().decode('utf-8','replace')[:200]}"})
    except Exception as e:  # noqa: BLE001
        out({"status": "failed", "error": str(e)[:200]})


if __name__ == "__main__":
    main()
