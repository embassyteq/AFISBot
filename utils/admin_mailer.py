from routes.shared import cloud
from utils.sec_pay_sms import get_secret, _smtp_env, send_afis_email

def list_license_users() -> list[dict[str, str]]:
    if not cloud.client:
        return []
    rows = (
        cloud.client.table("afis_users")
        .select("username, email, is_owner")
        .execute()
        .data
        or []
    )
    out = []
    for r in rows:
        if r.get("is_owner"):
            continue
        uname = str(r.get("username") or "").strip()
        if not uname:
            continue
        out.append({"username": uname, "email": str(r.get("email") or "").strip()})
    return sorted(out, key=lambda item: item["username"].lower())

def send_license_email_batch(recipients: list[str], subject: str, body: str) -> tuple[int, str]:
    smtp_user, smtp_pass = _smtp_env()
    has_api = bool(get_secret("RESEND_API_KEY").strip() or get_secret("BREVO_API_KEY").strip())
    if not has_api and (not smtp_user or not smtp_pass):
        return 0, "Configure RESEND_API_KEY (recommended on Railway) or SMTP_EMAIL + SMTP_APP_PASSWORD."

    sent = 0
    last_err = ""
    for to_addr in recipients:
        addr = str(to_addr or "").strip()
        if "@" not in addr:
            continue
        ok, err = send_afis_email(addr, subject, body, timeout=5.0)
        if ok:
            sent += 1
        else:
            last_err = err
            if "timed out" in err.lower() or "unreachable" in err.lower() or "refused" in err.lower():
                break
    return sent, last_err

def send_license_email(recipients: list[str], subject: str, body: str) -> int:
    sent, _ = send_license_email_batch(recipients, subject, body)
    return sent

