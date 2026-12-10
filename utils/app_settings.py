import json
import os
import urllib.request

def _sb_headers() -> tuple[str, dict[str, str]]:
    url = os.getenv("SUPABASE_URL", "").rstrip("/")
    key = (
        os.getenv("SUPABASE_SERVICE_ROLE_KEY")
        or os.getenv("SUPABASE_KEY")
        or ""
    ).strip()
    return url, {
        "apikey": key,
        "Authorization": f"Bearer {key}",
        "Content-Type": "application/json",
    }

def _defaults() -> dict[str, str]:
    return {
        "license_price_usd": os.getenv("LICENSE_PRICE_USD", "50").strip(),
        "renew_price_usd": os.getenv("RENEW_PRICE_USD", "50").strip(),
        "wallet_address": os.getenv("WALLET_ADDRESS", "").strip(),
        "wallet_network": os.getenv("WALLET_NETWORK", "TRC20").strip(),
    }

def get_billing_settings() -> dict[str, str]:
    base = _defaults()
    url, headers = _sb_headers()
    if not url or not headers["apikey"]:
        return base
    try:
        req = urllib.request.Request(
            f"{url}/rest/v1/app_settings?id=eq.1&select=*",
            headers=headers,
        )
        with urllib.request.urlopen(req, timeout=5) as resp:
            rows = json.loads(resp.read().decode("utf-8"))
        if rows:
            row = rows[0]
            base["license_price_usd"] = str(row.get("license_price_usd") or base["license_price_usd"])
            base["renew_price_usd"] = str(row.get("renew_price_usd") or base["renew_price_usd"])
            base["wallet_address"] = str(row.get("wallet_address") or base["wallet_address"])
            base["wallet_network"] = str(row.get("wallet_network") or base["wallet_network"])
    except Exception:
        pass
    return base

def save_billing_settings(data: dict) -> None:
    url, headers = _sb_headers()
    headers["Prefer"] = "resolution=merge-duplicates"
    payload = json.dumps({"id": 1, **data}).encode("utf-8")
    req = urllib.request.Request(
        f"{url}/rest/v1/app_settings",
        data=payload,
        headers=headers,
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=6):
        pass
