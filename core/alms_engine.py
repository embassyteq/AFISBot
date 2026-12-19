from __future__ import annotations
from dataclasses import dataclass, field
from zoneinfo import ZoneInfo
import numpy as np
import pandas as pd
from routes.risk_set import build_user_risk_policy, get_symbol_sl_bounds

NY_TZ = ZoneInfo("America/New_York")

@dataclass
class TradeCandidate:
    symbol: str
    strategy_module: str
    direction: str
    setup_model: str
    signal_time: str
    trigger_time: str
    retest_time: str
    last_closed_candle_time: str
    entry: float
    invalidation_price: float
    sl: float
    tp: float
    risk_dist: float
    reward_dist: float
    rr: float
    session: str
    liquidity_level: float
    sweep_time: str
    setup_event_id: str
    sweep_extreme: float
    structure_evidence: str
    fvg_evidence: str
    rationale: str
    expiry_condition: str
    extra: dict = field(default_factory=dict)

def compute_indicators(df: pd.DataFrame) -> pd.DataFrame:
    data = df.copy()
    data["ema_50"] = data["close"].ewm(span=50, adjust=False).mean()
    data["ema_200"] = data["close"].ewm(span=200, adjust=False).mean()
    hl = data["high"] - data["low"]
    hc = (data["high"] - data["close"].shift()).abs()
    lc = (data["low"] - data["close"].shift()).abs()
    tr = pd.concat([hl, hc, lc], axis=1).max(axis=1)
    data["atr_14"] = tr.ewm(alpha=1 / 14, adjust=False).mean()
    up = data["high"].diff()
    dn = -data["low"].diff()
    plus_dm = np.where((up > dn) & (up > 0), up, 0.0)
    minus_dm = np.where((dn > up) & (dn > 0), dn, 0.0)
    plus_di = 100 * pd.Series(plus_dm, index=data.index).ewm(alpha=1 / 14, adjust=False).mean() / data["atr_14"]
    minus_di = 100 * pd.Series(minus_dm, index=data.index).ewm(alpha=1 / 14, adjust=False).mean() / data["atr_14"]
    dx = (100 * (plus_di - minus_di).abs() / (plus_di + minus_di)).replace([np.inf, -np.inf], np.nan).fillna(0)
    data["adx_14"] = dx.ewm(alpha=1 / 14, adjust=False).mean()
    data["ema_sep_atr"] = (data["ema_50"] - data["ema_200"]).abs() / data["atr_14"]
    data["ema_50_slope"] = (data["ema_50"] - data["ema_50"].shift(5)) / data["atr_14"]
    return data
def _normalize_symbol(symbol: str) -> str:
    sym = str(symbol or "").upper().strip()
    if sym in ("GBPUSD", "GBP/USD", "GBPUSD=X"):
        return "GBPUSD"
    if sym in ("XAUUSD", "XAU/USD", "GC=F", "GOLD"):
        return "XAUUSD"
    return ""

def _validate_ohlc_frame(df: pd.DataFrame, min_rows: int = 10) -> bool:
    if df is None or len(df) < min_rows:
        return False
    req = {"open", "high", "low", "close"}
    if not req.issubset(set(df.columns)):
        return False
    if not df.index.is_monotonic_increasing:
        return False
    tail = df.tail(min_rows)
    if tail[["open", "high", "low", "close"]].isna().any().any():
        return False
    if (tail["high"] < tail["low"]).any():
        return False
    return True

def _validate_candidate(sig: dict, norm_sym: str, policy: dict) -> tuple[bool, str, dict]:
    if not isinstance(sig, dict):
        return False, "Malformed candidate", {}
    direction = str(sig.get("direction") or "").upper().strip()
    if direction not in ("BUY", "SELL"):
        return False, "Invalid direction", {}

    entry = float(sig.get("entry") or 0.0)
    sl = float(sig.get("sl") or 0.0)
    tp = float(sig.get("tp") or 0.0)
    if entry <= 0 or sl <= 0 or tp <= 0:
        return False, "Missing or non-positive price levels", {}

    risk_dist = abs(entry - sl)
    if risk_dist <= 0:
        return False, "Non-positive stop distance", {}

    if direction == "BUY" and not (sl < entry < tp):
        return False, "Invalid BUY price ordering", {}
    if direction == "SELL" and not (tp < entry < sl):
        return False, "Invalid SELL price ordering", {}

    sl_min, sl_max = get_symbol_sl_bounds(policy, norm_sym)
    if sl_min is not None and risk_dist < float(sl_min) - 1e-9:
        return False, "Stop distance below configured user minimum", {}
    if sl_max is not None and risk_dist > float(sl_max) + 1e-9:
        return False, "Stop distance above configured user maximum", {}

    digits = 2 if norm_sym == "XAUUSD" else 5
    measured_rr = abs(tp - entry) / risk_dist
    user_min_rr = policy.get("min_rr")
    if user_min_rr is not None and measured_rr + 1e-9 < float(user_min_rr):
        return False, "Candidate RR below configured user minimum", {}
    sweep_ts = str(sig.get("sweep_time") or "").strip()
    trigger_ts = str(sig.get("trigger_time") or "").strip()
    event_id = str(sig.get("setup_event_id") or "").strip()
    retest_ts = str(sig.get("retest_time") or "").strip()
    if not sweep_ts or not trigger_ts or not event_id or not retest_ts:
        return False, "Missing sweep/trigger/retest timestamp or unique setup event ID", {}
    try:
        sweep_dt = pd.Timestamp(sweep_ts)
        trigger_dt = pd.Timestamp(trigger_ts)
        retest_dt = pd.Timestamp(retest_ts)
        if sweep_dt.tzinfo is None and trigger_dt.tzinfo is not None:
            sweep_dt = sweep_dt.tz_localize(trigger_dt.tzinfo)
        if trigger_dt.tzinfo is None and sweep_dt.tzinfo is not None:
            trigger_dt = trigger_dt.tz_localize(sweep_dt.tzinfo)
        if retest_dt.tzinfo is None and trigger_dt.tzinfo is not None:
            retest_dt = retest_dt.tz_localize(trigger_dt.tzinfo)
        if trigger_dt < sweep_dt or retest_dt < trigger_dt:
            return False, "Trigger/retest chronology is invalid", {}
    except Exception:
        return False, "Invalid trigger chronology timestamps", {}

    clean = dict(sig)
    clean["symbol"] = norm_sym
    clean["direction"] = direction
    clean["entry"] = round(entry, digits)
    clean["sl"] = round(sl, digits)
    clean["tp"] = round(tp, digits)
    clean["rr"] = round(measured_rr, 4)
    clean["reward_dist"] = round(abs(tp - entry), digits)
    clean["risk_dist"] = round(risk_dist, digits)
    clean["use_be"] = bool(policy.get("use_be", False))
    clean["setup_event_id"] = event_id
    clean["trigger_time"] = trigger_ts
    clean["retest_time"] = retest_ts
    clean.setdefault("sweep_extreme", float(sig.get("sweep_extreme") or sig.get("invalidation_price") or 0.0))
    clean["structure_evidence"] = f"H4={sig.get('h4_state', 'UNKNOWN')}; H1={sig.get('h1_state', 'UNKNOWN')}"
    clean.setdefault("expiry_condition", "M5 retest confirmation is valid only while signal age is <=10 minutes")
    return True, "OK", clean
def evaluate_alms_setup(
    m5: pd.DataFrame,
    m15: pd.DataFrame,
    h1: pd.DataFrame,
    h4: pd.DataFrame,
    min_rr: float | None = None,
    symbol: str = "",
    risk_policy: dict | None = None,
) -> dict:
    from core.gbp_usd import evaluate_gbpusd_setup
    from core.xau_usd import evaluate_xauusd_setup

    norm_sym = _normalize_symbol(symbol)
    if not norm_sym:
        return {
            "signal": None,
            "stage": f"Rejected: unsupported or missing symbol '{symbol}'",
            "h4": "UNKNOWN",
            "h1": "UNKNOWN",
        }

    policy = build_user_risk_policy(risk_policy if risk_policy is not None else {"min_rr": min_rr})
    allowed_pair = str(policy.get("trade_pair") or "All Pairs")
    if allowed_pair in ("GBPUSD", "XAUUSD") and allowed_pair != norm_sym:
        return {
            "signal": None,
            "stage": f"Skipped: active pair filter set to {allowed_pair}",
            "h4": "UNKNOWN",
            "h1": "UNKNOWN",
        }

    if not (_validate_ohlc_frame(m5, 25) and _validate_ohlc_frame(m15, 35) and _validate_ohlc_frame(h1, 65) and _validate_ohlc_frame(h4, 30)):
        return {
            "signal": None,
            "stage": "Awaiting complete valid multi-timeframe OHLC data",
            "h4": "RANGING",
            "h1": "RANGING",
        }

    raw_res = (
        evaluate_xauusd_setup(m5, m15, h1, h4)
        if norm_sym == "XAUUSD"
        else evaluate_gbpusd_setup(m5, m15, h1, h4)
    )

    sig = raw_res.get("signal")
    if sig is None:
        return raw_res

    ok, reason, clean_sig = _validate_candidate(sig, norm_sym, policy)
    if not ok:
        raw_res["signal"] = None
        raw_res["stage"] = f"Engine rejected candidate: {reason}"
        return raw_res

    raw_res["signal"] = clean_sig
    return raw_res
def _ny_trading_day(ts: pd.Timestamp) -> str:
    t = pd.Timestamp(ts)
    t_ny = t.tz_convert(NY_TZ) if t.tzinfo is not None else t.tz_localize("UTC").tz_convert(NY_TZ)
    return (t_ny + pd.Timedelta(hours=7)).strftime("%Y-%m-%d")

def _simulate_bar_exit(
    tr: dict,
    m15_bar: pd.Series,
    m5_slice: pd.DataFrame,
    spread_cost: float,
    fallback_to_m15: bool = True,
    use_be: bool = False,
) -> tuple[bool, str, float]:
    if m5_slice is None or m5_slice.empty:
        if not fallback_to_m15:
            return False, "", 0.0
        sub_bars = pd.DataFrame([m15_bar])
    else:
        sub_bars = m5_slice.sort_index()

    for _, sb in sub_bars.iterrows():
        hi = float(sb["high"])
        lo = float(sb["low"])
        if tr["direction"] == "BUY":
            if lo <= tr["sl"]:
                exit_tag = "BE" if tr.get("be_moved") else "SL"
                pnl = -spread_cost if exit_tag == "BE" else -tr["risk_amt"] - spread_cost
                return True, exit_tag, pnl
            if hi >= tr["tp"]:
                return True, "TP", (tr["risk_amt"] * tr["rr"]) - spread_cost
            if use_be and not tr.get("be_moved") and tr["risk_dist"] > 0 and hi >= tr["entry"] + tr["risk_dist"]:
                tr["sl"] = tr["entry"]
                tr["be_moved"] = True
        else:
            if hi >= tr["sl"]:
                exit_tag = "BE" if tr.get("be_moved") else "SL"
                pnl = -spread_cost if exit_tag == "BE" else -tr["risk_amt"] - spread_cost
                return True, exit_tag, pnl
            if lo <= tr["tp"]:
                return True, "TP", (tr["risk_amt"] * tr["rr"]) - spread_cost
            if use_be and not tr.get("be_moved") and tr["risk_dist"] > 0 and lo <= tr["entry"] - tr["risk_dist"]:
                tr["sl"] = tr["entry"]
                tr["be_moved"] = True

    return False, "", 0.0
def run_mobile_backtest(
    m5: pd.DataFrame,
    m15: pd.DataFrame,
    h1: pd.DataFrame,
    h4: pd.DataFrame,
    risk_pct: float | None = None,
    min_rr: float | None = None,
    start_bal: float = 10000.0,
    max_daily_trades: int | None = None,
    max_open_trades: int | None = None,
    daily_loss_limit_pct: float | None = None,
    symbol: str = "GBPUSD",
    ai_classifier=None,
    cloud=None,
    risk_policy: dict | None = None,
):
    norm_sym = _normalize_symbol(symbol)
    if not norm_sym:
        return pd.DataFrame(), start_bal

    policy = build_user_risk_policy(
        risk_policy
        if risk_policy is not None
        else {
            "risk_per_trade_pct": risk_pct,
            "min_rr": min_rr,
            "max_daily_trades": max_daily_trades,
            "max_open_trades": max_open_trades,
            "daily_loss_limit_pct": daily_loss_limit_pct,
        }
    )
    eff_risk_pct = policy.get("risk_per_trade_pct")
    cap_daily = policy.get("max_daily_trades")
    cap_open = policy.get("max_open_trades")
    cap_dd_pct = policy.get("daily_loss_limit_pct")
    use_be = bool(policy.get("use_be", False))

    balance = float(start_bal)
    trades = []
    open_trades = []
    taken_signals = set()

    current_day = None
    day_start_bal = balance
    daily_trades_taken = 0
    daily_locked = False
    for i in range(210, len(m15) - 1):
        ts = m15.index[i]
        next_ts = m15.index[i + 1]
        bar = m15.iloc[i]
        trade_day = _ny_trading_day(ts)

        if current_day != trade_day:
            current_day = trade_day
            day_start_bal = balance
            daily_trades_taken = 0
            daily_locked = False

        m5_sub = m5.loc[(m5.index >= ts) & (m5.index < next_ts)]
        still_open = []
        for tr in open_trades:
            spread_cost = round(tr["risk_amt"] * 0.03, 2)
            closed, res_lbl, pnl = _simulate_bar_exit(tr, bar, m5_sub, spread_cost, use_be=use_be)
            if closed:
                balance += pnl
                tr["exit_time"] = ts
                tr["result"] = res_lbl
                tr["pnl"] = round(pnl, 2)
                tr["balance"] = round(balance, 2)
                trades.append(tr)
                if ai_classifier is not None and hasattr(ai_classifier, "observe_closed_trade"):
                    ai_classifier.observe_closed_trade(
                        symbol=norm_sym, direction=tr["direction"], entry_time=str(tr["entry_time"]),
                        entry=tr["entry"], sl=tr["sl"], tp=tr["tp"], rr=tr["rr"],
                        pnl=tr["pnl"], result=res_lbl, features=tr.get("features"),
                        setup_model=tr.get("setup_model", ""),
                    )
            else:
                still_open.append(tr)
        open_trades = still_open

        if cap_dd_pct is not None and float(cap_dd_pct) > 0 and day_start_bal > 0:
            close_px = float(bar["close"])
            unrealized = sum(
                tr["risk_amt"] * (((close_px - tr["entry"]) if tr["direction"] == "BUY" else (tr["entry"] - close_px)) / tr["risk_dist"])
                for tr in open_trades
            )
            if ((day_start_bal - (balance + unrealized)) / day_start_bal) * 100.0 >= float(cap_dd_pct):
                daily_locked = True

        if eff_risk_pct is None or float(eff_risk_pct) <= 0 or daily_locked:
            continue
        if cap_daily is not None and daily_trades_taken >= int(cap_daily):
            continue
        if cap_open is not None and len(open_trades) >= int(cap_open):
            continue
        m15_win, h1_win, h4_win, m5_win = m15.iloc[: i + 1].tail(240), h1.loc[:ts].tail(240), h4.loc[:ts].tail(240), m5.loc[:ts].tail(80)
        sig = evaluate_alms_setup(m5_win, m15_win, h1_win, h4_win, symbol=norm_sym, risk_policy=policy).get("signal")
        if sig:
            sig_id = (norm_sym, sig.get("setup_model", ""), sig["direction"], str(sig["sweep_time"]), trade_day)
            if sig_id in taken_signals:
                continue
            feat_arr, feat_list = None, None
            if ai_classifier is not None:
                bar_dt = ts.to_pydatetime() if hasattr(ts, "to_pydatetime") else None
                feat_arr = ai_classifier.extract_features(m15_win, h1_win, h4_win, sig["rr"], bar_time=bar_dt, direction=sig["direction"], setup_context=sig)
                feat_list = [float(v) for v in feat_arr.flatten()]
                sc = ai_classifier.score_setup(m15_win, h1_win, h4_win, sig["rr"], bar_time=bar_dt, symbol=norm_sym, direction=sig["direction"], setup_context=sig)
                ok_ai, _ = ai_classifier.evaluate_trade_filter(norm_sym, sig["direction"], sig["rr"], sc["ai_win_prob"], bar_time=bar_dt, sl=sig["sl"], tp=sig["tp"], is_backtest=True, features=feat_arr)
                if not ok_ai:
                    continue
            if m5_sub is None or m5_sub.empty:
                continue
            entry_price = float(sig["entry"])
            fill_mask = (m5_sub["low"] <= entry_price) & (m5_sub["high"] >= entry_price)
            fill_positions = np.flatnonzero(fill_mask.to_numpy())
            if len(fill_positions) == 0:
                continue
            fill_pos = int(fill_positions[0])
            fill_bar = m5_sub.iloc[fill_pos]
            taken_signals.add(sig_id)
            daily_trades_taken += 1
            trade = {
                "entry_time": ts,
                "direction": sig["direction"],
                "entry": entry_price,
                "sl": sig["sl"],
                "tp": sig["tp"],
                "rr": sig["rr"],
                "be_moved": False,
                "setup_model": sig.get("setup_model", ""),
                "setup_event_id": sig.get("setup_event_id", ""),
                "session": sig.get("session", ""),
                "features": feat_list,
                "risk_dist": sig["risk_dist"],
                "risk_amt": balance * (float(eff_risk_pct) / 100.0),
            }
            spread_cost = round(trade["risk_amt"] * 0.03, 2)
            stop_hit_on_fill_bar = (
                float(fill_bar["low"]) <= trade["sl"]
                if trade["direction"] == "BUY"
                else float(fill_bar["high"]) >= trade["sl"]
            )
            if stop_hit_on_fill_bar:
                balance -= trade["risk_amt"] + spread_cost
                trade.update({"exit_time": fill_bar.name, "exit_price": trade["sl"], "exit_reason": "SL_ON_FILL_CANDLE", "result": "SL", "pnl": round(-trade["risk_amt"] - spread_cost, 2), "balance": round(balance, 2)})
                trades.append(trade)
                if ai_classifier is not None and hasattr(ai_classifier, "observe_closed_trade"):
                    ai_classifier.observe_closed_trade(
                        symbol=norm_sym, direction=trade["direction"], entry_time=str(trade["entry_time"]),
                        entry=trade["entry"], sl=trade["sl"], tp=trade["tp"], rr=trade["rr"],
                        pnl=trade["pnl"], result="SL", features=trade.get("features"),
                        setup_model=trade.get("setup_model", ""),
                    )
                continue
            later_m5 = m5_sub.iloc[fill_pos + 1:]
            closed, res_lbl, pnl = _simulate_bar_exit(
                trade, bar, later_m5, spread_cost, fallback_to_m15=False, use_be=use_be
            )
            if closed:
                balance += pnl
                trade.update({"exit_time": next_ts, "exit_reason": res_lbl, "result": res_lbl, "pnl": round(pnl, 2), "balance": round(balance, 2)})
                trades.append(trade)
                if ai_classifier is not None and hasattr(ai_classifier, "observe_closed_trade"):
                    ai_classifier.observe_closed_trade(
                        symbol=norm_sym, direction=trade["direction"], entry_time=str(trade["entry_time"]),
                        entry=trade["entry"], sl=trade["sl"], tp=trade["tp"], rr=trade["rr"],
                        pnl=trade["pnl"], result=res_lbl, features=trade.get("features"),
                        setup_model=trade.get("setup_model", ""),
                    )
            else:
                open_trades.append(trade)

    if open_trades and len(m15) >= 2:
        final_ts = m15.index[-2]
        final_px = float(m15["close"].iloc[-2])
        for trade in open_trades:
            move = (final_px - trade["entry"]) if trade["direction"] == "BUY" else (trade["entry"] - final_px)
            gross = trade["risk_amt"] * (move / trade["risk_dist"]) if trade["risk_dist"] > 0 else 0.0
            cost = round(trade["risk_amt"] * 0.03, 2)
            pnl = round(gross - cost, 2)
            balance += pnl
            trade.update({"exit_time": final_ts, "exit_price": final_px, "exit_reason": "END_OF_TEST", "result": "END_OF_TEST", "pnl": pnl, "balance": round(balance, 2)})
            trades.append(trade)
            if ai_classifier is not None and hasattr(ai_classifier, "observe_closed_trade"):
                ai_classifier.observe_closed_trade(
                    symbol=norm_sym, direction=trade["direction"], entry_time=str(trade["entry_time"]),
                    entry=trade["entry"], sl=trade["sl"], tp=trade["tp"], rr=trade["rr"],
                    pnl=trade["pnl"], result="END_OF_TEST", features=trade.get("features"),
                    setup_model=trade.get("setup_model", ""),
                )

    if trades:
        df_out = pd.DataFrame(trades).sort_values("entry_time").reset_index(drop=True)
        if ai_classifier is not None and hasattr(ai_classifier, "learn_from_backtest"):
            ai_classifier.learn_from_backtest(norm_sym, df_out, cloud=cloud)
        return df_out, balance
    return pd.DataFrame(trades), balance
