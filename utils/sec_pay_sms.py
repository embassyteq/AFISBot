import os
import json
import hashlib
import secrets
import string
import smtplib
import urllib.request
import urllib.error
from email.message import EmailMessage

def get_secret(key: str, default: str = "") -> str:
    val = os.environ.get(key, default)
    return str(val) if val is not None else default

def _sec_helper(k: str) -> str:
    return get_secret(k, "")

def _smtp_env() -> tuple[str, str]:
    user = (get_secret("SMTP_EMAIL") or get_secret("GMAIL_USER")).strip()
    raw_pwd = (
        get_secret("SMTP_APP_PASSWORD")
        or get_secret("SMTP_PASSWORD")
        or get_secret("GMAIL_APP_PASSWORD")
    )
    return user, raw_pwd.replace(" ", "").strip()

def hash_pw(pw: str) -> str:
    return hashlib.sha256(pw.encode("utf-8")).hexdigest()

def generate_strong_password(length: int = 9) -> str:
    symbols = "!@#$%&*?"
    alphabet = string.ascii_letters + string.digits + symbols
    while True:
        pw = "".join(secrets.choice(alphabet) for _ in range(length))
        if (
            any(c.islower() for c in pw)
            and any(c.isupper() for c in pw)
            and any(c.isdigit() for c in pw)
            and any(c in symbols for c in pw)
        ):
            return pw

def _send_via_https_api(to_email: str, subject: str, body: str, from_email: str) -> tuple[bool, str] | None:
    brevo_key = get_secret("BREVO_API_KEY").strip()
    if brevo_key:
        if not from_email:
            return False, "Set SMTP_EMAIL in Railway Variables to your verified Brevo sender email."
        payload = json.dumps({
            "sender": {"name": "AFISBot Support", "email": from_email},
            "to": [{"email": str(to_email).strip()}],
            "subject": subject,
            "textContent": body,
        }).encode("utf-8")
        brevo_host = ".".join(("api", "brevo", "com"))
        brevo_url = f"https://{brevo_host}/v3/smtp/email"
        req = urllib.request.Request(
            brevo_url,
            data=payload,
            headers={
                "api-key": brevo_key,
                "Content-Type": "application/json",
            },
        )
        try:
            with urllib.request.urlopen(req, timeout=8.0) as resp:
                if 200 <= resp.status < 300:
                    return True, "Sent via Brevo"
            return False, "Brevo API non-200 status"
        except urllib.error.HTTPError as he:
            detail = he.read().decode("utf-8", errors="ignore")[:160]
            return False, f"Brevo HTTP {he.code}: {detail}"
        except Exception as e:
            return False, f"Brevo error: {e}"

    resend_key = get_secret("RESEND_API_KEY").strip()
    if resend_key:
        sender = (get_secret("RESEND_FROM_EMAIL") or from_email or "onboarding@resend.dev").strip()
        payload = json.dumps({
            "from": f"AFISBot Support <{sender}>",
            "to": [str(to_email).strip()],
            "subject": subject,
            "text": body,
        }).encode("utf-8")
        resend_host = ".".join(("api", "resend", "com"))
        resend_url = f"https://{resend_host}/emails"
        req = urllib.request.Request(
            resend_url,
            data=payload,
            headers={
                "Authorization": f"Bearer {resend_key}",
                "Content-Type": "application/json",
            },
        )
        try:
            with urllib.request.urlopen(req, timeout=8.0) as resp:
                if 200 <= resp.status < 300:
                    return True, "Sent via Resend"
            return False, "Resend API non-200 status"
        except Exception as e:
            return False, f"Resend error: {e}"

    return None

def send_afis_email(to_email: str, subject: str, body: str, timeout: float = 5.0) -> tuple[bool, str]:
    smtp_user, smtp_pass = _smtp_env()
    api_res = _send_via_https_api(to_email, subject, body, smtp_user)
    if api_res is not None:
        return api_res

    if not smtp_user or not smtp_pass:
        return False, "Email not configured (set BREVO_API_KEY and SMTP_EMAIL in Railway Variables)."

    host = ".".join(("smtp", "gmail", "com"))
    msg = EmailMessage()
    msg["Subject"] = subject
    msg["From"] = f"AFISBot Support <{smtp_user}>"
    msg["To"] = str(to_email).strip()
    msg.set_content(body)

    try:
        with smtplib.SMTP_SSL(host, 465, timeout=timeout) as server:
            server.login(smtp_user, smtp_pass)
            server.send_message(msg)
        return True, "Sent"
    except Exception as e_ssl:
        try:
            with smtplib.SMTP(host, 587, timeout=timeout) as server:
                server.ehlo()
                server.starttls()
                server.ehlo()
                server.login(smtp_user, smtp_pass)
                server.send_message(msg)
            return True, "Sent"
        except Exception as e_tls:
            return False, f"SMTP blocked/timed out ({e_ssl} | {e_tls})"
