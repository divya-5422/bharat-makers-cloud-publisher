#!/usr/bin/env python3
"""Tablet-Independent Telegram Manual Upload Alert Runner (GitHub Actions + Drive).

Checks Drive folder 'Bharat_Makers_Autopilot_Future/05_manual_alerts/' every 5 min
(via cron-job.org -> GitHub Actions). Works 100% independently even if the tablet
is OFF or has zero internet.

Required GitHub Secrets:
- GOOGLE_TOKEN_JSON
- TG_BOT_TOKEN
- TG_CHAT_ID

Optional:
- DRIVE_ROOT_FOLDER_NAME (default: Bharat_Makers_Autopilot_Future)
"""

import html
import json
import os
import sys
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path

import requests
from google.auth.transport.requests import Request
from google.oauth2.credentials import Credentials
from googleapiclient.discovery import build
from googleapiclient.http import MediaFileUpload, MediaIoBaseDownload

sys.stdout.reconfigure(line_buffering=True)

ROOT_FOLDER = os.environ.get("DRIVE_ROOT_FOLDER_NAME", "Bharat_Makers_Autopilot_Future")
ALERTS_SUB = os.environ.get("ALERTS_SUBFOLDER", "05_manual_alerts")
TG_BOT_TOKEN = os.environ.get("TG_BOT_TOKEN", "").strip()
TG_CHAT_ID = os.environ.get("TG_CHAT_ID", "").strip()
IST_TZ = timezone(timedelta(hours=5, minutes=30))


def get_drive():
    creds = Credentials.from_authorized_user_info(json.loads(os.environ["GOOGLE_TOKEN_JSON"]))
    if creds.expired and creds.refresh_token:
        creds.refresh(Request())
    return build("drive", "v3", credentials=creds, cache_discovery=False)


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


def update_json(drive, file_id: str, data: dict) -> None:
    with tempfile.NamedTemporaryFile("w", suffix=".json", encoding="utf-8", delete=False) as tmp:
        json.dump(data, tmp, ensure_ascii=False, indent=2)
        tmp_path = tmp.name
    try:
        drive.files().update(
            fileId=file_id,
            media_body=MediaFileUpload(tmp_path, mimetype="application/json"),
            fields="id",
        ).execute()
    finally:
        try:
            os.unlink(tmp_path)
        except OSError:
            pass


def tg_send(text: str, parse_mode: str = "HTML") -> bool:
    if not TG_BOT_TOKEN or not TG_CHAT_ID:
        print("WARN_NO_TG_SECRETS: TG_BOT_TOKEN or TG_CHAT_ID not configured.")
        return False
    r = requests.post(
        f"https://api.telegram.org/bot{TG_BOT_TOKEN}/sendMessage",
        json={"chat_id": TG_CHAT_ID, "text": text, "parse_mode": parse_mode, "disable_web_page_preview": True},
        timeout=30,
    )
    if not r.ok:
        print(f"WARN_TG_SEND: HTTP {r.status_code}")
    return r.ok


def tg_send_video(mp4_path: Path, caption: str) -> bool:
    if not TG_BOT_TOKEN or not TG_CHAT_ID:
        return False
    if mp4_path.stat().st_size > 48 * 1024 * 1024:
        return False
    with mp4_path.open("rb") as fh:
        r = requests.post(
            f"https://api.telegram.org/bot{TG_BOT_TOKEN}/sendVideo",
            data={"chat_id": TG_CHAT_ID, "caption": caption[:1024]},
            files={"video": (mp4_path.name, fh, "video/mp4")},
            timeout=120,
        )
    return r.ok


def send_copy_paste_kit(meta: dict, mp4_name: str, slot_ist: str, drive_link: str = "") -> None:
    pid = meta.get("project_id", "?")
    title = str(meta.get("title", "")).strip()
    desc = str(meta.get("description", "")).strip()
    tags_str = ", ".join(str(t).strip() for t in meta.get("tags", []) if str(t).strip())
    cta = str(meta.get("cta_comment", "")).strip()

    head = (
        f"🚨 <b>UPLOAD NOW (Direct Public!) — Project {pid}</b>\n"
        f"Slot: <b>{html.escape(slot_ist)}</b>\n"
        f"File: <code>{html.escape(mp4_name)}</code>"
    )
    if drive_link:
        head += f"\nDrive: {drive_link}"
    head += "\n\n<i>Tap any box below to copy instantly on mobile:</i>"
    tg_send(head)

    if title:
        tg_send(f"<b>TITLE</b>\n<code>{html.escape(title)}</code>")
    if desc:
        tg_send(f"<b>DESCRIPTION</b>\n<code>{html.escape(desc)}</code>")
    if tags_str:
        tg_send(f"<b>TAGS</b>\n<code>{html.escape(tags_str)}</code>")
    if cta:
        tg_send(f"<b>PINNED CTA COMMENT</b>\n<code>{html.escape(cta)}</code>")


def run_manual_alerts() -> None:
    if not TG_BOT_TOKEN or not TG_CHAT_ID:
        print("SKIP_MANUAL_ALERTS: TG_BOT_TOKEN / TG_CHAT_ID secrets not set.")
        return

    drive = get_drive()
    root_id = find_folder(drive, ROOT_FOLDER)
    if not root_id:
        print(f"SKIP: Root folder '{ROOT_FOLDER}' not found.")
        return
    alerts_id = find_folder(drive, ALERTS_SUB, root_id)
    if not alerts_id:
        print(f"NO_ALERTS_FOLDER: '{ALERTS_SUB}' not created yet.")
        return

    files = drive.files().list(
        q=f"'{alerts_id}' in parents and name contains '.json' and trashed = false",
        fields="files(id, name)",
        pageSize=50,
    ).execute().get("files", [])
    if not files:
        print("NO_ALERT_JSONS")
        return

    now_utc = datetime.now(timezone.utc)
    print(f"ALERT_CHECK: {now_utc.strftime('%Y-%m-%dT%H:%M:%SZ')} | files={len(files)}")

    with tempfile.TemporaryDirectory() as td:
        for fm in files:
            local_json = Path(td) / fm["name"]
            download_file(drive, fm["id"], local_json)
            try:
                data = json.loads(local_json.read_text(encoding="utf-8"))
            except Exception as exc:
                print(f"WARN_BAD_ALERT_JSON: {fm['name']}: {exc}")
                continue

            if data.get("main_alert_sent"):
                continue

            slot_iso = data.get("slot_utc")
            if not slot_iso:
                continue
            slot_dt = parse_utc(slot_iso)
            slot_ist = str(data.get("slot_ist") or slot_dt.astimezone(IST_TZ).strftime("%Y-%m-%d %H:%M IST"))
            pid = data.get("project_id", "?")
            mp4_name = str(data.get("video_file", "")).strip()

            # 10-minute heads-up alert (sent from cloud even if tablet is off!)
            if not data.get("pre_alert_sent") and (slot_dt - timedelta(minutes=10)) <= now_utc < slot_dt:
                ok = tg_send(
                    f"⏰ <b>10-Min Heads-Up (Cloud Alert)</b> — Project {pid}\n"
                    f"File: <code>{html.escape(mp4_name)}</code>\n"
                    f"Manual upload slot at <b>{html.escape(slot_ist)}</b>. Open YouTube app!"
                )
                if ok:
                    data["pre_alert_sent"] = True
                    update_json(drive, fm["id"], data)
                    print(f"PRE_ALERT_SENT: {fm['name']}")

            # Main upload-now alert with MP4 + 1-tap copy-paste metadata
            if now_utc >= slot_dt:
                drive_link = ""
                video_sent = False
                if mp4_name:
                    safe = mp4_name.replace("'", "\\'")
                    v_res = drive.files().list(
                        q=f"'{alerts_id}' in parents and name = '{safe}' and trashed = false",
                        fields="files(id, name, webViewLink)",
                        pageSize=5,
                    ).execute().get("files", [])
                    if v_res:
                        drive_link = v_res[0].get("webViewLink", "")
                        mp4_local = Path(td) / mp4_name
                        try:
                            download_file(drive, v_res[0]["id"], mp4_local)
                            video_sent = tg_send_video(
                                mp4_local,
                                f"🚨 UPLOAD NOW (Direct Public!) — Project {pid} | {slot_ist}",
                            )
                        except Exception as exc:
                            print(f"WARN_VIDEO_SEND: {mp4_name}: {exc}")

                send_copy_paste_kit(data.get("meta", data), mp4_name, slot_ist, drive_link=drive_link)
                data["pre_alert_sent"] = True
                data["main_alert_sent"] = True
                data["alerted_at_utc"] = now_utc.strftime("%Y-%m-%dT%H:%M:%SZ")
                data["video_sent_tg"] = video_sent
                update_json(drive, fm["id"], data)
                print(f"MAIN_ALERT_SENT: {fm['name']} (video_sent={video_sent})")


if __name__ == "__main__":
    run_manual_alerts()
