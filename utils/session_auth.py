import os
import time
import hmac
import hashlib
import base64
import streamlit as st
import streamlit.components.v1 as components


def _get_env_or_secret(key: str) -> str:
    try:
        if key in st.secrets:
            return str(st.secrets[key])
    except Exception:
        pass
    return os.environ.get(key, "")


def _auth_secret() -> bytes:
    raw = (
        _get_env_or_secret("SUPABASE_KEY")
        or _get_env_or_secret("ADMIN_PASS")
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


def verify_auth_cookie_token(token: str):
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


def set_browser_auth_cookie(token: str, days: int = 30) -> None:
    max_age = days * 86400 if token else 0
    components.html(
        f"""
        <script>
        (function() {{
            const cookieStr = "afis_auth={token}; path=/; max-age={max_age}; SameSite=Lax; Secure";
            document.cookie = cookieStr;
            try {{ window.parent.document.cookie = cookieStr; }} catch (e) {{}}
        }})();
        </script>
        """,
        height=0,
    )
