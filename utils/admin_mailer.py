from routes.shared import cloud
from utils.sec_pay_sms import _smtp_env, send_afis_email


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


def send_license_email(recipients: list[str], subject: str, body: str) -> int:
    smtp_user, smtp_pass = _smtp_env()
    if not smtp_user or not smtp_pass:
        raise RuntimeError("Missing SMTP_EMAIL / SMTP_APP_PASSWORD.")
    sent = 0
    for to_addr in recipients:
        addr = str(to_addr or "").strip()
        if "@" not in addr:
            continue
        ok, _ = send_afis_email(addr, subject, body)
        if ok:
            sent += 1
    return sent
