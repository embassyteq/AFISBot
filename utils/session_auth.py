import os
import time
import hmac
import hashlib
import base64


def _auth_secret() -> bytes:
    raw = (
        os.environ.get("SUPABASE_KEY")
        or os.environ.get("ADMIN_PASS")
        or "afisbot-secret"
    )
    return raw.encode("utf-8")


def make_auth_cookie_token(username: str, is_owner: bool, days: int = 30) -> str:
    exp = int(time.time()) + (days * 86400)
    role = "1" if is_owner else "0"
    payload = f"{username}:{role}:{exp}"
    sig = hmac.new(_auth_secret(), payload.encode("utf-8"), hashlib.sha256).hexdigest()[:24]
    raw_token = f"{payload}:{sig}".encode("utf-8")
    return base64.urlsafe_b64encode(raw_token).decode("utf-8")


def verify_auth_cookie_token(token: str) -> dict | None:
    if not token:
        return None
    try:
        decoded = base64.urlsafe_b64decode(token.encode("utf-8")).decode("utf-8")
        username, role, exp_str, sig = decoded.split(":", 3)
        if int(exp_str) < int(time.time()):
            return None
        payload = f"{username}:{role}:{exp_str}"
        expected = hmac.new(_auth_secret(), payload.encode("utf-8"), hashlib.sha256).hexdigest()[:24]
        if not hmac.compare_digest(sig, expected):
            return None
        return {"username": username, "is_owner": role == "1"}
    except Exception:
        return None
