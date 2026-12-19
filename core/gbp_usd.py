from __future__ import annotations
from dataclasses import dataclass
import math
from zoneinfo import ZoneInfo
import numpy as np
import pandas as pd

NY_TZ = ZoneInfo("America/New_York")
GBPUSD_MIN_SL = 0.00055  # 5.5 pips minimum structural SL floor
GBPUSD_MAX_SL = 0.00110  # 11.0 pips tight structural SL ceiling
GBPUSD_EQ_TOL = 0.00015  # 1.5 pips equal-high/equal-low tolerance

@dataclass
class GBPLiquidityLevel:
    price: float
    side: str          # "BSL" or "SSL"
    source: str        # "ASIA", "LONDON", "NEW_YORK", "PREV_DAY", "EQH", "EQL", "SWING"
    session: str
    trading_date: str
    status: str        # "COMPLETED" or "DEVELOPING"
    weight: float
    level_id: str

def _completed(df: pd.DataFrame) -> pd.DataFrame:
    if df is None or len(df) < 5:
        return pd.DataFrame()
    return df.iloc[:-1].copy()

def _compute_atr(df: pd.DataFrame, period: int = 14) -> pd.Series:
    high, low, close = df["high"], df["low"], df["close"]
    prev_close = close.shift(1)
    tr = pd.concat(
        [high - low, (high - prev_close).abs(), (low - prev_close).abs()],
        axis=1,
    ).max(axis=1)
    return tr.rolling(period).mean()

def _find_swings(
    df: pd.DataFrame, left: int = 2, right: int = 2
) -> tuple[
    list[tuple[int, float, pd.Timestamp]],
    list[tuple[int, float, pd.Timestamp]],
]:
    highs, lows = [], []
    h_vals, l_vals = df["high"].values, df["low"].values
    idx_vals = df.index
    for i in range(left, len(df) - right):
        if h_vals[i] == max(h_vals[i - left : i + right + 1]):
            highs.append((i, float(h_vals[i]), idx_vals[i]))
        if l_vals[i] == min(l_vals[i - left : i + right + 1]):
            lows.append((i, float(l_vals[i]), idx_vals[i]))
    return highs, lows
def _track_session_levels(m15_c: pd.DataFrame) -> list[GBPLiquidityLevel]:
    if len(m15_c) < 10 or not isinstance(m15_c.index, pd.DatetimeIndex):
        return []

    idx_ny = _to_ny_index(m15_c)
    last_ts = idx_ny[-1]
    shifted_days = (idx_ny + pd.Timedelta(hours=6)).strftime("%Y-%m-%d")
    cur_trade_day = shifted_days[-1]
    levels: list[GBPLiquidityLevel] = []

    prev_days = sorted(set(d for d in shifted_days if d < cur_trade_day))
    if prev_days:
        prev_day = prev_days[-1]
        p_mask = shifted_days == prev_day
        if p_mask.any():
            levels.append(GBPLiquidityLevel(float(m15_c["high"].values[p_mask].max()), "BSL", "PREV_DAY", "PREV_DAY", prev_day, "COMPLETED", 1.35, f"PDH_{prev_day}"))
            levels.append(GBPLiquidityLevel(float(m15_c["low"].values[p_mask].min()), "SSL", "PREV_DAY", "PREV_DAY", prev_day, "COMPLETED", 1.35, f"PDL_{prev_day}"))

    target_days = ([prev_days[-1]] if prev_days else []) + [cur_trade_day]
    session_specs = [("ASIA", 0, 9, 1.30), ("LONDON", 9, 14, 1.30), ("NEW_YORK", 14, 23, 1.25)]
    shifted_idx = idx_ny + pd.Timedelta(hours=6)
    last_shifted = last_ts + pd.Timedelta(hours=6)

    for t_day in target_days:
        day_mask = shifted_days == t_day
        if not day_mask.any():
            continue
        for sess_name, s_start_hr, s_end_hr, weight in session_specs:
            s_mask = day_mask & (shifted_idx.hour >= s_start_hr) & (shifted_idx.hour < s_end_hr)
            if not s_mask.any():
                continue
            status = "COMPLETED" if ((t_day < cur_trade_day) or (int(last_shifted.hour) >= s_end_hr)) else "DEVELOPING"
            if t_day < cur_trade_day and (shifted_days == cur_trade_day).any():
                if ((shifted_days == cur_trade_day) & (shifted_idx.hour >= s_start_hr)).any() and sess_name != "NEW_YORK":
                    continue
            levels.append(GBPLiquidityLevel(float(m15_c["high"].values[s_mask].max()), "BSL", sess_name, sess_name, t_day, status, weight, f"{sess_name}_H_{t_day}"))
            levels.append(GBPLiquidityLevel(float(m15_c["low"].values[s_mask].min()), "SSL", sess_name, sess_name, t_day, status, weight, f"{sess_name}_L_{t_day}"))
    return levels

def _map_liquidity(h4: pd.DataFrame, h1: pd.DataFrame, m15: pd.DataFrame) -> dict[str, object]:
    h4_c, h1_c, m15_c = _completed(h4).tail(80), _completed(h1).tail(100), _completed(m15).tail(220)
    tagged_levels = _track_session_levels(m15_c)
    raw_bsl = [lv.price for lv in tagged_levels if lv.side == "BSL"]
    raw_ssl = [lv.price for lv in tagged_levels if lv.side == "SSL"]
    for tf_name, df_tf, w in (("H4", h4_c, 1.15), ("H1", h1_c, 1.10), ("M15", m15_c.tail(80), 0.95)):
        sh, sl = _find_swings(df_tf, 2, 2)
        for _, p, ts in sh[-4:]:
            d_tag = ts.strftime("%Y-%m-%d") if hasattr(ts, "strftime") else tf_name
            tagged_levels.append(GBPLiquidityLevel(p, "BSL", "SWING", tf_name, d_tag, "COMPLETED", w, f"{tf_name}_SH_{p:.5f}_{d_tag}"))
            raw_bsl.append(p)
        for _, p, ts in sl[-4:]:
            d_tag = ts.strftime("%Y-%m-%d") if hasattr(ts, "strftime") else tf_name
            tagged_levels.append(GBPLiquidityLevel(p, "SSL", "SWING", tf_name, d_tag, "COMPLETED", w, f"{tf_name}_SL_{p:.5f}_{d_tag}"))
            raw_ssl.append(p)
    m15_sh, m15_sl = _find_swings(m15_c.tail(80), 2, 2)
    for i in range(1, len(m15_sh)):
        if abs(m15_sh[i][1] - m15_sh[i - 1][1]) <= GBPUSD_EQ_TOL:
            eq_p = max(m15_sh[i - 1][1], m15_sh[i][1])
            tagged_levels.append(GBPLiquidityLevel(eq_p, "BSL", "EQH", "M15_EQH", str(m15_sh[i][2])[:10], "COMPLETED", 1.20, f"EQH_{eq_p:.5f}"))
            raw_bsl.append(eq_p)
    for i in range(1, len(m15_sl)):
        if abs(m15_sl[i][1] - m15_sl[i - 1][1]) <= GBPUSD_EQ_TOL:
            eq_p = min(m15_sl[i - 1][1], m15_sl[i][1])
            tagged_levels.append(GBPLiquidityLevel(eq_p, "SSL", "EQL", "M15_EQL", str(m15_sl[i][2])[:10], "COMPLETED", 1.20, f"EQL_{eq_p:.5f}"))
            raw_ssl.append(eq_p)
    return {"LEVELS": tagged_levels, "BSL": sorted(set(round(x, 6) for x in raw_bsl)), "SSL": sorted(set(round(x, 6) for x in raw_ssl))}
def _has_opposing_room(direction: str, ref_price: float, atr_m15: float, liq: dict[str, object]) -> tuple[bool, float]:
    min_room = max(0.0008, 1.40 * atr_m15)
    if direction == "BUY":
        above = [p for p in liq["BSL"] if p > ref_price + 0.00015]
        if not above:
            return True, min_room * 2.0
        room = min(above) - ref_price
        return room >= min_room, room
    below = [p for p in liq["SSL"] if p < ref_price - 0.00015]
    if not below:
        return True, min_room * 2.0
    room = ref_price - max(below)
    return room >= min_room, room

def _detect_m15_trigger(m15: pd.DataFrame, bias: str, range_pos: float, liq: dict[str, object]):
    m15_c = _completed(m15).tail(40).copy()
    if len(m15_c) < 15:
        return None, None, None, None, "", 0.0, ""
    m15_c["atr"] = _compute_atr(m15_c, 14)
    atr_m15 = float(m15_c["atr"].iloc[-1])
    if np.isnan(atr_m15) or atr_m15 <= 0:
        return None, None, None, None, "", 0.0, ""
    recent, prior_hist = m15_c.tail(8), m15_c.iloc[:-8]
    last_close = float(recent["close"].iloc[-1])
    min_pen = max(0.00005, 0.08 * atr_m15)
    candidates = []
    completed_levels = [lv for lv in liq["LEVELS"] if lv.status == "COMPLETED"]

    for lv in completed_levels:
        if lv.side == "SSL" and bias in ("BULLISH", "RANGING") and range_pos <= 0.60:
            if not prior_hist.empty and float(prior_hist["close"].min()) < lv.price - min_pen:
                continue
            swept_bars = recent[recent["low"] <= lv.price - min_pen]
            if swept_bars.empty or last_close <= lv.price:
                continue
            sweep_ext, sweep_ts = float(swept_bars["low"].min()), swept_bars["low"].idxmin()
            if recent.loc[sweep_ts:][recent.loc[sweep_ts:]["close"] > lv.price].empty:
                continue
            has_room, _ = _has_opposing_room("BUY", last_close, atr_m15, liq)
            if not has_room or (lv.price - sweep_ext) > 2.8 * atr_m15:
                continue
            candidates.append((lv.weight + (0.35 if bias == "BULLISH" else 0.0), "BUY", f"GBP_{lv.source}_SWEEP_REVERSAL", sweep_ext, sweep_ts, f"{lv.level_id}_REV_{sweep_ts.strftime('%Y%m%d%H%M')}", lv.price))
        elif lv.side == "BSL" and bias in ("BEARISH", "RANGING") and range_pos >= 0.40:
            if not prior_hist.empty and float(prior_hist["close"].max()) > lv.price + min_pen:
                continue
            swept_bars = recent[recent["high"] >= lv.price + min_pen]
            if swept_bars.empty or last_close >= lv.price:
                continue
            sweep_ext, sweep_ts = float(swept_bars["high"].max()), swept_bars["high"].idxmax()
            if recent.loc[sweep_ts:][recent.loc[sweep_ts:]["close"] < lv.price].empty:
                continue
            has_room, _ = _has_opposing_room("SELL", last_close, atr_m15, liq)
            if not has_room or (sweep_ext - lv.price) > 2.8 * atr_m15:
                continue
            candidates.append((lv.weight + (0.35 if bias == "BEARISH" else 0.0), "SELL", f"GBP_{lv.source}_SWEEP_REVERSAL", sweep_ext, sweep_ts, f"{lv.level_id}_REV_{sweep_ts.strftime('%Y%m%d%H%M')}", lv.price))

    if not candidates:
        return None, None, None, None, "", 0.0, ""
    candidates.sort(key=lambda item: item[0], reverse=True)
    _, best_dir, best_model, best_ext, best_ts, best_event_id, best_lvl = candidates[0]
    zone_bucket = int(round(best_lvl / 0.00025))
    return best_dir, best_model, best_ext, best_ts, f"GBP_{best_dir}_Z{zone_bucket}", best_lvl, best_event_id
def _select_structural_sl(direction: str, entry: float, m15_sweep: float, m5_swing: float, atr_m5: float) -> tuple[float | None, float, str]:
    buf = round(max(0.00008, 0.15 * atr_m5), 5)
    if direction == "BUY":
        cand_m5, cand_m15 = round(m5_swing - buf, 5), round(m15_sweep - buf, 5)
        dist_m5, dist_m15 = round(entry - cand_m5, 5), round(entry - cand_m15, 5)
        if 0.00035 <= dist_m5 <= GBPUSD_MAX_SL:
            fd = max(GBPUSD_MIN_SL, dist_m5)
            return round(entry - fd, 5), round(fd, 5), "M5_SWING"
        if 0.00035 <= dist_m15 <= GBPUSD_MAX_SL:
            fd = max(GBPUSD_MIN_SL, dist_m15)
            return round(entry - fd, 5), round(fd, 5), "M15_SWEEP"
        return None, dist_m5, "OUT_OF_RANGE"
    cand_m5, cand_m15 = round(m5_swing + buf, 5), round(m15_sweep + buf, 5)
    dist_m5, dist_m15 = round(cand_m5 - entry, 5), round(cand_m15 - entry, 5)
    if 0.00035 <= dist_m5 <= GBPUSD_MAX_SL:
        fd = max(GBPUSD_MIN_SL, dist_m5)
        return round(entry + fd, 5), round(fd, 5), "M5_SWING"
    if 0.00035 <= dist_m15 <= GBPUSD_MAX_SL:
        fd = max(GBPUSD_MIN_SL, dist_m15)
        return round(entry + fd, 5), round(fd, 5), "M15_SWEEP"
    return None, dist_m5, "OUT_OF_RANGE"

def _detect_m5_entry(m5: pd.DataFrame, direction: str, m15_sweep_extreme: float, sweep_ts: pd.Timestamp | None = None) -> dict | None:
    m5_c = _completed(m5).tail(60).copy()
    if len(m5_c) < 20:
        return None
    m5_c["atr"] = _compute_atr(m5_c, 14)
    atr_now = float(m5_c["atr"].iloc[-1])
    if np.isnan(atr_now) or atr_now <= 0:
        return None
    earliest_pos = 4
    if sweep_ts is not None and isinstance(m5_c.index, pd.DatetimeIndex):
        after_sweep = np.where(m5_c.index >= sweep_ts)[0]
        if len(after_sweep) < 4:
            return None
        earliest_pos = max(4, int(after_sweep[0]))
    for idx in range(len(m5_c) - 4, max(earliest_pos, len(m5_c) - 22) - 1, -1):
        c1, c2, c3 = m5_c.iloc[idx], m5_c.iloc[idx + 1], m5_c.iloc[idx + 2]
        body, rng = abs(float(c2["close"]) - float(c2["open"])), float(c2["high"]) - float(c2["low"])
        c2_atr = float(c2["atr"]) if not np.isnan(c2["atr"]) else atr_now
        if rng <= 0 or body < 1.00 * c2_atr or (body / rng) < 0.56:
            continue
        prior_window = m5_c.iloc[max(0, idx - 6) : idx + 1]
        retest_win = m5_c.iloc[idx + 3 : idx + 8]
        if direction == "BUY" and c2["close"] > c2["open"] and float(c2["close"]) > float(prior_window["high"].max()) and float(c3["low"]) > float(c1["high"]):
            fvg_lo, fvg_hi = float(c1["high"]), float(c3["low"])
            local_lo = float(m5_c.iloc[max(0, idx - 3) : idx + 2]["low"].min())
            if (fvg_hi - fvg_lo) < 0.16 * atr_now or retest_win.empty:
                continue
            for _, rb in retest_win.iterrows():
                if float(rb["low"]) < local_lo or float(rb["close"]) < fvg_lo:
                    break
                if float(rb["low"]) <= fvg_hi and float(rb["close"]) > float(rb["open"]):
                    mid = round((fvg_lo + fvg_hi) / 2.0, 5)
                    sl, sl_dist, anchor_src = _select_structural_sl("BUY", mid, m15_sweep_extreme, local_lo, atr_now)
                    if sl is not None:
                        return {"entry": mid, "sl": sl, "sl_dist": sl_dist, "anchor_src": anchor_src, "fvg_zone": f"{fvg_lo:.5f}-{fvg_hi:.5f}"}
                    break
    return None
def _select_discrete_rr(direction: str, entry: float, risk_dist: float, min_rr: float, liq: dict[str, object]) -> tuple[float | None, float | None]:
    allowed_tiers = list(range(2, max(2, min(int(math.floor(float(min_rr or 2.0) + 1e-9)), 5)) + 1))
    if direction == "BUY":
        all_above = [lvl for lvl in liq["BSL"] if lvl > entry + 0.00015]
        nearest_liq = min(all_above) if all_above else None
        if nearest_liq is not None and (nearest_liq - entry) < (2.0 * risk_dist) - 0.0002:
            return None, None
        chosen = allowed_tiers[0]
        for tier in allowed_tiers:
            if nearest_liq is None or (entry + tier * risk_dist) <= nearest_liq + 0.0002:
                chosen = tier
            else:
                break
        return float(chosen), round(entry + chosen * risk_dist, 5)
    all_below = [lvl for lvl in liq["SSL"] if lvl < entry - 0.00015]
    nearest_liq = max(all_below) if all_below else None
    if nearest_liq is not None and (entry - nearest_liq) < (2.0 * risk_dist) - 0.0002:
        return None, None
    chosen = allowed_tiers[0]
    for tier in allowed_tiers:
        if nearest_liq is None or (entry - tier * risk_dist) >= nearest_liq - 0.0002:
            chosen = tier
        else:
            break
    return float(chosen), round(entry - chosen * risk_dist, 5)

def evaluate_gbpusd_setup(m5: pd.DataFrame, m15: pd.DataFrame, h1: pd.DataFrame, h4: pd.DataFrame, min_rr: float = 2.0) -> dict:
    bias, h4_state, h1_state, range_pos = _classify_market_bias(h4, h1)
    liq = _map_liquidity(h4, h1, m15)
    direction, setup_model, sweep_lvl, sweep_ts, dedup_tag, liq_lvl, event_id = _detect_m15_trigger(m15, bias, range_pos, liq)
    if not direction or not setup_model or sweep_lvl is None:
        return {"signal": None, "stage": f"H4 {h4_state} / H1 {h1_state} • Awaiting GBPUSD liquidity sweep/retest", "h4": h4_state, "h1": h1_state}
    m5_setup = _detect_m5_entry(m5, direction, sweep_lvl, sweep_ts=sweep_ts)
    if not m5_setup:
        return {"signal": None, "stage": f"{setup_model} ({direction}) • Awaiting post-sweep M5 FVG & 5.5–11p SL", "h4": h4_state, "h1": h1_state}
    entry, stop_loss, sl_distance, anchor_src = m5_setup["entry"], m5_setup["sl"], m5_setup["sl_dist"], m5_setup["anchor_src"]
    rr_tier, take_profit = _select_discrete_rr(direction, entry, sl_distance, min_rr, liq)
    if rr_tier is None or take_profit is None:
        return {"signal": None, "stage": f"{setup_model} blocked by opposing liquidity inside 2R", "h4": h4_state, "h1": h1_state}
    m15_closed = _completed(m15)
    last_closed_ts = str(m15_closed.index[-1]) if not m15_closed.empty else ""
    sess_now = _active_ny_session(m15_closed.index[-1]) if not m15_closed.empty else "UNKNOWN"
    return {
        "signal": {"symbol": "GBPUSD", "strategy_module": "core.gbp_usd", "direction": direction, "entry": entry, "invalidation_price": round(sweep_lvl, 5), "sl": stop_loss, "tp": take_profit, "risk_dist": sl_distance, "reward_dist": round(abs(take_profit - entry), 5), "rr": rr_tier, "setup_model": setup_model, "session": sess_now, "liquidity_level": round(liq_lvl, 5), "sweep_time": str(dedup_tag), "sweep_timestamp": str(sweep_ts), "event_id": str(event_id), "sweep_extreme": round(sweep_lvl, 5), "last_closed_candle_time": last_closed_ts, "fvg_evidence": m5_setup.get("fvg_zone", ""), "expiry_condition": "5 M5 bars", "rationale": f"{setup_model} at {liq_lvl:.5f} confirmed on M5 FVG ({anchor_src})"},
        "stage": f"{setup_model} Ready ({anchor_src} {round(sl_distance * 10000.0, 1)}p SL | 1:{int(rr_tier)})", "h4": h4_state, "h1": h1_state,
    }
