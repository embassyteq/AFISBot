import json
import os
import smtplib
import urllib.request
from email.message import EmailMessage
from utils.app_settings import _sb_headers


def _smtp_creds() -> tuple[str, str]:
    user = (os.getenv("SMTP_EMAIL") or os.getenv("GMAIL_USER") or "").strip()
    pwd = (os.getenv("SMTP_PASSWORD") or os.getenv("GMAIL_APP_PASSWORD") or "").strip()
    return user, pwd


def list_license_users() -> list[dict[str, str]]:
    url, headers = _sb_headers()
    if not url or not headers["apikey"]:
        return []
    for table in ("users", "licenses", "profiles"):
        try:
            req = urllib.request.Request(
                f"{url}/rest/v1/{table}?select=username,email&order=username.asc",
                headers=headers,
            )
            with urllib.request.urlopen(req, timeout=6) as resp:
                rows = json.loads(resp.read().decode("utf-8"))
            if isinstance(rows, list):
                return [
                    {
                        "username": str(r.get("username") or ""),
                        "email": str(r.get("email") or "").strip(),
                    }
                    for r in rows
                    if str(r.get("email") or "").strip()
                ]
        except Exception:
            continue
    return []


def send_license_email(recipients: list[str], subject: str, body: str) -> int:
    sender, password = _smtp_creds()
    if not sender or not password:
        raise RuntimeError("Missing SMTP_EMAIL / SMTP_PASSWORD")
    sent = 0
    with smtplib.SMTP_SSL("https://gmail.com", 465, timeout=15) as smtp:
        smtp.login(sender, password)
        for to_addr in recipients:
            msg = EmailMessage()
            msg["From"] = sender
            msg["To"] = to_addr
            msg["Subject"] = subject
            msg.set_content(body)
            smtp.send_message(msg)
            sent += 1
    return sent
