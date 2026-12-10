import os
import hashlib
import secrets
import string
import smtplib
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


def send_afis_email(to_email: str, subject: str, body: str) -> tuple[bool, str]:
    smtp_user, smtp_pass = _smtp_env()
    if not smtp_user or not smtp_pass:
        return False, "SMTP env vars (SMTP_EMAIL / SMTP_APP_PASSWORD) not configured."

    host = ".".join(("smtp", "gmail", "com"))
    msg = EmailMessage()
    msg["Subject"] = subject
    msg["From"] = f"AFISBot Support <{smtp_user}>"
    msg["To"] = str(to_email).strip()
    msg.set_content(body)

    try:
        with smtplib.SMTP_SSL(host, 465, timeout=15) as server:
            server.login(smtp_user, smtp_pass)
            server.send_message(msg)
        return True, "Sent"
    except Exception as e_ssl:
        try:
            with smtplib.SMTP(host, 587, timeout=15) as server:
                server.ehlo()
                server.starttls()
                server.ehlo()
                server.login(smtp_user, smtp_pass)
                server.send_message(msg)
            return True, "Sent"
        except Exception as e_tls:
            return False, f"SSL(465): {e_ssl} | TLS(587): {e_tls}"
