import json
import urllib.request
from utils.app_settings import _sb_headers
from utils.sec_pay_sms import _smtp_env, send_afis_email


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
    smtp_user, smtp_pass = _smtp_env()
    if not smtp_user or not smtp_pass:
        raise RuntimeError("Missing SMTP_EMAIL / SMTP_APP_PASSWORD in Railway variables.")
    sent = 0
    for to_addr in recipients:
        ok, _ = send_afis_email(to_addr, subject, body)
        if ok:
            sent += 1
    return sent
