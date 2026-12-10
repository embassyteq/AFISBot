import inspect
import json
import urllib.request
import data.cloud_sync as cloud_sync
from utils.app_settings import _sb_headers
from utils.sec_pay_sms import _smtp_env, send_afis_email

_TABLES = ("users", "licenses", "licensed_users", "clients", "profiles")
_EMAIL_KEYS = ("email", "user_email", "client_email", "mail", "contact_email")
_NAME_KEYS = ("username", "user", "name", "client_id")

def _pick(row: dict, keys: tuple[str, ...]) -> str:
    for k in keys:
        val = str(row.get(k) or "").strip()
        if val:
            return val
    return ""

def _find_email(row: dict) -> str:
    direct = _pick(row, _EMAIL_KEYS)
    if "@" in direct:
        return direct
    for v in row.values():
        if isinstance(v, str) and "@" in v and " " not in v.strip():
            return v.strip()
    return ""

def _add_user(username: str, record: dict, out: dict[str, dict[str, str]]) -> None:
    if record.get("is_owner") or record.get("is_admin"):
        return
    uname = (username or _pick(record, _NAME_KEYS)).strip()
    if not uname or uname.lower() in {"admin", "afis-bot-admin"}:
        return
    out[uname.lower()] = {"username": uname, "email": _find_email(record)}

def _extract_users(obj, out: dict[str, dict[str, str]]) -> None:
    if isinstance(obj, str):
        try:
            _extract_users(json.loads(obj), out)
        except Exception:
            pass
        return
    if isinstance(obj, list):
        for item in obj:
            if isinstance(item, dict):
                _add_user(_pick(item, _NAME_KEYS), item, out)
        return
    if not isinstance(obj, dict):
        return
    for nested_key in ("users", "licensed_users", "clients", "accounts"):
        if isinstance(obj.get(nested_key), (dict, list)):
            _extract_users(obj[nested_key], out)
    for k, v in obj.items():
        if isinstance(v, dict) and k not in {"app_settings", "settings", "payments"}:
            _add_user(str(k), v, out)

def list_license_users() -> list[dict[str, str]]:
    found: dict[str, dict[str, str]] = {}
    for name, fn in inspect.getmembers(cloud_sync, callable):
        if not any(tok in name.lower() for tok in ("user", "licens", "state", "load")):
            continue
        try:
            sig = inspect.signature(fn)
            if any(p.default is inspect._empty for p in sig.parameters.values()):
                continue
            _extract_users(fn(), found)
        except Exception:
            continue
    if not found:
        url, headers = _sb_headers()
        for table in (_TABLES if url and headers["apikey"] else ()):
            try:
                req = urllib.request.Request(f"{url}/rest/v1/{table}?select=*", headers=headers)
                with urllib.request.urlopen(req, timeout=6) as resp:
                    _extract_users(json.loads(resp.read().decode("utf-8")), found)
                if found:
                    break
            except Exception:
                continue
    return sorted(found.values(), key=lambda item: item["username"].lower())

def send_license_email(recipients: list[str], subject: str, body: str) -> int:
    smtp_user, smtp_pass = _smtp_env()
    if not smtp_user or not smtp_pass:
        raise RuntimeError("Missing SMTP_EMAIL / SMTP_APP_PASSWORD in Railway variables.")
    sent = 0
    for to_addr in recipients:
        addr = str(to_addr or "").strip()
        if "@" not in addr:
            continue
        ok, _ = send_afis_email(addr, subject, body)
        if ok:
            sent += 1
    return sent
