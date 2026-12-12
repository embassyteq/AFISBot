from datetime import datetime, timedelta, timezone
from urllib.parse import quote_plus
import pandas as pd
import yfinance as yf
from fastapi import APIRouter, Request, Form
from fastapi.responses import HTMLResponse, RedirectResponse

from routes.shared import (
    templates,
    cloud,
    get_current_user,
    get_home_win_rate,
    get_base_context,
)
from utils.time_zone import format_local_dt, get_user_timezone
from core.alms_engine import evaluate_alms_setup, run_mobile_backtest
from ai.setup_classifier import AFISShadowClassifier

router = APIRouter()

def _dash_redirect(section: str = "", ok: str = "", warn: str = "") -> RedirectResponse:
    params = []
    if section:
        params.append(f"section={quote_plus(section)}")
    if ok:
        params.append(f"ok={quote_plus(ok)}")
    if warn:
        params.append(f"warn={quote_plus(warn)}")
    qs = f"?{'&'.join(params)}" if params else ""
    anchor = f"#sec-{section}" if section else ""
    return RedirectResponse(url=f"/dashboard{qs}{anchor}", status_code=303)

def _get_profile_and_status(user: dict) -> tuple[dict, bool, str, str]:
    uname = user["username"]
    is_own = bool(user.get("is_owner", False))
    rec = (
        next(
            iter(
                cloud.client.table("afis_users")
                .select("*")
                .eq("username", uname)
                .execute()
                .data
                or []
            ),
            {},
        )
        if cloud.client
        else {}
    )
    if is_own:
        return rec, False, "Unlimited [Lifetime]", ""

    exp_str = rec.get("expires_at") or ""
    if exp_str:
        exp_dt = datetime.fromisoformat(exp_str.replace("Z", "+00:00"))
        secs = (exp_dt - datetime.now(timezone.utc)).total_seconds()
        days = max(0, int((secs + 86399) // 86400))
        if secs <= 0 or not rec.get("license_active", False):
            return rec, True, "Expired [0 days remaining]", ""
        unit = "day" if days == 1 else "days"
        warn = (
            f"⏳ License Expiration Notice: You have {days} {unit} left "
            f"[{format_local_dt(exp_dt)}]."
            if days <= 11
            else ""
        )
        return rec, False, f"Active [{days} {unit} remaining]", warn
    if not rec.get("license_active", False):
        return rec, True, "Expired [0 days remaining]", ""
    return rec, False, "Active", ""

def _extract_trade_date(row: dict, user_zi) -> str:
    candidate_keys = [
        "created_at",
        "opened_at",
        "closed_at",
        "trade_time",
        "entry_time",
        "timestamp",
        "updated_at",
        "date",
        "time",
    ]
    for k in row.keys():
        kl = str(k).lower()
        if any(tok in kl for tok in ("time", "date", "_at")) and k not in candidate_keys:
            candidate_keys.append(k)

    for key in candidate_keys:
        val = row.get(key)
        if val is None or (isinstance(val, float) and pd.isna(val)):
            continue
        sval = str(val).strip()
        if not sval or sval.lower() in ("none", "nat", "null", "nan"):
            continue
        if sval.isdigit():
            num = int(sval)
            unit = "ms" if num > 10**11 else "s"
            ts_parsed = pd.to_datetime(num, unit=unit, utc=True, errors="coerce")
        else:
            ts_parsed = pd.to_datetime(sval, utc=True, errors="coerce")
        if pd.notna(ts_parsed):
            return ts_parsed.tz_convert(user_zi).strftime("%Y-%m-%d %H:%M %Z")
        return sval
    return "-"

def _compute_trade_rr_display(row: dict, pnl_val: float | None, status_up: str) -> str:
    try:
        entry = float(row.get("entry_price") or 0.0)
        sl = float(row.get("stop_loss") or 0.0)
        tp = float(row.get("take_profit") or 0.0)
        lots = float(row.get("lots") or 0.0)
        sym = str(row.get("symbol") or "").upper()
        stop_dist = abs(entry - sl)

        if stop_dist > 0:
            if status_up != "OPEN" and pnl_val is not None and lots > 0:
                contract_size = 100.0 if "XAU" in sym else 100000.0
                risk_usd = stop_dist * lots * contract_size
                if risk_usd > 0:
                    realized = round(pnl_val / risk_usd, 2)
                    return f"1:{realized:g}"
            reward_dist = abs(tp - entry)
            if reward_dist > 0:
                target_rr = round(reward_dist / stop_dist, 2)
                return f"1:{target_rr:g}"
    except Exception:
        pass
    raw_rr = row.get("rr_ratio")
    return f"1:{raw_rr}" if raw_rr is not None and str(raw_rr).strip() != "" else "-"

@router.get("/dashboard", response_class=HTMLResponse)
async def dashboard_page(
    request: Request,
    all: str = "1",
    section: str = "",
    ok: str = "",
    warn: str = "",
    scan_data: dict | None = None,
):
    user = get_current_user(request)
    if not user:
        return RedirectResponse(url="/", status_code=303)
    profile, is_exp, lic_status, exp_warn = _get_profile_and_status(user)
    if is_exp:
        return RedirectResponse(url="/expired", status_code=303)

    is_own = bool(user.get("is_owner", False))
    show_all = is_own and (all == "1")
    df = cloud.fetch_trades(
        limit=50 if show_all else 25,
        username=None if show_all else user["username"],
    )
    user_zi = get_user_timezone()
    trades = []
    if not df.empty:
        for row in df.to_dict(orient="records"):
            date_str = _extract_trade_date(row, user_zi)
            status_up = str(row.get("status") or "").upper()
            pnl_raw = row.get("pnl")
            pnl_val = float(pnl_raw) if pnl_raw is not None and str(pnl_raw).strip() != "" and not pd.isna(pnl_raw) else None
            is_win = status_up == "WIN" or (pnl_val is not None and pnl_val > 0)
            is_loss = status_up == "LOSS" or (pnl_val is not None and pnl_val < 0)
            ai_raw = row.get("ai_win_prob")
            ai_str = f"{ai_raw}%" if ai_raw is not None and str(ai_raw).strip() != "" and not pd.isna(ai_raw) else "0%"

            trades.append({
                "date_str": date_str,
                "username": str(row.get("username") or "-"),
                "symbol": str(row.get("symbol") or "-"),
                "direction": str(row.get("direction") or "-"),
                "entry_price": row.get("entry_price") if row.get("entry_price") is not None else "-",
                "stop_loss": row.get("stop_loss") if row.get("stop_loss") is not None else "-",
                "take_profit": row.get("take_profit") if row.get("take_profit") is not None else "-",
                "rr_display": _compute_trade_rr_display(row, pnl_val, status_up),
                "ai_str": ai_str,
                "status": status_up or "-",
                "pnl_fmt": f"${pnl_val:+,.2f}" if pnl_val is not None else "-",
                "is_win": is_win,
                "is_loss": is_loss,
            })

    raw_scan = profile.get("ctrader_last_scan")
    last_scan_local = (
        format_local_dt(raw_scan) if raw_scan else "Waiting for first scan..."
    )
    raw_tok_exp = profile.get("ctrader_token_expires_at")
    tok_exp_local = format_local_dt(raw_tok_exp) if raw_tok_exp else ""
    raw_status = str(profile.get("ctrader_status") or "").upper()
    if profile.get("ctrader_account_id") and not profile.get("ctrader_access_token"):
        raw_status = "REJECTED"
    elif not profile.get("ctrader_account_id"):
        raw_status = "UNCONFIGURED"
    elif raw_status not in ("CONNECTED", "REJECTED"):
        raw_status = "PENDING"

    ctx = get_base_context(request, "AFISBot Client", "AFISBot Client", user)
    ctx.update(
        {
            "win_rate_label": get_home_win_rate(),
            "cfg": cloud.get_user_settings(user["username"]),
            "profile": profile,
            "license_status": lic_status,
            "telegram_chat_id": profile.get("telegram_chat_id", ""),
            "expiry_warning": exp_warn,
            "db_connected": cloud.is_connected(),
            "trades": trades,
            "show_all": show_all,
            "flash_section": section,
            "flash_ok": ok,
            "flash_warn": warn,
            "scan_data": scan_data,
            "ctrader_status": raw_status,
            "ctrader_status_msg": profile.get("ctrader_status_msg") or "",
            "ctrader_equity": float(profile.get("ctrader_equity") or 0.0),
            "ctrader_last_scan": last_scan_local,
            "ctrader_token_expiry": tok_exp_local,
            "ctrader_auto_renew": bool(
                (profile.get("ctrader_refresh_token") or "").strip()
            ),
        }
    )
    return templates.TemplateResponse("dashboard.html", ctx)

<hr class="divider" />

<h2 class="sec-title">📡 Live Trade Journal</h2>
{% if user.is_owner %}
<a href="/dashboard?all={{ '0' if show_all else '1' }}" class="toggle-row">
  <span class="toggle-pill {{ 'on' if show_all else '' }}"></span>
  <span>Show All Users' Trades [AFISBot Admin View]</span>
</a>
{% endif %}

{% if trades %}
<div class="table-scroll">
  <table class="bt-table">
    <thead>
      <tr>
        <th>Date</th>
        {% if user.is_owner %}<th>Account</th>{% endif %}
        <th>Pair</th>
        <th>Side</th>
        <th>Entry</th>
        <th>SL</th>
        <th>TP</th>
        <th>R:R</th>
        <th>AI Shadow</th>
        <th>Result</th>
        <th>P&amp;L</th>
      </tr>
    </thead>
    <tbody>
      {% for t in trades %}
      <tr>
        <td>{{ t.date_str }}</td>
        {% if user.is_owner %}<td>{{ t.username }}</td>{% endif %}
        <td><strong>{{ t.symbol }}</strong></td>
        <td>{{ t.direction }}</td>
        <td>{{ t.entry_price }}</td>
        <td>{{ t.stop_loss }}</td>
        <td>{{ t.take_profit }}</td>
        <td>{{ t.rr_display }}</td>
        <td>{{ t.ai_str }}</td>
        <td class="{{ 'tag-win' if t.is_win else ('tag-loss' if t.is_loss else 'tag-be') }}">{{ t.status }}</td>
        <td class="{{ 'tag-win' if t.is_win else ('tag-loss' if t.is_loss else 'tag-be') }}">{{ t.pnl_fmt }}</td>
      </tr>
      {% endfor %}
    </tbody>
  </table>
</div>
{% else %}
<div class="info-banner">No live trades logged yet. Once your MT5 or cTrader engine executes a trade, it appears here automatically.</div>
{% endif %}

<hr class="divider" />

<div class="modal-backdrop" id="riskModal">
  <div class="modal-box">
    <div class="row-between" style="margin-bottom: 12px;">
      <strong>⚙️ Edit Risk Settings</strong>
      <button type="button" class="icon-btn" onclick="document.getElementById('riskModal').classList.remove('open');">✕</button>
    </div>
    <form method="post" action="/dashboard/risk">
      <label class="field-label">Risk Per Trade [%] [50% Max]</label>
      <input type="number" step="0.1" name="risk_per_trade_pct" value="{{ cfg.risk_per_trade_pct }}" required />

      <label class="field-label">Risk/Reward [1:5 Max]</label>
      <input type="number" step="0.1" name="min_rr" value="{{ cfg.min_rr }}" required />

      <label class="field-label">Max Trades / Day [5 Max]</label>
      <input type="number" name="max_daily_trades" value="{{ cfg.max_daily_trades }}" required />

      <label class="field-label">Max Open Trades [5 Max]</label>
      <input type="number" name="max_open_trades" value="{{ cfg.max_open_trades }}" required />

      <label class="field-label">Daily Loss Limit [%] [100% Max]</label>
      <input type="number" step="0.5" name="daily_loss_limit_pct" value="{{ cfg.daily_loss_limit_pct }}" required />

      <button type="submit" class="btn-primary">💾 Save Risk Settings</button>
    </form>
  </div>
</div>

<div class="modal-backdrop" id="brokerModal">
  <div class="modal-box">
    <div class="row-between" style="margin-bottom: 12px;">
      <strong>🔗 Edit Broker's Settings</strong>
      <button type="button" class="icon-btn" onclick="document.getElementById('brokerModal').classList.remove('open');">✕</button>
    </div>
    <form method="post" action="/dashboard/broker">
      <label class="field-label">cTrader Client ID</label>
      <input type="text" name="ctrader_client_id" value="{{ profile.ctrader_client_id or '' }}" />

      <label class="field-label">cTrader Client Secret</label>
      <input type="password" name="ctrader_client_secret" value="{{ profile.ctrader_client_secret or '' }}" />

      <label class="field-label">Account Access Token</label>
      <input type="password" name="ctrader_access_token" value="{{ profile.ctrader_access_token or '' }}" />

      <label class="field-label">Refresh Token [Optional • Auto-Renews Every 30d]</label>
      <input type="password" name="ctrader_refresh_token" value="{{ profile.ctrader_refresh_token or '' }}" />

      <label class="field-label">cTrader Account ID [Numeric]</label>
      <input type="text" name="ctrader_account_id" value="{{ profile.ctrader_account_id or '' }}" />

      <label class="field-label">Account Environment</label>
      <select name="ctrader_is_live">
        <option value="0" {% if not profile.ctrader_is_live %}selected{% endif %}>Demo Account</option>
        <option value="1" {% if profile.ctrader_is_live %}selected{% endif %}>Live Account</option>
      </select>

      <button type="submit" class="btn-primary">💾 Save Broker Connection</button>
    </form>
  </div>
</div>

<script>
(function () {
  var sec = "{{ flash_section or '' }}";
  if (sec) {
    var target = document.getElementById("sec-" + sec);
    if (target) target.scrollIntoView({ behavior: "smooth", block: "start" });
  }
})();
</script>
{% endblock %}

