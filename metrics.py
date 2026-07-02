"""
Per-symbol metric computation for the dashboard.
Produces: score, strength, m1/m15/h1 arrows, regime, regime_type.
"""
import numpy as np
from indicators import ema, atr, rsi


def _arrow(close_arr, ema_arr):
    """Up/down/flat based on EMA slope + last price direction."""
    if close_arr is None or len(close_arr) < 4 or len(ema_arr) < 4:
        return "flat"
    slope_up   = ema_arr[-1] > ema_arr[-3]
    slope_down = ema_arr[-1] < ema_arr[-3]
    close_up   = close_arr[-1] > close_arr[-2]
    close_down = close_arr[-1] < close_arr[-2]
    if slope_up and close_up:
        return "up"
    if slope_down and close_down:
        return "down"
    return "flat"


def compute(symbol, data, config=None):
    """Return a dict of dashboard metrics for one symbol."""
    config = config or {}
    out = {
        "score":        0.35,
        "strength":     0.20,
        "m1":           "flat",
        "m15":          "flat",
        "h1":           "flat",
        "regime":       "NORM",
        "regime_type":  "RANGE",
    }

    # ── M15 (primary) ────────────────────────────────────
    df15 = data.get("m15")
    if df15 is None or len(df15) < 60:
        return out

    close15 = df15["close"].values
    high15  = df15["high"].values
    low15   = df15["low"].values

    fast_period = int(config.get("REGIME_FAST_EMA", 8))
    mid_period = int(config.get("REGIME_MID_EMA", 21))
    slow_period = int(config.get("REGIME_SLOW_EMA", 50))
    atr_lookback = max(5, int(config.get("REGIME_ATR_LOOKBACK", 50)))
    atr_factor = float(config.get("REGIME_ATR_FACTOR", 1.10))
    trend_threshold = float(config.get("REGIME_TREND_THRESHOLD", 0.6))
    align_norm = float(config.get("REGIME_ALIGN_NORM", 2.0))
    rsi_period = int(config.get("REGIME_RSI_PERIOD", 14))
    atr_score_factor = float(config.get("REGIME_ATR_SCORE_FACTOR", 2.0))

    e8   = ema(close15, fast_period)
    e21  = ema(close15, mid_period)
    e50  = ema(close15, slow_period)
    atr_arr = atr(high15, low15, close15)
    atr_now = atr_arr[-1]

    # ATR average (last 50 valid values)
    valid_atr = atr_arr[atr_arr > 0]
    atr_mean  = float(np.mean(valid_atr[-atr_lookback:])) if len(valid_atr) >= 5 else atr_now

    rsi_now = rsi(close15, rsi_period)[-1]

    # ── Regime ───────────────────────────────────────────
    out["regime"] = "HIGH" if atr_now > atr_mean * atr_factor else "NORM"

    bullish = e8[-1] > e21[-1] > e50[-1]
    bearish = e8[-1] < e21[-1] < e50[-1]
    ema_spread = (abs(e8[-1] - e50[-1]) / atr_now) if atr_now > 0 else 0.0
    out["regime_type"] = "TREND" if (bullish or bearish) and ema_spread > trend_threshold else "RANGE"

    # ── Score & Strength ─────────────────────────────────
    rsi_score   = abs(rsi_now - 50.0) / 50.0           # 0 = neutral, 1 = extreme
    align_score = min(ema_spread / align_norm, 1.0) if (bullish or bearish) and align_norm > 0 else 0.05
    atr_score   = min(atr_now / (atr_mean * atr_score_factor), 1.0) if atr_mean > 0 and atr_score_factor > 0 else 0.0

    out["score"]    = round(rsi_score * 0.30 + align_score * 0.50 + atr_score * 0.20, 2)
    out["strength"] = round(align_score, 2)

    # M15 arrow
    out["m15"] = _arrow(close15, e8)

    # ── M1 arrow ─────────────────────────────────────────
    df1 = data.get("m1")
    if df1 is not None and len(df1) >= 10:
        c1  = df1["close"].values
        e1  = ema(c1, int(config.get("REGIME_M1_EMA", 5)))
        out["m1"] = _arrow(c1, e1)

    # ── H1 arrow ─────────────────────────────────────────
    dfh = data.get("h1")
    if dfh is not None and len(dfh) >= 20:
        ch  = dfh["close"].values
        eh  = ema(ch, int(config.get("REGIME_H1_EMA", 10)))
        out["h1"] = _arrow(ch, eh)

    return out
