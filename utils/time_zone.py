from datetime import datetime, timezone
from zoneinfo import ZoneInfo


def get_user_timezone(tz_name: str = "Africa/Lagos") -> ZoneInfo:
    try:
        return ZoneInfo(tz_name or "Africa/Lagos")
    except Exception:
        return ZoneInfo("UTC")


def format_local_dt(
    ts_val,
    fmt: str = "%d/%m/%Y %H:%M",
    include_tz: bool = True,
    tz_name: str = "Africa/Lagos",
) -> str:
    if not ts_val:
        return "N/A"
    try:
        if isinstance(ts_val, str):
            dt = datetime.fromisoformat(ts_val.replace("Z", "+00:00"))
        elif isinstance(ts_val, datetime):
            dt = ts_val
        else:
            return str(ts_val)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        local_dt = dt.astimezone(get_user_timezone(tz_name))
        formatted = local_dt.strftime(fmt)
        if include_tz:
            tz_abbr = local_dt.tzname() or "UTC"
            if tz_abbr in ("+01", "GMT+1"):
                tz_abbr = "WAT"
            return f"{formatted} {tz_abbr}"
        return formatted
    except Exception:
        return str(ts_val)
