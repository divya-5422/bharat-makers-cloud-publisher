#!/usr/bin/env python3
"""Cloud publisher: checks Google Drive staging folder and publishes due Shorts directly as public.

Guarantees:
- Deduplicates by video_file/project_id within a run and across reruns.
- Sets a short-lived publishing claim on matching Drive JSONs before uploading.
- Marks all matching Drive JSONs published=True (with video_id and published_at_utc).
- Trashes all matching MP4 files from Drive immediately after successful upload
  so videos do not stay stored in Drive.
- Reports the actual privacyStatus returned by YouTube (warns if locked private).
"""

import json
import os
import sys
import tempfile
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

from google.auth.transport.requests import Request
from google.oauth2.credentials import Credentials
from googleapiclient.discovery import build
from googleapiclient.http import MediaFileUpload, MediaIoBaseDownload

sys.stdout.reconfigure(line_buffering=True)

ROOT_FOLDER = os.environ.get("DRIVE_ROOT_FOLDER_NAME", "Bharat_Makers_Autopilot_Future")
STAGING_SUB = os.environ.get("STAGING_SUBFOLDER", "03_scheduled_archive")
CLAIM_TTL_MINUTES = 10


def get_clients():
    token_json = os.environ["GOOGLE_TOKEN_JSON"]
    creds = Credentials.from_authorized_user_info(json.loads(token_json))
    if creds.expired and creds.refresh_token:
        creds.refresh(Request())
    drive = build("drive", "v3", credentials=creds, cache_discovery=False)
    youtube = build("youtube", "v3", credentials=creds, cache_discovery=False)
    return drive, youtube


def parse_utc(iso_str: str) -> datetime:
    s = str(iso_str).strip()
    if s.endswith("Z"):
        s = s[:-1] + "+00:00"
    dt = datetime.fromisoformat(s)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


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


def update_json_on_drive(drive, file_id: str, data: dict) -> None:
    with tempfile.NamedTemporaryFile("w", suffix=".json", encoding="utf-8", delete=False) as tmp:
        json.dump(data, tmp, ensure_ascii=False, indent=2)
        tmp_path = tmp.name
    try:
        drive.files().update(
            fileId=file_id,
            media_body=MediaFileUpload(tmp_path, mimetype="application/json"),
            fields="id, name",
        ).execute()
    finally:
        try:
            os.unlink(tmp_path)
        except OSError:
            pass


def trash_file(drive, file_id: str, name: str = "") -> None:
    try:
        drive.files().update(fileId=file_id, body={"trashed": True}, fields="id, trashed").execute()
        print(f"TRASHED_DRIVE_FILE: {name or file_id} ({file_id})")
    except Exception as exc:
        print(f"WARN_TRASH_FAILED: {name or file_id} ({file_id}): {exc}")


def publish_from_drive(drive, youtube) -> list[dict]:
    """Check staging folder on Drive and publish any due Shorts directly as public."""
    results: list[dict] = []
    root_id = find_folder(drive, ROOT_FOLDER)
    if not root_id:
        print(f"Root folder '{ROOT_FOLDER}' not found.")
        return results
    staging_id = find_folder(drive, STAGING_SUB, root_id)
    if not staging_id:
        print(f"Staging folder '{STAGING_SUB}' not found.")
        return results

    now_utc = datetime.now(timezone.utc)
    print(f"CHECK_START: {now_utc.strftime('%Y-%m-%dT%H:%M:%SZ')} | folder={ROOT_FOLDER}/{STAGING_SUB}")

    q = f"'{staging_id}' in parents and name contains '.json' and trashed = false"
    meta_files = drive.files().list(
        q=q,
        fields="files(id, name, createdTime, modifiedTime)",
        orderBy="createdTime asc",
        pageSize=50,
    ).execute().get("files", [])

    if not meta_files:
        print("NO_META_FILES: Staging folder has no JSON specs.")
        return results

    # Load all JSON metadata files so we can deduplicate cleanly
    loaded: list[tuple[dict, dict]] = []
    with tempfile.TemporaryDirectory() as td:
        for m in meta_files:
            try:
                p = Path(td) / f"{m['id']}_{m['name']}"
                download_file(drive, m["id"], p)
                meta = json.loads(p.read_text(encoding="utf-8"))
                loaded.append((m, meta))
            except Exception as exc:
                print(f"WARN_BAD_JSON: {m['name']} ({m['id']}): {exc}")

    # Track already-published video_files so duplicate JSONs never trigger a second upload
    already_published_videos: dict[str, str] = {}
    for _, meta in loaded:
        vf = str(meta.get("video_file", "")).strip()
        if vf and meta.get("published"):
            already_published_videos[vf] = str(meta.get("video_id", "unknown"))

    # Group non-published entries by video_file
    grouped: dict[str, list[tuple[dict, dict]]] = {}
    for m, meta in loaded:
        vf = str(meta.get("video_file", "")).strip()
        if not vf:
            continue
        if meta.get("published"):
            print(f"SKIP_PUBLISHED: {m['name']} (video_id={meta.get('video_id', 'n/a')})")
            continue
        if vf in already_published_videos:
            # Duplicate JSON for an already-published video: mark published & skip
            meta["published"] = True
            meta["video_id"] = already_published_videos[vf]
            meta["note"] = "Deduplicated against already-published metadata"
            update_json_on_drive(drive, m["id"], meta)
            print(f"DEDUP_MARKED_PUBLISHED: {m['name']} -> {already_published_videos[vf]}")
            continue
        grouped.setdefault(vf, []).append((m, meta))

    for mp4_name, entries in grouped.items():
        # Pick the earliest due publish_utc across duplicate JSONs for this MP4
        parsed_entries: list[tuple[dict, dict, datetime]] = []
        for m, meta in entries:
            pub_iso = meta.get("publish_utc")
            if not pub_iso:
                print(f"SKIP_NO_PUBLISH_UTC: {m['name']}")
                continue
            try:
                pub_dt = parse_utc(pub_iso)
            except Exception as exc:
                print(f"SKIP_BAD_PUBLISH_UTC: {m['name']} ({pub_iso}): {exc}")
                continue
            parsed_entries.append((m, meta, pub_dt))

        if not parsed_entries:
            continue

        # Sort by publish_utc ascending so earliest target slot wins
        parsed_entries.sort(key=lambda x: x[2])
        primary_m, primary_meta, primary_dt = parsed_entries[0]

        if now_utc < primary_dt:
            print(f"NOT_DUE_YET: {primary_m['name']} ({primary_dt.strftime('%Y-%m-%dT%H:%M:%SZ')})")
            continue

        # Check short-lived claim to prevent concurrent daemon/GitHub double-upload
        claimed = False
        for m, meta, _ in parsed_entries:
            claim_iso = meta.get("publishing_started_utc")
            if claim_iso:
                try:
                    claim_dt = parse_utc(claim_iso)
                    if now_utc - claim_dt < timedelta(minutes=CLAIM_TTL_MINUTES):
                        print(f"SKIP_CLAIMED: {m['name']} claimed at {claim_iso}")
                        claimed = True
                        break
                except Exception:
                    pass
        if claimed:
            continue

        # Find all matching MP4s on Drive (handle duplicates cleanly)
        safe_name = mp4_name.replace("'", "\\'")
        v_q = f"'{staging_id}' in parents and name = '{safe_name}' and trashed = false"
        v_res = drive.files().list(
            q=v_q,
            fields="files(id, name, createdTime, size)",
            orderBy="createdTime desc",
            pageSize=10,
        ).execute().get("files", [])
        if not v_res:
            print(f"MISSING_MP4: {mp4_name}")
            continue

        # Set claim lock on all matching JSONs before starting upload
        claim_ts = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        for m, meta, _ in parsed_entries:
            meta["publishing_started_utc"] = claim_ts
            update_json_on_drive(drive, m["id"], meta)

        try:
            with tempfile.TemporaryDirectory() as td:
                mp4_path = Path(td) / mp4_name
                download_file(drive, v_res[0]["id"], mp4_path)
                print(f"DOWNLOADED_MP4: {mp4_name} ({mp4_path.stat().st_size} bytes)")

                body = {
                    "snippet": {
                        "title": str(primary_meta.get("title", mp4_name))[:100],
                        "description": str(primary_meta.get("description", "")),
                        "tags": list(primary_meta.get("tags", [])),
                        "categoryId": str(primary_meta.get("category_id", "22")),
                    },
                    "status": {
                        "privacyStatus": "public",
                        "selfDeclaredMadeForKids": False,
                    },
                    "paidProductPlacementDetails": {
                        "hasPaidProductPlacement": bool(primary_meta.get("is_sponsored", False)),
                    },
                }
                req = youtube.videos().insert(
                    part="snippet,status,paidProductPlacementDetails",
                    body=body,
                    media_body=MediaFileUpload(str(mp4_path), mimetype="video/mp4", resumable=True),
                )
                resp = None
                while resp is None:
                    _, resp = req.next_chunk()
                vid = resp["id"]
                actual_privacy = resp.get("status", {}).get("privacyStatus", "unknown")
                pub_done_ts = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
                print(f"PUBLISHED_PUBLIC: {mp4_name} -> https://youtu.be/{vid} (actual_privacy={actual_privacy})")
                if actual_privacy != "public":
                    print(
                        f"WARNING_PRIVACY_NOT_PUBLIC: YouTube returned privacyStatus='{actual_privacy}'. "
                        "If your Google Cloud OAuth app is unverified, YouTube locks API uploads to private."
                    )

                # Mark ALL matching JSONs as published so nothing can re-upload
                for m, meta, _ in parsed_entries:
                    meta.pop("publishing_started_utc", None)
                    meta["published"] = True
                    meta["video_id"] = vid
                    meta["actual_privacy"] = actual_privacy
                    meta["published_at_utc"] = pub_done_ts
                    update_json_on_drive(drive, m["id"], meta)
                    print(f"MARKED_PUBLISHED_JSON: {m['name']} ({m['id']})")

                # Trash ALL matching MP4 files so videos do not stay in Drive
                for vf in v_res:
                    trash_file(drive, vf["id"], vf.get("name", mp4_name))

                # Best-effort CTA comment (only if public)
                cta = str(primary_meta.get("cta_comment", "")).strip()
                comment_posted = False
                if cta and actual_privacy == "public":
                    time.sleep(5)
                    try:
                        youtube.commentThreads().insert(
                            part="snippet",
                            body={
                                "snippet": {
                                    "videoId": vid,
                                    "topLevelComment": {"snippet": {"textOriginal": cta}},
                                }
                            },
                        ).execute()
                        comment_posted = True
                        print(f"CTA_COMMENT_POSTED: {vid}")
                    except Exception as exc:
                        print(f"WARN_CTA_COMMENT_FAILED: {vid}: {exc}")

                results.append({
                    "video_file": mp4_name,
                    "video_id": vid,
                    "actual_privacy": actual_privacy,
                    "published_at_utc": pub_done_ts,
                    "comment_posted": comment_posted,
                    "title": str(primary_meta.get("title", mp4_name)),
                })
        except Exception:
            # Release claim lock so a future run can retry cleanly
            for m, meta, _ in parsed_entries:
                meta.pop("publishing_started_utc", None)
                try:
                    update_json_on_drive(drive, m["id"], meta)
                except Exception:
                    pass
            raise

    return results


def main() -> int:
    drive, youtube = get_clients()
    publish_from_drive(drive, youtube)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
