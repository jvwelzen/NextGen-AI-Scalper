from __future__ import annotations

import os
from dataclasses import dataclass
from typing import Any, Callable


def parse_bool(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    return str(value).strip().lower() in {"1", "true", "yes", "on"}


@dataclass(frozen=True)
class SettingSpec:
    key: str
    body_key: str
    default: Any
    cast: Callable[[Any], Any]
    group: str
    label: str
    desc: str = ""
    min_value: float | None = None
    max_value: float | None = None
    step: str = "1"
    unit: str = ""


SETTING_SPECS: tuple[SettingSpec, ...] = (
    SettingSpec("REGIME_FAST_EMA", "regime_fast_ema", 8, int, "regime", "Fast EMA", "Fast EMA used for M15 trend regime."),
    SettingSpec("REGIME_MID_EMA", "regime_mid_ema", 21, int, "regime", "Mid EMA", "Middle EMA used for M15 trend regime."),
    SettingSpec("REGIME_SLOW_EMA", "regime_slow_ema", 50, int, "regime", "Slow EMA", "Slow EMA used for M15 trend regime."),
    SettingSpec("REGIME_ATR_FACTOR", "regime_atr_factor", 1.10, float, "regime", "ATR high-vol factor", "ATR above average times this factor marks HIGH volatility.", 0.1, 5, "0.01"),
    SettingSpec("REGIME_ATR_LOOKBACK", "regime_atr_lookback", 50, int, "regime", "ATR lookback", "Bars used for ATR average in regime detection.", 5, 500, "1"),
    SettingSpec("REGIME_TREND_THRESHOLD", "regime_trend_threshold", 0.6, float, "regime", "Trend threshold", "EMA spread in ATR units required for TREND.", 0, 10, "0.01"),
    SettingSpec("REGIME_ALIGN_NORM", "regime_align_norm", 2.0, float, "regime", "Align normalization", "EMA spread divisor for dashboard strength.", 0.1, 10, "0.1"),
    SettingSpec("REGIME_M1_EMA", "regime_m1_ema", 5, int, "regime", "M1 arrow EMA", "EMA period for M1 dashboard arrow.", 2, 100, "1"),
    SettingSpec("REGIME_H1_EMA", "regime_h1_ema", 10, int, "regime", "H1 arrow EMA", "EMA period for H1 dashboard arrow.", 2, 200, "1"),
    SettingSpec("REGIME_RSI_PERIOD", "regime_rsi_period", 14, int, "regime", "Dashboard RSI", "RSI period used for dashboard score.", 2, 100, "1"),
    SettingSpec("REGIME_ATR_SCORE_FACTOR", "regime_atr_score_factor", 2.0, float, "regime", "ATR score factor", "ATR score cap relative to average ATR.", 0.1, 10, "0.1"),

    SettingSpec("ENTRY_COOLDOWN_SECS", "entry_cooldown_secs", 300, int, "execution", "Entry cooldown", "Seconds before the same symbol may enter again.", 0, 300, "1", "sec"),
    SettingSpec("TRAIL_COOLDOWN_SECS", "trail_cooldown_secs", 30, int, "execution", "Trail cooldown", "Seconds between SL modification requests per ticket.", 0, 300, "1", "sec"),
    SettingSpec("MIN_STOP_FACTOR", "min_stop_factor", 1.1, float, "execution", "Min stop factor", "Multiplier on broker stop/spread minimum distance.", 1.0, 5, "0.01"),
    SettingSpec("ORDER_DEVIATION_POINTS", "order_deviation_points", 10, int, "execution", "Order deviation", "MT5 slippage tolerance in points for new entry orders.", 0, 500, "1", "pts"),
    SettingSpec("MANUAL_CLOSE_DEVIATION_POINTS", "manual_close_deviation_points", 20, int, "execution", "Manual close deviation", "MT5 slippage tolerance in points for dashboard/manual close requests.", 0, 500, "1", "pts"),
    SettingSpec("PROTECTIVE_CLOSE_DEVIATION_POINTS", "protective_close_deviation_points", 10, int, "execution", "Protective close deviation", "MT5 slippage tolerance in points for profit lock and protective closes.", 0, 500, "1", "pts"),
    SettingSpec("EXECUTION_MAX_TRADES", "execution_max_trades", 50, int, "execution", "Dashboard trade history", "Maximum recent executions kept in dashboard memory.", 1, 1000, "1"),

    SettingSpec("AI_CHART_MIN_CONFIDENCE", "ai_chart_min_confidence", 58, int, "ai_chart", "Minimum confidence", "Minimum AI/local chart confidence required before a signal is allowed.", 1, 100, "1", "%"),
    SettingSpec("AI_CHART_SCAN_COOLDOWN_SECS", "ai_chart_scan_cooldown_secs", 60, int, "ai_chart", "Scan cooldown", "Seconds before the same symbol may be analysed again by the AI chart strategy.", 0, 3600, "1", "sec"),
    SettingSpec("AI_CHART_MOMENTUM_LOOKBACK", "ai_chart_momentum_lookback", 12, int, "ai_chart", "Momentum lookback", "Bars used by the local fallback to judge recent direction.", 3, 100, "1"),
    SettingSpec("AI_CHART_MIN_MOMENTUM_ATR", "ai_chart_min_momentum_atr", 0.12, float, "ai_chart", "Minimum momentum", "Minimum recent move in ATR units required by the local fallback.", 0, 5, "0.01", "ATR"),
    SettingSpec("AI_CHART_TP1_ATR", "ai_chart_tp1_atr", 1.2, float, "ai_chart", "AI TP1 distance", "Fallback TP1 distance in ATR when the AI strategy builds its own trade plan.", 0.1, 10, "0.1", "ATR"),
    SettingSpec("AI_CHART_TP2_ATR", "ai_chart_tp2_atr", 2.2, float, "ai_chart", "AI TP2 distance", "Fallback TP2 distance in ATR when the AI strategy builds its own trade plan.", 0.1, 20, "0.1", "ATR"),
    SettingSpec("AI_CHART_TP3_ATR", "ai_chart_tp3_atr", 3.4, float, "ai_chart", "AI TP3 distance", "Fallback final TP distance in ATR used as the broker TP.", 0.1, 30, "0.1", "ATR"),
)


STRATEGY_ENABLED_KEYS = {
}

STRATEGY_NAME_TO_ID = {
    "AI Chart": "ai_chart",
}

STRATEGY_CLASS_TO_ID = {
    "AIChartStrategy": "ai_chart",
}


def load_config_values(environ=os.environ) -> dict[str, Any]:
    values = {}
    for spec in SETTING_SPECS:
        raw = environ.get(spec.key, spec.default)
        try:
            values[spec.key] = spec.cast(raw)
        except (TypeError, ValueError):
            values[spec.key] = spec.default
    return values


def specs_payload() -> list[dict[str, Any]]:
    return [
        {
            "key": spec.key,
            "body_key": spec.body_key,
            "group": spec.group,
            "label": spec.label,
            "desc": spec.desc,
            "default": spec.default,
            "type": "bool" if spec.cast is parse_bool else "int" if spec.cast is int else "float",
            "min": spec.min_value,
            "max": spec.max_value,
            "step": spec.step,
            "unit": spec.unit,
        }
        for spec in SETTING_SPECS
    ]


def settings_payload(config: dict[str, Any]) -> dict[str, Any]:
    return {spec.body_key: config.get(spec.key, spec.default) for spec in SETTING_SPECS}


def apply_settings_payload(config: dict[str, Any], body: dict[str, Any]) -> tuple[dict[str, str], list[str]]:
    parsed: dict[str, Any] = {}
    specs_by_key = {spec.key: spec for spec in SETTING_SPECS}
    for spec in SETTING_SPECS:
        if spec.body_key not in body:
            continue
        value = spec.cast(body[spec.body_key])
        if spec.min_value is not None and value < spec.min_value:
            raise ValueError(f"{spec.label} must be at least {spec.min_value}")
        if spec.max_value is not None and value > spec.max_value:
            raise ValueError(f"{spec.label} must be at most {spec.max_value}")
        parsed[spec.key] = value

    candidate = {
        **{spec.key: spec.default for spec in SETTING_SPECS},
        **config,
        **parsed,
    }
    if not candidate.get("REGIME_FAST_EMA", 0) < candidate.get("REGIME_MID_EMA", 0) < candidate.get("REGIME_SLOW_EMA", 0):
        raise ValueError("REGIME_FAST_EMA, REGIME_MID_EMA and REGIME_SLOW_EMA must be strictly increasing")

    env_data: dict[str, str] = {}
    changed: list[str] = []
    for key, value in parsed.items():
        spec = specs_by_key[key]
        old_value = config.get(spec.key, spec.default)
        config[spec.key] = value
        env_data[spec.key] = "true" if isinstance(value, bool) and value else "false" if isinstance(value, bool) else str(value)
        if str(old_value) != str(value):
            changed.append(f"{spec.key}: {old_value} -> {value}")
    return env_data, changed
