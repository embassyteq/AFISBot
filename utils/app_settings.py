import json
import os
import urllib.request

DEFAULT_PLANS = {
    "1": ("1 Month — $15 [Launch Price]", 1, 15),
    "3": ("3 Months — $40 [Save 11%]", 3, 40),
    "6": ("6 Months — $70 [Save 22%]", 6, 70),
    "12": ("12 Months — $120 [Save 33%]", 12, 120),
}

DEFAULT_TAGS = {
    "1": "Launch Price",
    "3": "Save 11%",
    "6": "Save 22%",
    "12": "Save 33%",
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

def _format_plan_label(months: int, price: int, tag: str) -> str:
    m_txt = "1 Month" if months == 1 else f"{months} Months"
    clean_tag = (tag or "").strip().strip("[]")
    return f"{m_txt} — ${price} [{clean_tag}]" if clean_tag else f"{m_txt} — ${price}"

def _auto_tag(months: int, price: int, base_1m: float) -> str:
    if months == 1:
        return "Launch Price"
    full = base_1m * months
    pct = int(round((1.0 - (price / full)) * 100)) if full > 0 else 0
    return f"Save {pct}%" if pct > 0 else ""

def build_plans(
    prices: dict[str, int], tags: dict[str, str] | None = None
) -> dict[str, tuple[str, int, int]]:
    p1 = max(1, int(prices.get("1", 15)))
    out = {}
    for key, months in (("1", 1), ("3", 3), ("6", 6), ("12", 12)):
        default_p = DEFAULT_PLANS[key][2]
        price = max(1, int(prices.get(key, default_p)))
        if tags is not None and key in tags:
            tag = str(tags[key] or "")
        else:
            tag = _auto_tag(months, price, float(p1))
        out[key] = (_format_plan_label(months, price, tag), months, price)
    return out

def _fetch_raw_billing() -> tuple[dict[str, int], dict[str, str]]:
    prices = {k: DEFAULT_PLANS[k][2] for k in ("1", "3", "6", "12")}
    tags = dict(DEFAULT_TAGS)
    url, headers = _sb_headers()
    if not url or not headers["apikey"]:
        return prices, tags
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
                if "prices" in parsed and isinstance(parsed["prices"], dict):
                    for k in prices:
                        if k in parsed["prices"]:
                            prices[k] = max(1, int(parsed["prices"][k]))
                    if isinstance(parsed.get("tags"), dict):
                        for k in tags:
                            if k in parsed["tags"]:
                                tags[k] = str(parsed["tags"][k] or "")
                else:
                    for k in prices:
                        if k in parsed:
                            prices[k] = max(1, int(parsed[k]))
                    p1 = float(prices["1"])
                    for k, m in (("1", 1), ("3", 3), ("6", 6), ("12", 12)):
                        tags[k] = _auto_tag(m, prices[k], p1)
    except Exception:
        pass
    return prices, tags

def get_live_plans() -> dict[str, tuple[str, int, int]]:
    prices, tags = _fetch_raw_billing()
    return build_plans(prices, tags)

def get_billing_settings() -> dict:
    prices, tags = _fetch_raw_billing()
    plans = build_plans(prices, tags)
    return {"plans": plans, "prices": prices, "tags": tags}

def _persist_billing(prices: dict[str, int], tags: dict[str, str]) -> None:
    url, headers = _sb_headers()
    headers["Prefer"] = "resolution=merge-duplicates"
    clean_p = {k: max(1, int(prices[k])) for k in ("1", "3", "6", "12")}
    clean_t = {k: str(tags.get(k, "") or "").strip() for k in ("1", "3", "6", "12")}
    payload = json.dumps(
        {"id": 1, "plans_json": json.dumps({"prices": clean_p, "tags": clean_t})}
    ).encode("utf-8")
    req = urllib.request.Request(
        f"{url}/rest/v1/app_settings",
        data=payload,
        headers=headers,
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=6):
        pass

def save_plan_prices(prices: dict[str, int]) -> None:
    _, tags = _fetch_raw_billing()
    _persist_billing(prices, tags)

def save_plan_tags(tags: dict[str, str]) -> None:
    prices, _ = _fetch_raw_billing()
    _persist_billing(prices, tags)
