import json
import urllib.request
from utils.app_settings import _sb_headers
from utils.sec_pay_sms import _smtp_env, send_afis_email

_TABLES = ("users", "licenses", "licensed_users", "clients", "profiles")
_EMAIL_KEYS = ("email", "user_email", "client_email")
_NAME_KEYS = ("username", "user", "name", "client_id")

def _pick(row: dict, keys: tuple[str, ...]) -> str:
    for k in keys:
        val = str(row.get(k) or "").strip()
        if val:
            return val
    return ""

def list_license_users() -> list[dict[str, str]]:
    url, headers = _sb_headers()
    if not url or not headers["apikey"]:
        return []
    for table in _TABLES:
        try:
            req = urllib.request.Request(f"{url}/rest/v1/{table}?select=*", headers=headers)
            with urllib.request.urlopen(req, timeout=6) as resp:
                rows = json.loads(resp.read().decode("utf-8"))
            if not isinstance(rows, list):
                continue
            seen, out = set(), []
            for r in rows:
                email = _pick(r, _EMAIL_KEYS)
                if not email or "@" not in email or email.lower() in seen:
                    continue
                seen.add(email.lower())
                out.append({"username": _pick(r, _NAME_KEYS) or email, "email": email})
            if out:
                return sorted(out, key=lambda item: item["username"].lower())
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
