from __future__ import annotations
from dataclasses import dataclass, field
from zoneinfo import ZoneInfo
import numpy as np
import pandas as pd

NY_TZ = ZoneInfo("America/New_York")

@dataclass
class TradeCandidate:
    symbol: str
    strategy_module: str
    direction: str
    setup_model: str
    signal_time: str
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
    sweep_extreme: float
    structure_evidence: str
    fvg_evidence: str
    rationale: str
    expiry_condition: str
    extra: dict = field(default_factory=dict)

def compute_indicators(df: pd.DataFrame) -> pd.DataFrame:
    """Shared technical indicator utility for feature extraction."""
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

def _validate_candidate(sig: dict, norm_sym: str, app_rr: float) -> tuple[bool, str, dict]:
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

    digits = 2 if norm_sym == "XAUUSD" else 5
    target_rr = max(2.0, min(5.0, float(app_rr)))
    cand_rr = float(sig.get("rr") or target_rr)
    if cand_rr < 2.0 or cand_rr > target_rr + 1e-6:
        cand_rr = target_rr
        tp = round(entry + cand_rr * risk_dist, digits) if direction == "BUY" else round(entry - cand_rr * risk_dist, digits)

    sweep_ts = str(sig.get("sweep_time") or "").strip()
    if not sweep_ts:
        return False, "Missing event timestamp for deduplication", {}

    clean = dict(sig)
    clean["symbol"] = norm_sym
    clean["direction"] = direction
    clean["entry"] = round(entry, digits)
    clean["sl"] = round(sl, digits)
    clean["tp"] = round(tp, digits)
    clean["rr"] = float(cand_rr)
    clean["risk_dist"] = round(risk_dist, digits)
    return True, "OK", clean

def evaluate_alms_setup(
    m5: pd.DataFrame,
    m15: pd.DataFrame,
    h1: pd.DataFrame,
    h4: pd.DataFrame,
    min_rr: float = 2.0,
    symbol: str = "",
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

    if not (_validate_ohlc_frame(m5, 25) and _validate_ohlc_frame(m15, 35) and _validate_ohlc_frame(h1, 65) and _validate_ohlc_frame(h4, 30)):
        return {
            "signal": None,
            "stage": "Awaiting complete valid multi-timeframe OHLC data",
            "h4": "RANGING",
            "h1": "RANGING",
        }

    app_rr = max(2.0, min(5.0, float(min_rr)))
    raw_res = (
        evaluate_xauusd_setup(m5, m15, h1, h4, min_rr=app_rr)
        if norm_sym == "XAUUSD"
        else evaluate_gbpusd_setup(m5, m15, h1, h4, min_rr=app_rr)
    )

    sig = raw_res.get("signal")
    if sig is None:
        return raw_res

    ok, reason, clean_sig = _validate_candidate(sig, norm_sym, app_rr)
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

def _simulate_bar_exit(tr: dict, m15_bar: pd.Series, m5_slice: pd.DataFrame, spread_cost: float) -> tuple[bool, str, float]:
    """
    Resolves intra-bar BE, trailing stop, and SL/TP ordering using M5 sub-candles
    for causal price sequencing. Falls back conservatively to SL-first when sub-bars are absent.
    """
    risk_d = tr["risk_dist"]
    sub_bars = m5_slice if (m5_slice is not None and not m5_slice.empty) else pd.DataFrame([m15_bar])
    has_sub = m5_slice is not None and len(m5_slice) >= 2

    for _, sb in sub_bars.iterrows():
        hi = float(sb["high"])
        lo = float(sb["low"])
        if tr["direction"] == "BUY":
            if has_sub:
                if lo <= tr["sl"]:
                    if tr.get("trailed"):
                        locked_r = max(0.0, (tr["sl"] - tr["entry"]) / risk_d)
                        return True, "TP", (tr["risk_amt"] * locked_r) - spread_cost
                    if tr["be_moved"]:
                        return True, "BE", -spread_cost
                    return True, "SL", -tr["risk_amt"] - spread_cost
                if hi >= tr["tp"]:
                    return True, "TP", (tr["risk_amt"] * tr["rr"]) - spread_cost
                if not tr["be_moved"] and hi >= tr["entry"] + (1.0 * risk_d):
                    tr["sl"] = tr["entry"] + (0.05 * risk_d)
                    tr["be_moved"] = True
                if hi >= tr["entry"] + (1.5 * risk_d):
                    trail_sl = hi - (1.0 * risk_d)
                    if trail_sl > tr["sl"]:
                        tr["sl"] = trail_sl
                        tr["trailed"] = True
            else:
                if lo <= tr["sl"]:
                    return True, ("BE" if tr["be_moved"] else "SL"), (0.0 if tr["be_moved"] else -tr["risk_amt"]) - spread_cost
                if hi >= tr["tp"]:
                    return True, "TP", (tr["risk_amt"] * tr["rr"]) - spread_cost
        else:
            if has_sub:
                if hi >= tr["sl"]:
                    if tr.get("trailed"):
                        locked_r = max(0.0, (tr["entry"] - tr["sl"]) / risk_d)
                        return True, "TP", (tr["risk_amt"] * locked_r) - spread_cost
                    if tr["be_moved"]:
                        return True, "BE", -spread_cost
                    return True, "SL", -tr["risk_amt"] - spread_cost
                if lo <= tr["tp"]:
                    return True, "TP", (tr["risk_amt"] * tr["rr"]) - spread_cost
                if not tr["be_moved"] and lo <= tr["entry"] - (1.0 * risk_d):
                    tr["sl"] = tr["entry"] - (0.05 * risk_d)
                    tr["be_moved"] = True
                if lo <= tr["entry"] - (1.5 * risk_d):
                    trail_sl = lo + (1.0 * risk_d)
                    if trail_sl < tr["sl"]:
                        tr["sl"] = trail_sl
                        tr["trailed"] = True
            else:
                if hi >= tr["sl"]:
                    return True, ("BE" if tr["be_moved"] else "SL"), (0.0 if tr["be_moved"] else -tr["risk_amt"]) - spread_cost
                if lo <= tr["tp"]:
                    return True, "TP", (tr["risk_amt"] * tr["rr"]) - spread_cost

    return False, "", 0.0

def run_mobile_backtest(
    m5: pd.DataFrame,
    m15: pd.DataFrame,
    h1: pd.DataFrame,
    h4: pd.DataFrame,
    risk_pct: float,
    min_rr: float,
    start_bal: float = 10000.0,
    max_daily_trades: int = 5,
    max_open_trades: int = 5,
    daily_loss_limit_pct: float = 100.0,
    symbol: str = "GBPUSD",
    ai_classifier=None,
    cloud=None,
):
    norm_sym = _normalize_symbol(symbol)
    if not norm_sym:
        return pd.DataFrame(), start_bal

    eff_risk_pct = max(0.0, min(50.0, float(risk_pct)))
    cap_daily = max(1, int(max_daily_trades)) if int(max_daily_trades) > 0 else 0
    cap_open = max(1, int(max_open_trades)) if int(max_open_trades) > 0 else 0
    cap_dd_pct = max(0.0, min(100.0, float(daily_loss_limit_pct)))

    balance = float(start_bal)
    trades = []
    open_trades = []
    taken_signals = set()

    current_day = None
    day_start_bal = balance
    daily_trades_taken = 0
    daily_locked = False

    # Step through EVERY completed M15 candle (cadence = 1)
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
            closed, res_lbl, pnl = _simulate_bar_exit(tr, bar, m5_sub, spread_cost)
            if closed:
                balance += pnl
                tr["exit_time"] = ts
                tr["result"] = res_lbl
                tr["pnl"] = round(pnl, 2)
                tr["balance"] = round(balance, 2)
                trades.append(tr)
                if ai_classifier is not None and hasattr(ai_classifier, "observe_closed_trade"):
                    ai_classifier.observe_closed_trade(
                        symbol=norm_sym,
                        direction=tr["direction"],
                        entry_time=str(tr["entry_time"]),
                        entry=tr["entry"],
                        sl=tr["sl"],
                        tp=tr["tp"],
                        rr=tr["rr"],
                        pnl=tr["pnl"],
                        result=res_lbl,
                        features=tr.get("features"),
                        setup_model=tr.get("setup_model", ""),
                    )
            else:
                still_open.append(tr)
        open_trades = still_open

        if cap_dd_pct > 0 and day_start_bal > 0:
            unrealized = 0.0
            close_px = float(bar["close"])
            for tr in open_trades:
                move_r = ((close_px - tr["entry"]) if tr["direction"] == "BUY" else (tr["entry"] - close_px)) / tr["risk_dist"]
                unrealized += tr["risk_amt"] * move_r
            eq_dd_pct = ((day_start_bal - (balance + unrealized)) / day_start_bal) * 100.0
            if eq_dd_pct >= cap_dd_pct:
                daily_locked = True

        if (
            eff_risk_pct <= 0
            or cap_daily <= 0
            or cap_open <= 0
            or daily_locked
            or daily_trades_taken >= cap_daily
            or len(open_trades) >= cap_open
        ):
            continue

        m15_win = m15.iloc[: i + 2].tail(240)
        h1_win = h1.loc[:ts].tail(240)
        h4_win = h4.loc[:ts].tail(240)
        m5_win = m5.loc[:ts].tail(80)

        res = evaluate_alms_setup(m5_win, m15_win, h1_win, h4_win, min_rr=min_rr, symbol=norm_sym)
        sig = res.get("signal")
        if sig:
            sig_id = (norm_sym, sig.get("setup_model", ""), sig["direction"], str(sig["sweep_time"]), trade_day)
            if sig_id in taken_signals:
                continue

            feat_arr = None
            feat_list = None
            if ai_classifier is not None:
                bar_dt = ts.to_pydatetime() if hasattr(ts, "to_pydatetime") else None
                feat_arr = ai_classifier.extract_features(
                    m15_win, h1_win, h4_win, sig["rr"], bar_time=bar_dt, direction=sig["direction"]
                )
                feat_list = [float(v) for v in feat_arr.flatten()]
                sc = ai_classifier.score_setup(
                    m15_win, h1_win, h4_win, sig["rr"],
                    bar_time=bar_dt, symbol=norm_sym, direction=sig["direction"]
                )
                ok_ai, _ = ai_classifier.evaluate_trade_filter(
                    norm_sym,
                    sig["direction"],
                    sig["rr"],
                    sc["ai_win_prob"],
                    bar_time=bar_dt,
                    sl=sig["sl"],
                    tp=sig["tp"],
                    is_backtest=True,
                    features=feat_arr,
                )
                if not ok_ai:
                    continue

            taken_signals.add(sig_id)
            daily_trades_taken += 1
            open_trades.append({
                "entry_time": ts,
                "direction": sig["direction"],
                "entry": sig["entry"],
                "sl": sig["sl"],
                "tp": sig["tp"],
                "rr": sig["rr"],
                "setup_model": sig.get("setup_model", ""),
                "session": sig.get("session", ""),
                "features": feat_list,
                "risk_dist": sig["risk_dist"],
                "be_moved": False,
                "trailed": False,
                "risk_amt": balance * (eff_risk_pct / 100.0),
            })

    if trades:
        df_out = pd.DataFrame(trades).sort_values("entry_time").reset_index(drop=True)
        if ai_classifier is not None and hasattr(ai_classifier, "learn_from_backtest"):
            ai_classifier.learn_from_backtest(norm_sym, df_out, cloud=cloud)
        return df_out, balance
    return pd.DataFrame(trades), balance
