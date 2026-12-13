import os


def _normalize_tg_url(env_name: str) -> str:
    val = os.getenv(env_name, "").strip()
    if not val:
        return ""
    if val.startswith(("http://", "https://", "tg://")):
        return val
    return f"https://t.me{val.lstrip('@')}"


def get_telegram_links() -> dict[str, str]:
    return {
        "telegram_bot_url": _normalize_tg_url("TELEGRAM_BOT_URL"),
        "telegram_id_bot_url": _normalize_tg_url("TELEGRAM_ID_BOT_URL"),
    }

