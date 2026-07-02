import time

import MetaTrader5 as mt5

from indicators import atr, ema, rsi
from logger import log
from symbol_manager import trade_params

NAME = "AI Chart"


def _clamp(value, low, high):
    return max(low, min(high, value))


class AIChartStrategy:
    """
    Chart-plan strategy inspired by the standalone XAUUSD bot.

    Version 1 keeps execution inside NextGen: one broker order is opened,
    Symbol Manager still controls risk, partial TP manages TP1/TP2/TP3,
    and the strategy provides a protected SL/final TP plan that is not
    overwritten by the normal ATR/RR post-processing.
    """

    REGIMES = {"TREND", "RANGE"}

    def __init__(self, risk_engine=None, config=None):
        self.risk = risk_engine
        self.config = config or {}
        self._last_scan = {}

    def signal(self, symbol, data):
        params = trade_params(self.config, symbol)

        cooldown = max(0, int(self.config.get("AI_CHART_SCAN_COOLDOWN_SECS", 300)))
        now = time.monotonic()
        last = self._last_scan.get(symbol, 0.0)
        if cooldown and now - last < cooldown:
            return None
        self._last_scan[symbol] = now

        plan = self._local_chart_plan(symbol, data, params)
        if plan is None:
            return None

        confidence = float(plan["confidence"])
        min_conf = float(self.config.get("AI_CHART_MIN_CONFIDENCE", 65))
        if confidence < min_conf:
            log(f"[AIChart] {symbol} confidence {confidence:.0f}% < min {min_conf:.0f}% - skipped")
            return None

        df = data["m15"]
        close = df["close"].values
        high = df["high"].values
        low = df["low"].values
        atr_v = float(atr(high, low, close)[-1])
        if atr_v <= 0:
            return None

        entry = float(close[-1])
        direction = plan["direction"]
        is_buy = direction == "BUY"
        order_type = mt5.ORDER_TYPE_BUY if is_buy else mt5.ORDER_TYPE_SELL
        sl = float(plan["sl"])
        tp1 = float(plan["tp1"])
        tp2 = float(plan["tp2"])
        tp3 = float(plan["tp3"])

        if not self._valid_plan(symbol, entry, sl, tp1, tp2, tp3, is_buy, atr_v, params):
            return None

        lot = self.risk.lot_size(symbol, atr_v) if self.risk else 0.01
        score = round(_clamp(confidence / 100.0, 0.0, 1.0), 3)
        log(
            f"[AIChart] {symbol} {direction} conf={confidence:.0f}% "
            f"setup={plan.get('setup', 'momentum')} "
            f"SL={sl:.5f} TP1={tp1:.5f} TP2={tp2:.5f} TP3={tp3:.5f}"
        )
        return {
            "strategy": NAME,
            "type": order_type,
            "lot": lot,
            "sl": sl,
            "tp": tp3,
            "atr": atr_v,
            "score": score,
            "ai_confidence": confidence,
            "ai_tp1": tp1,
            "ai_tp2": tp2,
            "ai_tp3": tp3,
            "ai_entry": entry,
            "preserve_sl_tp": True,
        }

    def _local_chart_plan(self, symbol, data, params):
        df = data.get("m15")
        if df is None or len(df) < 80:
            return None

        close = df["close"].values
        high = df["high"].values
        low = df["low"].values
        atr_v = float(atr(high, low, close)[-1])
        if atr_v <= 0:
            return None

        lookback = int(self.config.get("AI_CHART_MOMENTUM_LOOKBACK", 12))
        lookback = max(3, min(lookback, len(close) - 2))
        min_mom = float(self.config.get("AI_CHART_MIN_MOMENTUM_ATR", 0.20))

        entry = float(close[-1])
        m15_move = (close[-1] - close[-1 - lookback]) / atr_v

        m1_move = 0.0
        m1 = data.get("m1")
        if m1 is not None and len(m1) > lookback + 2:
            m1_close = m1["close"].values
            m1_move = (m1_close[-1] - m1_close[-1 - lookback]) / atr_v

        h1_bias = 0.0
        h1 = data.get("h1")
        if h1 is not None and len(h1) > 30:
            h1_close = h1["close"].values
            h1_fast = ema(h1_close, 8)
            h1_slow = ema(h1_close, 21)
            h1_bias = (h1_fast[-1] - h1_slow[-1]) / atr_v

        rsi_v = float(rsi(close, 14)[-1])
        m15_fast = ema(close, 8)
        m15_slow = ema(close, 21)
        m15_bias = (m15_fast[-1] - m15_slow[-1]) / atr_v
        ema_distance = abs(entry - m15_slow[-1]) / atr_v
        max_entry_dist = float(params.get("ai_max_entry_dist_atr", 0.35))

        bullish = m15_move >= min_mom and m1_move >= -min_mom * 0.5 and h1_bias >= -0.25
        bearish = m15_move <= -min_mom and m1_move <= min_mom * 0.5 and h1_bias <= 0.25
        setup = "momentum"

        if not bullish and not bearish and ema_distance <= max_entry_dist:
            trend_floor = max(0.06, min_mom * 0.50)
            bullish = (
                m15_bias >= trend_floor
                and h1_bias >= -0.15
                and m1_move >= -min_mom
                and 43.0 <= rsi_v <= 68.0
            )
            bearish = (
                m15_bias <= -trend_floor
                and h1_bias <= 0.15
                and m1_move <= min_mom
                and 32.0 <= rsi_v <= 57.0
            )
            setup = "trend_pullback"

        if not bullish and not bearish:
            return None

        if bullish:
            direction = "BUY"
            rsi_score = 1.0 - abs(rsi_v - 58.0) / 30.0
        else:
            direction = "SELL"
            rsi_score = 1.0 - abs(rsi_v - 42.0) / 30.0

        align = 0.0
        if bullish and m1_move > 0 and h1_bias > 0:
            align = 10.0
        elif bearish and m1_move < 0 and h1_bias < 0:
            align = 10.0

        momentum_strength = min(abs(m15_move), 1.5) / 1.5
        trend_strength = min(abs(m15_bias), 1.0)
        if setup == "trend_pullback":
            distance_score = max(0.0, 1.0 - (ema_distance / max(max_entry_dist, 0.01)))
            confidence = 52.0 + trend_strength * 18.0 + max(0.0, rsi_score) * 10.0 + distance_score * 8.0 + align * 0.5
        else:
            confidence = 55.0 + momentum_strength * 25.0 + max(0.0, rsi_score) * 10.0 + align
        confidence = _clamp(confidence, 1.0, 95.0)

        sl_atr = min(float(params.get("ai_max_sl_atr", 2.0)), max(1.0, float(params["atr_mult"])))
        tp1_atr = _clamp(
            float(self.config.get("AI_CHART_TP1_ATR", 1.2)),
            float(params.get("ai_min_tp1_atr", 0.6)),
            float(params.get("ai_max_tp1_atr", 2.0)),
        )
        tp2_atr = min(float(self.config.get("AI_CHART_TP2_ATR", 2.2)), float(params.get("ai_max_tp2_atr", 3.5)))
        tp3_atr = min(float(self.config.get("AI_CHART_TP3_ATR", 3.4)), float(params.get("ai_max_tp3_atr", 5.0)))

        sign = 1 if direction == "BUY" else -1
        return {
            "direction": direction,
            "confidence": confidence,
            "setup": setup,
            "sl": entry - sign * sl_atr * atr_v,
            "tp1": entry + sign * tp1_atr * atr_v,
            "tp2": entry + sign * tp2_atr * atr_v,
            "tp3": entry + sign * tp3_atr * atr_v,
        }

    def _valid_plan(self, symbol, entry, sl, tp1, tp2, tp3, is_buy, atr_v, params):
        sign = 1 if is_buy else -1
        sl_atr = abs(entry - sl) / atr_v
        tp1_atr = sign * (tp1 - entry) / atr_v
        tp2_atr = sign * (tp2 - entry) / atr_v
        tp3_atr = sign * (tp3 - entry) / atr_v

        if sign * (entry - sl) <= 0:
            log(f"[AIChart] {symbol} invalid SL side - skipped")
            return False
        if not (tp1_atr > 0 and tp2_atr > tp1_atr and tp3_atr > tp2_atr):
            log(f"[AIChart] {symbol} invalid TP order - skipped")
            return False
        if sl_atr > float(params.get("ai_max_sl_atr", 2.0)):
            log(f"[AIChart] {symbol} SL {sl_atr:.2f} ATR > limit - skipped")
            return False
        if tp1_atr < float(params.get("ai_min_tp1_atr", 0.6)):
            log(f"[AIChart] {symbol} TP1 {tp1_atr:.2f} ATR < minimum - skipped")
            return False
        if tp1_atr > float(params.get("ai_max_tp1_atr", 2.0)):
            log(f"[AIChart] {symbol} TP1 {tp1_atr:.2f} ATR > limit - skipped")
            return False
        if tp2_atr > float(params.get("ai_max_tp2_atr", 3.5)):
            log(f"[AIChart] {symbol} TP2 {tp2_atr:.2f} ATR > limit - skipped")
            return False
        if tp3_atr > float(params.get("ai_max_tp3_atr", 5.0)):
            log(f"[AIChart] {symbol} TP3 {tp3_atr:.2f} ATR > limit - skipped")
            return False
        return True
