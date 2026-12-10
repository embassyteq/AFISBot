import json
import urllib.request
import data.cloud_sync as cloud_sync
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

def _collect(obj, seen: set[str], out: list[dict[str, str]], hint: str = "") -> None:
    if isinstance(obj, str):
        try:
            parsed = json.loads(obj)
            if isinstance(parsed, (dict, list)):
                _collect(parsed, seen, out, hint)
        except Exception:
            pass
        return
    if isinstance(obj, list):
        for item in obj:
            _collect(item, seen, out, hint)
        return
    if not isinstance(obj, dict):
        return
    email = _pick(obj, _EMAIL_KEYS)
    if email and "@" in email and email.lower() not in seen:
        seen.add(email.lower())
        name = _pick(obj, _NAME_KEYS) or hint or email
        out.append({"username": name, "email": email})
    for k, v in obj.items():
        if isinstance(v, (dict, list, str)):
            _collect(v, seen, out, str(k))

def list_license_users() -> list[dict[str, str]]:
    seen, out = set(), []
    for fn_name in ("load_users", "get_users", "load_all_users", "load_cloud_state"):
        fn = getattr(cloud_sync, fn_name, None)
        if callable(fn):
            try:
                _collect(fn(), seen, out)
            except Exception:
                pass
    if out:
        return sorted(out, key=lambda item: item["username"].lower())

    url, headers = _sb_headers()
    if not url or not headers["apikey"]:
        return []
    for table in _TABLES:
        try:
            req = urllib.request.Request(f"{url}/rest/v1/{table}?select=*", headers=headers)
            with urllib.request.urlopen(req, timeout=6) as resp:
                _collect(json.loads(resp.read().decode("utf-8")), seen, out)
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
