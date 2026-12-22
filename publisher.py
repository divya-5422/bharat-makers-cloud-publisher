#!/usr/bin/env python3
"""Cloud publisher: checks Google Drive staging folder and publishes due Shorts as public."""

import io
import json
import os
import tempfile
from datetime import datetime, timezone
from pathlib import Path

from google.auth.transport.requests import Request
from google.oauth2.credentials import Credentials
from googleapiclient.discovery import build
from googleapiclient.http import MediaFileUpload, MediaIoBaseDownload

ROOT_FOLDER = os.environ.get("DRIVE_ROOT_FOLDER_NAME", "Bharat_Makers_Autopilot_Future")
STAGING_SUB = os.environ.get("STAGING_SUBFOLDER", "03_scheduled_archive")


def get_clients():
    token_json = os.environ["GOOGLE_TOKEN_JSON"]
    creds = Credentials.from_authorized_user_info(json.loads(token_json))
    if creds.expired and creds.refresh_token:
        creds.refresh(Request())
    drive = build("drive", "v3", credentials=creds)
    youtube = build("youtube", "v3", credentials=creds)
    return drive, youtube


def find_folder(drive, name: str, parent_id: str | None = None) -> str | None:
    q = f"name = '{name}' and mimeType = 'application/vnd.google-apps.folder' and trashed = false"
    if parent_id:
        q += f" and '{parent_id}' in parents"
    res = drive.files().list(q=q, fields="files(id, name)", pageSize=10).execute().get("files", [])
    return res[0]["id"] if res else None


def download_file(drive, file_id: str, dest: Path) -> None:
    req = drive.files().get_media(fileId=file_id)
    with dest.open("wb") as fh:
        downloader = MediaIoBaseDownload(fh, req)
        done = False
        while not done:
            _, done = downloader.next_chunk()


def main() -> int:
    drive, youtube = get_clients()
    root_id = find_folder(drive, ROOT_FOLDER)
    if not root_id:
        print(f"Root folder '{ROOT_FOLDER}' not found.")
        return 0
    staging_id = find_folder(drive, STAGING_SUB, root_id)
    if not staging_id:
        print(f"Staging folder '{STAGING_SUB}' not found.")
        return 0

    now_utc = datetime.now(timezone.utc)
    q = f"'{staging_id}' in parents and name contains '.json' and trashed = false"
    metas = drive.files().list(q=q, fields="files(id, name)", pageSize=50).execute().get("files", [])

    for m in metas:
        with tempfile.TemporaryDirectory() as td:
            meta_path = Path(td) / m["name"]
            download_file(drive, m["id"], meta_path)
            meta = json.loads(meta_path.read_text(encoding="utf-8"))
            if meta.get("published"):
                continue
            pub_iso = meta.get("publish_utc")
            if not pub_iso:
                continue
            pub_dt = datetime.strptime(pub_iso, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
            if now_utc < pub_dt:
                print(f"Not due yet: {m['name']} ({pub_iso})")
                continue

            mp4_name = meta.get("video_file")
            if not mp4_name:
                continue
            v_q = f"'{staging_id}' in parents and name = '{mp4_name}' and trashed = false"
            v_res = drive.files().list(q=v_q, fields="files(id, name)", pageSize=5).execute().get("files", [])
            if not v_res:
                print(f"Missing MP4 on Drive: {mp4_name}")
                continue
            mp4_path = Path(td) / mp4_name
            download_file(drive, v_res[0]["id"], mp4_path)

            body = {
                "snippet": {
                    "title": str(meta.get("title", mp4_name))[:100],
                    "description": str(meta.get("description", "")),
                    "tags": list(meta.get("tags", [])),
                    "categoryId": str(meta.get("category_id", "22")),
                },
                "status": {
                    "privacyStatus": "public",
                    "selfDeclaredMadeForKids": False,
                },
            }
            req = youtube.videos().insert(
                part="snippet,status",
                body=body,
                media_body=MediaFileUpload(str(mp4_path), mimetype="video/mp4", resumable=True),
            )
            resp = None
            while resp is None:
                _, resp = req.next_chunk()
            vid = resp["id"]
            print(f"PUBLISHED_PUBLIC: {mp4_name} -> https://youtu.be/{vid}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
