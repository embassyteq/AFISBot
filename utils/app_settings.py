import json
import os
import urllib.request

DEFAULT_PLANS = {
    "1": ("1 Month — $15 [Launch Price]", 1, 15),
    "3": ("3 Months — $40 [Save 11%]", 3, 40),
    "6": ("6 Months — $70 [Save 22%]", 6, 70),
    "12": ("12 Months — $120 [Save 33%]", 12, 120),
}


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


def _format_plan_label(months: int, price: int, base_1m: float) -> str:
    m_txt = "1 Month" if months == 1 else f"{months} Months"
    if months == 1:
        return f"{m_txt} — ${price} [Launch Price]"
    full = base_1m * months
    pct = int(round((1.0 - (price / full)) * 100)) if full > 0 else 0
    return f"{m_txt} — ${price} [Save {pct}%]" if pct > 0 else f"{m_txt} — ${price}"


def build_plans(prices: dict[str, int]) -> dict[str, tuple[str, int, int]]:
    p1 = max(1, int(prices.get("1", 15)))
    out = {}
    for key, months in (("1", 1), ("3", 3), ("6", 6), ("12", 12)):
        default_p = DEFAULT_PLANS[key][2]
        price = max(1, int(prices.get(key, default_p)))
        out[key] = (_format_plan_label(months, price, float(p1)), months, price)
    return out


def get_live_plans() -> dict[str, tuple[str, int, int]]:
    url, headers = _sb_headers()
    if not url or not headers["apikey"]:
        return dict(DEFAULT_PLANS)
    try:
        req = urllib.request.Request(
            f"{url}/rest/v1/app_settings?id=eq.1&select=plans_json",
            headers=headers,
        )
        with urllib.request.urlopen(req, timeout=5) as resp:
            rows = json.loads(resp.read().decode("utf-8"))
        raw = (rows[0].get("plans_json") or "").strip() if rows else ""
        if raw:
            parsed = json.loads(raw)
            if isinstance(parsed, dict):
                return build_plans({k: int(v) for k, v in parsed.items()})
    except Exception:
        pass
    return dict(DEFAULT_PLANS)


def get_billing_settings() -> dict:
    plans = get_live_plans()
    return {"plans": plans, "prices": {k: v[2] for k, v in plans.items()}}


def save_plan_prices(prices: dict[str, int]) -> None:
    url, headers = _sb_headers()
    headers["Prefer"] = "resolution=merge-duplicates"
    clean = {k: max(1, int(prices[k])) for k in ("1", "3", "6", "12")}
    payload = json.dumps({"id": 1, "plans_json": json.dumps(clean)}).encode("utf-8")
    req = urllib.request.Request(
        f"{url}/rest/v1/app_settings",
        data=payload,
        headers=headers,
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=6):
        pass
