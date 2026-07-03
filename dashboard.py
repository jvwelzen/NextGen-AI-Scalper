import os
import time
import datetime
import MetaTrader5 as mt5
from flask import jsonify, render_template_string, request
from dashboard_state import DASHBOARD, DASHBOARD_LOCK
from config import CONFIG, reload_config
from daytime import (
    format_local_timestamp,
    history_query_window,
    hour_in_range,
    local_datetime_from_timestamp,
    session_hour_from_timestamp,
    system_local_datetime_from_timestamp,
    timestamp_in_trading_day,
    trading_day_bounds,
    trading_day_label,
    trading_day_label_for_timestamp,
    trading_day_labels,
)
from logger import clean_log_text, log
from symbol_manager import (
    SYMBOL_FIELDS,
    TEXT_SYMBOL_FIELDS,
    dedupe_symbol_names,
    legacy_symbol_env_key,
    load_symbol_overrides,
    split_symbol_env_key,
    symbol_env_key,
    symbol_env_keys,
    trade_params,
)
from trade_journal import find_trade_snapshot, load_trade_snapshots
from trade_excursion import find_trade_excursion, load_trade_excursions, record_event
from mobile_detection import is_phone_user_agent
from settings_schema import (
    SETTING_SPECS,
    STRATEGY_ENABLED_KEYS,
    apply_settings_payload,
    settings_payload,
    specs_payload,
)

def _resource_path(relative: str) -> str:
    """Return absolute path - works both from source and PyInstaller exe."""
    import sys
    base = getattr(sys, "_MEIPASS", None) or os.path.dirname(os.path.abspath(__file__))
    return os.path.join(base, relative)


HTML = open(_resource_path("static/index.html"), encoding="utf-8").read()
HTML_MOBILE = open(_resource_path("static/index_mobile.html"), encoding="utf-8").read()

_BROKER_OFFSET_SYNC_LAST = 0.0
_ENV_MTIME = None
_ENV_VERSION = 0


def _sync_broker_time_offset(force: bool = False):
    """Detect whether MT5 timestamps are broker-server time rather than UTC."""
    global _BROKER_OFFSET_SYNC_LAST
    now = time.time()
    if not force and now - _BROKER_OFFSET_SYNC_LAST < 60:
        return
    _BROKER_OFFSET_SYNC_LAST = now
    for sym in CONFIG.get("SYMBOLS", []):
        try:
            tick = mt5.symbol_info_tick(str(sym).strip())
        except Exception:
            tick = None
        if not tick or not getattr(tick, "time", None):
            continue
        raw_offset = (float(tick.time) - now) / 3600.0
        rounded = round(raw_offset)
        if -12 <= rounded <= 14 and abs(raw_offset - rounded) <= 0.25:
            CONFIG["BROKER_UTC_OFFSET_HOURS"] = float(rounded)
            return


def _is_phone_request() -> bool:
    return is_phone_user_agent(request.headers.get("User-Agent") or "")


def _read_env():
    """Return the current .env file as a dict (best-effort)."""
    env = {}
    try:
        with open(".env", encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if line and not line.startswith("#") and "=" in line:
                    k, _, v = line.partition("=")
                    env[k.strip()] = v.strip()
    except FileNotFoundError:
        pass
    return env


def _env_mtime():
    try:
        return os.path.getmtime(".env")
    except OSError:
        return None


def _sync_config_from_env_if_changed(force: bool = False) -> bool:
    """Reload runtime CONFIG and symbol overrides when .env changes on disk."""
    global _ENV_MTIME, _ENV_VERSION
    mtime = _env_mtime()
    if not force and mtime == _ENV_MTIME:
        return False

    _ENV_MTIME = mtime
    if mtime is None:
        return False

    env = _read_env()
    os.environ.update({key: str(value) for key, value in env.items()})
    reload_config(env)
    load_symbol_overrides(CONFIG, env)
    _ENV_VERSION += 1
    if force:
        log("[Settings] Loaded .env settings")
    else:
        log("[Settings] Detected .env change - settings reloaded")
    return True


def _current_day_deals():
    _sync_broker_time_offset()
    date_from, date_to = history_query_window(CONFIG)
    return mt5.history_deals_get(date_from, date_to) or []


def _current_magic() -> int:
    try:
        return int(CONFIG.get("MAGIC", 0) or 0)
    except (TypeError, ValueError):
        return 0


def _deal_magic_matches(deal) -> bool:
    magic = _current_magic()
    return not magic or int(getattr(deal, "magic", 0) or 0) == magic


def _entry_deal(deals):
    ordered = sorted(deals, key=lambda item: getattr(item, "time", 0))
    return next((item for item in ordered if getattr(item, "entry", None) == 0), None)


def _position_matches_current_magic(deals) -> bool:
    entry = _entry_deal(deals)
    if entry is not None:
        return _deal_magic_matches(entry)
    return any(_deal_magic_matches(item) for item in deals)


def _normalize_strategy_comment(comment: str) -> str:
    value = (comment or "").strip()
    if value.upper().startswith("NEXTGEN:"):
        value = value.split(":", 1)[1].strip()
    upper = value.upper().replace("_", "-")
    if upper in {"AI-TP1", "AI-TP2", "AI-TP3", "AI CHART", "AI-CHART", "AI BASKET", "AI-BASKET"}:
        return "AI Chart"
    if upper in {"TP1", "TP2", "TP3", "MANUALCLOSE", "EMPTYBASKET"} or not value:
        return "Unknown"
    return value


def _sum_current_day_closed_pnl() -> float:
    total = 0.0
    for deal in _current_day_deals():
        if (
            deal.entry in (1, 2)
            and _deal_magic_matches(deal)
            and timestamp_in_trading_day(deal.time, CONFIG)
        ):
            total += deal.profit
    return round(total, 2)


def _write_env(data: dict):
    """Merge data into .env, preserving comments. Creates file if absent."""
    lines = []
    try:
        with open(".env", encoding="utf-8") as f:
            lines = f.readlines()
    except FileNotFoundError:
        pass

    seen = set()
    new_lines = []
    for line in lines:
        stripped = line.strip()
        if stripped and not stripped.startswith("#") and "=" in stripped:
            k = stripped.split("=", 1)[0].strip()
            if k in data:
                seen.add(k)
                if data[k] is not None:
                    new_lines.append(f"{k}={data[k]}\n")
                continue
        new_lines.append(line)

    for k, v in data.items():
        if k not in seen and v is not None:
            new_lines.append(f"{k}={v}\n")

    with open(".env", "w", encoding="utf-8") as f:
        f.writelines(new_lines)


def _get_spread_overrides(symbols) -> dict:
    """Return a dict of {symbol: limit} for any symbol that has a per-symbol
    SPREAD_<SYMBOL> key set in the current environment / .env file.
    Only returns symbols that have an explicit override - symbols using the
    category default are omitted so the UI can show an empty placeholder.
    """
    overrides = {}
    env = _read_env()
    for sym in symbols:
        env_key = f"SPREAD_{sym.replace('-', '_')}"
        if env_key in env:
            try:
                overrides[sym] = float(env[env_key])
            except ValueError:
                pass
    return overrides



FIRST_RUN_DEFAULTS = {
    'MT5_PATH': 'C:/Program Files/MetaTrader 5/terminal64.exe',
    'MAGIC': '20260616',
    'LOOP_DELAY': '5',
    'LOCAL_TIMEZONE': 'Europe/Amsterdam',
    'TRADING_DAY_RESET_TIME': '23:00',
    'SESSION_TIME_MODE': 'local',
    'BROKER_UTC_OFFSET_HOURS': '0',
    'DASHBOARD_PORT': '5001',
    'SYMBOLS': 'AUDUSD,CL-OIL,EURAUD,EURCAD,EURCHF,EURGBP,EURJPY,EURNZD,EURUSD,GBPAUD,GBPCAD,GBPCHF,GBPJPY,GBPNZD,GBPUSD,NZDUSD,USDCAD,USDCHF,USDJPY,XAGUSD,XAUUSD',
    'AI_CHART_MIN_CONFIDENCE': '58',
    'AI_CHART_SCAN_COOLDOWN_SECS': '60',
    'AI_CHART_MOMENTUM_LOOKBACK': '12',
    'AI_CHART_MIN_MOMENTUM_ATR': '0.12',
    'AI_CHART_TP1_ATR': '1.2',
    'AI_CHART_TP2_ATR': '2.2',
    'AI_CHART_TP3_ATR': '3.4',
    'SESSION_LONDON_ENABLED': 'True',
    'SESSION_LONDON_START': '13',
    'SESSION_LONDON_END': '15',
    'SESSION_NEWYORK_ENABLED': 'True',
    'SESSION_NEWYORK_START': '15',
    'SESSION_NEWYORK_END': '21',
    'SESSION_ASIA_ENABLED': 'True',
    'SESSION_ASIA_START': '2',
    'SESSION_ASIA_END': '4',
    'PORTFOLIO_RISK_ENABLED': 'True',
    'PORTFOLIO_MAX_DRAWDOWN_PCT': '25.0',
    'PORTFOLIO_MAX_OPEN_RISK_PCT': '25.0',
    'PORTFOLIO_MAX_DAILY_LOSS_PCT': '100.0',
    'PORTFOLIO_MAX_DAILY_PROFIT_PCT': '30.0',
    'PORTFOLIO_MAX_DAILY_TRADES': '200',
    'OPEN_PROFIT_LOCK_ENABLED': 'True',
    'OPEN_PROFIT_LOCK_INTERVAL_SECS': '300',
    'OPEN_PROFIT_LOCK_MIN_PROFIT': '10.0',
    'OPEN_PROFIT_LOCK_FRACTION': '0.25',
    'OPEN_PROFIT_LOCK_MIN_NET_GAIN': '5.0',
    'OPEN_PROFIT_LOCK_FAST_ENABLED': 'True',
    'OPEN_PROFIT_LOCK_FAST_INTERVAL_SECS': '60',
    'OPEN_PROFIT_LOCK_FAST_MIN_PROFIT': '5.0',
    'OPEN_PROFIT_LOCK_FAST_FRACTION': '0.5',
    'OPEN_PROFIT_LOCK_FAST_MIN_NET_GAIN': '5.0',
    'OPEN_PNL_BASKET_GUARD_ENABLED': 'False',
    'OPEN_PNL_BASKET_GUARD_TARGET': '150.0',
    'OPEN_PNL_BASKET_GUARD_COOLDOWN_SECS': '300',
    'REGIME_FAST_EMA': '8',
    'REGIME_MID_EMA': '21',
    'REGIME_SLOW_EMA': '50',
    'REGIME_ATR_FACTOR': '1.1',
    'REGIME_ATR_LOOKBACK': '50',
    'REGIME_TREND_THRESHOLD': '0.6',
    'REGIME_ALIGN_NORM': '2.0',
    'REGIME_M1_EMA': '5',
    'REGIME_H1_EMA': '10',
    'REGIME_RSI_PERIOD': '14',
    'REGIME_ATR_SCORE_FACTOR': '2.0',
    'ENTRY_COOLDOWN_SECS': '300',
    'TRAIL_COOLDOWN_SECS': '30',
    'MIN_STOP_FACTOR': '1.1',
    'ORDER_DEVIATION_POINTS': '10',
    'MANUAL_CLOSE_DEVIATION_POINTS': '20',
    'PROTECTIVE_CLOSE_DEVIATION_POINTS': '10',
    'EXECUTION_MAX_TRADES': '50',
    'SYM_AUDUSD_RISK': '0.3',
    'SYM_AUDUSD_SPREAD': '15.0',
    'SYM_AUDUSD_MIN_SCORE': '0.55',
    'SYM_AUDUSD_MIN_LIQUIDITY': '0.6',
    'SYM_AUDUSD_ATR_MULT': '0.9',
    'SYM_AUDUSD_MIN_ENTRY_DIST': '0.5',
    'SYM_AUDUSD_TRAIL_TRIGGER': '0.6',
    'SYM_AUDUSD_TRAIL_STEP': '0.25',
    'SYM_AUDUSD_BE_AFTER_TP1': '1.0',
    'SYM_AUDUSD_BE_OFFSET_ATR': '0.03',
    'SYM_AUDUSD_AI_MAX_ENTRY_DIST_ATR': '0.25',
    'SYM_AUDUSD_AI_MAX_SL_ATR': '1.5',
    'SYM_AUDUSD_AI_MIN_TP1_ATR': '0.7',
    'SYM_AUDUSD_AI_MAX_TP1_ATR': '1.6',
    'SYM_AUDUSD_AI_MAX_TP2_ATR': '2.8',
    'SYM_AUDUSD_AI_MAX_TP3_ATR': '4.0',
    'SYM_CL-OIL_RISK': '0.2',
    'SYM_CL-OIL_SPREAD': '77.0',
    'SYM_CL-OIL_MIN_SCORE': '0.55',
    'SYM_CL-OIL_MIN_LIQUIDITY': '0.6',
    'SYM_CL-OIL_ATR_MULT': '1.4',
    'SYM_CL-OIL_MIN_ENTRY_DIST': '0.8',
    'SYM_CL-OIL_TRAIL_TRIGGER': '0.9',
    'SYM_CL-OIL_TRAIL_STEP': '0.4',
    'SYM_CL-OIL_BE_AFTER_TP1': '1.0',
    'SYM_CL-OIL_BE_OFFSET_ATR': '0.05',
    'SYM_CL-OIL_AI_MAX_ENTRY_DIST_ATR': '0.45',
    'SYM_CL-OIL_AI_MAX_SL_ATR': '2.4',
    'SYM_CL-OIL_AI_MIN_TP1_ATR': '1.0',
    'SYM_CL-OIL_AI_MAX_TP1_ATR': '2.4',
    'SYM_CL-OIL_AI_MAX_TP2_ATR': '4.2',
    'SYM_CL-OIL_AI_MAX_TP3_ATR': '5.8',
    'SYM_EURAUD_RISK': '0.25',
    'SYM_EURAUD_SPREAD': '12.0',
    'SYM_EURAUD_MIN_SCORE': '0.55',
    'SYM_EURAUD_MIN_LIQUIDITY': '0.6',
    'SYM_EURAUD_ATR_MULT': '1.2',
    'SYM_EURAUD_MIN_ENTRY_DIST': '0.7',
    'SYM_EURAUD_TRAIL_TRIGGER': '0.8',
    'SYM_EURAUD_TRAIL_STEP': '0.35',
    'SYM_EURAUD_BE_AFTER_TP1': '1.0',
    'SYM_EURAUD_BE_OFFSET_ATR': '0.04',
    'SYM_EURAUD_AI_MAX_ENTRY_DIST_ATR': '0.32',
    'SYM_EURAUD_AI_MAX_SL_ATR': '1.9',
    'SYM_EURAUD_AI_MIN_TP1_ATR': '0.8',
    'SYM_EURAUD_AI_MAX_TP1_ATR': '2.0',
    'SYM_EURAUD_AI_MAX_TP2_ATR': '3.5',
    'SYM_EURAUD_AI_MAX_TP3_ATR': '4.8',
    'SYM_EURCAD_RISK': '0.2',
    'SYM_EURCAD_SPREAD': '16.0',
    'SYM_EURCAD_MIN_SCORE': '0.55',
    'SYM_EURCAD_MIN_LIQUIDITY': '0.6',
    'SYM_EURCAD_ATR_MULT': '1.2',
    'SYM_EURCAD_MIN_ENTRY_DIST': '0.7',
    'SYM_EURCAD_TRAIL_TRIGGER': '0.8',
    'SYM_EURCAD_TRAIL_STEP': '0.35',
    'SYM_EURCAD_BE_AFTER_TP1': '1.0',
    'SYM_EURCAD_BE_OFFSET_ATR': '0.04',
    'SYM_EURCAD_AI_MAX_ENTRY_DIST_ATR': '0.32',
    'SYM_EURCAD_AI_MAX_SL_ATR': '1.9',
    'SYM_EURCAD_AI_MIN_TP1_ATR': '0.8',
    'SYM_EURCAD_AI_MAX_TP1_ATR': '2.0',
    'SYM_EURCAD_AI_MAX_TP2_ATR': '3.5',
    'SYM_EURCAD_AI_MAX_TP3_ATR': '4.8',
    'SYM_EURCHF_RISK': '0.23',
    'SYM_EURCHF_SPREAD': '15.0',
    'SYM_EURCHF_MIN_SCORE': '0.55',
    'SYM_EURCHF_MIN_LIQUIDITY': '0.6',
    'SYM_EURCHF_ATR_MULT': '1.1',
    'SYM_EURCHF_MIN_ENTRY_DIST': '0.65',
    'SYM_EURCHF_TRAIL_TRIGGER': '0.75',
    'SYM_EURCHF_TRAIL_STEP': '0.35',
    'SYM_EURCHF_BE_AFTER_TP1': '1.0',
    'SYM_EURCHF_BE_OFFSET_ATR': '0.04',
    'SYM_EURCHF_AI_MAX_ENTRY_DIST_ATR': '0.3',
    'SYM_EURCHF_AI_MAX_SL_ATR': '1.7',
    'SYM_EURCHF_AI_MIN_TP1_ATR': '0.75',
    'SYM_EURCHF_AI_MAX_TP1_ATR': '1.8',
    'SYM_EURCHF_AI_MAX_TP2_ATR': '3.2',
    'SYM_EURCHF_AI_MAX_TP3_ATR': '4.5',
    'SYM_EURGBP_RISK': '0.103',
    'SYM_EURGBP_SPREAD': '12.0',
    'SYM_EURGBP_MIN_SCORE': '0.55',
    'SYM_EURGBP_MIN_LIQUIDITY': '0.6',
    'SYM_EURGBP_ATR_MULT': '0.9',
    'SYM_EURGBP_MIN_ENTRY_DIST': '0.5',
    'SYM_EURGBP_TRAIL_TRIGGER': '0.6',
    'SYM_EURGBP_TRAIL_STEP': '0.25',
    'SYM_EURGBP_BE_AFTER_TP1': '1.0',
    'SYM_EURGBP_BE_OFFSET_ATR': '0.04',
    'SYM_EURGBP_AI_MAX_ENTRY_DIST_ATR': '0.3',
    'SYM_EURGBP_AI_MAX_SL_ATR': '1.7',
    'SYM_EURGBP_AI_MIN_TP1_ATR': '0.75',
    'SYM_EURGBP_AI_MAX_TP1_ATR': '1.8',
    'SYM_EURGBP_AI_MAX_TP2_ATR': '3.2',
    'SYM_EURGBP_AI_MAX_TP3_ATR': '4.5',
    'SYM_EURJPY_RISK': '0.27',
    'SYM_EURJPY_SPREAD': '13.0',
    'SYM_EURJPY_MIN_SCORE': '0.55',
    'SYM_EURJPY_MIN_LIQUIDITY': '0.6',
    'SYM_EURJPY_ATR_MULT': '1.1',
    'SYM_EURJPY_MIN_ENTRY_DIST': '0.6',
    'SYM_EURJPY_TRAIL_TRIGGER': '0.7',
    'SYM_EURJPY_TRAIL_STEP': '0.32',
    'SYM_EURJPY_BE_AFTER_TP1': '1.0',
    'SYM_EURJPY_BE_OFFSET_ATR': '0.04',
    'SYM_EURJPY_AI_MAX_ENTRY_DIST_ATR': '0.3',
    'SYM_EURJPY_AI_MAX_SL_ATR': '1.8',
    'SYM_EURJPY_AI_MIN_TP1_ATR': '0.75',
    'SYM_EURJPY_AI_MAX_TP1_ATR': '1.9',
    'SYM_EURJPY_AI_MAX_TP2_ATR': '3.3',
    'SYM_EURJPY_AI_MAX_TP3_ATR': '4.6',
    'SYM_EURNZD_RISK': '0.23',
    'SYM_EURNZD_SPREAD': '17.0',
    'SYM_EURNZD_MIN_SCORE': '0.55',
    'SYM_EURNZD_MIN_LIQUIDITY': '0.6',
    'SYM_EURNZD_ATR_MULT': '1.3',
    'SYM_EURNZD_MIN_ENTRY_DIST': '0.8',
    'SYM_EURNZD_TRAIL_TRIGGER': '0.9',
    'SYM_EURNZD_TRAIL_STEP': '0.4',
    'SYM_EURNZD_BE_AFTER_TP1': '1.0',
    'SYM_EURNZD_BE_OFFSET_ATR': '0.05',
    'SYM_EURNZD_AI_MAX_ENTRY_DIST_ATR': '0.35',
    'SYM_EURNZD_AI_MAX_SL_ATR': '2.0',
    'SYM_EURNZD_AI_MIN_TP1_ATR': '0.85',
    'SYM_EURNZD_AI_MAX_TP1_ATR': '2.1',
    'SYM_EURNZD_AI_MAX_TP2_ATR': '3.7',
    'SYM_EURNZD_AI_MAX_TP3_ATR': '5.0',
    'SYM_EURUSD_RISK': '0.28',
    'SYM_EURUSD_SPREAD': '14.0',
    'SYM_EURUSD_MIN_SCORE': '0.55',
    'SYM_EURUSD_MIN_LIQUIDITY': '0.6',
    'SYM_EURUSD_ATR_MULT': '0.9',
    'SYM_EURUSD_MIN_ENTRY_DIST': '0.45',
    'SYM_EURUSD_TRAIL_TRIGGER': '0.55',
    'SYM_EURUSD_TRAIL_STEP': '0.25',
    'SYM_EURUSD_BE_AFTER_TP1': '1.0',
    'SYM_EURUSD_BE_OFFSET_ATR': '0.03',
    'SYM_EURUSD_AI_MAX_ENTRY_DIST_ATR': '0.25',
    'SYM_EURUSD_AI_MAX_SL_ATR': '1.5',
    'SYM_EURUSD_AI_MIN_TP1_ATR': '0.7',
    'SYM_EURUSD_AI_MAX_TP1_ATR': '1.6',
    'SYM_EURUSD_AI_MAX_TP2_ATR': '2.8',
    'SYM_EURUSD_AI_MAX_TP3_ATR': '4.0',
    'SYM_GBPAUD_RISK': '0.23',
    'SYM_GBPAUD_SPREAD': '18.0',
    'SYM_GBPAUD_MIN_SCORE': '0.55',
    'SYM_GBPAUD_MIN_LIQUIDITY': '0.6',
    'SYM_GBPAUD_ATR_MULT': '1.3',
    'SYM_GBPAUD_MIN_ENTRY_DIST': '0.85',
    'SYM_GBPAUD_TRAIL_TRIGGER': '0.95',
    'SYM_GBPAUD_TRAIL_STEP': '0.42',
    'SYM_GBPAUD_BE_AFTER_TP1': '1.0',
    'SYM_GBPAUD_BE_OFFSET_ATR': '0.05',
    'SYM_GBPAUD_AI_MAX_ENTRY_DIST_ATR': '0.35',
    'SYM_GBPAUD_AI_MAX_SL_ATR': '2.0',
    'SYM_GBPAUD_AI_MIN_TP1_ATR': '0.85',
    'SYM_GBPAUD_AI_MAX_TP1_ATR': '2.1',
    'SYM_GBPAUD_AI_MAX_TP2_ATR': '3.7',
    'SYM_GBPAUD_AI_MAX_TP3_ATR': '5.0',
    'SYM_GBPCAD_RISK': '0.23',
    'SYM_GBPCAD_SPREAD': '18.0',
    'SYM_GBPCAD_MIN_SCORE': '0.55',
    'SYM_GBPCAD_MIN_LIQUIDITY': '0.6',
    'SYM_GBPCAD_ATR_MULT': '1.3',
    'SYM_GBPCAD_MIN_ENTRY_DIST': '0.85',
    'SYM_GBPCAD_TRAIL_TRIGGER': '0.95',
    'SYM_GBPCAD_TRAIL_STEP': '0.42',
    'SYM_GBPCAD_BE_AFTER_TP1': '1.0',
    'SYM_GBPCAD_BE_OFFSET_ATR': '0.05',
    'SYM_GBPCAD_AI_MAX_ENTRY_DIST_ATR': '0.35',
    'SYM_GBPCAD_AI_MAX_SL_ATR': '2.0',
    'SYM_GBPCAD_AI_MIN_TP1_ATR': '0.85',
    'SYM_GBPCAD_AI_MAX_TP1_ATR': '2.1',
    'SYM_GBPCAD_AI_MAX_TP2_ATR': '3.7',
    'SYM_GBPCAD_AI_MAX_TP3_ATR': '5.0',
    'SYM_GBPCHF_RISK': '0.21',
    'SYM_GBPCHF_SPREAD': '12.0',
    'SYM_GBPCHF_MIN_SCORE': '0.55',
    'SYM_GBPCHF_MIN_LIQUIDITY': '0.6',
    'SYM_GBPCHF_ATR_MULT': '1.2',
    'SYM_GBPCHF_MIN_ENTRY_DIST': '0.8',
    'SYM_GBPCHF_TRAIL_TRIGGER': '0.9',
    'SYM_GBPCHF_TRAIL_STEP': '0.4',
    'SYM_GBPCHF_BE_AFTER_TP1': '1.0',
    'SYM_GBPCHF_BE_OFFSET_ATR': '0.04',
    'SYM_GBPCHF_AI_MAX_ENTRY_DIST_ATR': '0.32',
    'SYM_GBPCHF_AI_MAX_SL_ATR': '1.9',
    'SYM_GBPCHF_AI_MIN_TP1_ATR': '0.8',
    'SYM_GBPCHF_AI_MAX_TP1_ATR': '2.0',
    'SYM_GBPCHF_AI_MAX_TP2_ATR': '3.5',
    'SYM_GBPCHF_AI_MAX_TP3_ATR': '4.8',
    'SYM_GBPJPY_RISK': '0.25',
    'SYM_GBPJPY_SPREAD': '22.0',
    'SYM_GBPJPY_MIN_SCORE': '0.55',
    'SYM_GBPJPY_MIN_LIQUIDITY': '0.6',
    'SYM_GBPJPY_ATR_MULT': '1.3',
    'SYM_GBPJPY_MIN_ENTRY_DIST': '0.8',
    'SYM_GBPJPY_TRAIL_TRIGGER': '0.9',
    'SYM_GBPJPY_TRAIL_STEP': '0.4',
    'SYM_GBPJPY_BE_AFTER_TP1': '1.0',
    'SYM_GBPJPY_BE_OFFSET_ATR': '0.05',
    'SYM_GBPJPY_AI_MAX_ENTRY_DIST_ATR': '0.35',
    'SYM_GBPJPY_AI_MAX_SL_ATR': '2.0',
    'SYM_GBPJPY_AI_MIN_TP1_ATR': '0.85',
    'SYM_GBPJPY_AI_MAX_TP1_ATR': '2.1',
    'SYM_GBPJPY_AI_MAX_TP2_ATR': '3.7',
    'SYM_GBPJPY_AI_MAX_TP3_ATR': '5.0',
    'SYM_GBPNZD_RISK': '0.16',
    'SYM_GBPNZD_SPREAD': '18.0',
    'SYM_GBPNZD_MIN_SCORE': '0.55',
    'SYM_GBPNZD_MIN_LIQUIDITY': '0.6',
    'SYM_GBPNZD_ATR_MULT': '1.4',
    'SYM_GBPNZD_MIN_ENTRY_DIST': '0.9',
    'SYM_GBPNZD_TRAIL_TRIGGER': '1.0',
    'SYM_GBPNZD_TRAIL_STEP': '0.45',
    'SYM_GBPNZD_BE_AFTER_TP1': '1.0',
    'SYM_GBPNZD_BE_OFFSET_ATR': '0.05',
    'SYM_GBPNZD_AI_MAX_ENTRY_DIST_ATR': '0.38',
    'SYM_GBPNZD_AI_MAX_SL_ATR': '2.1',
    'SYM_GBPNZD_AI_MIN_TP1_ATR': '0.9',
    'SYM_GBPNZD_AI_MAX_TP1_ATR': '2.2',
    'SYM_GBPNZD_AI_MAX_TP2_ATR': '3.9',
    'SYM_GBPNZD_AI_MAX_TP3_ATR': '5.2',
    'SYM_GBPUSD_RISK': '0.28',
    'SYM_GBPUSD_SPREAD': '16.0',
    'SYM_GBPUSD_MIN_SCORE': '0.55',
    'SYM_GBPUSD_MIN_LIQUIDITY': '0.6',
    'SYM_GBPUSD_ATR_MULT': '1.0',
    'SYM_GBPUSD_MIN_ENTRY_DIST': '0.5',
    'SYM_GBPUSD_TRAIL_TRIGGER': '0.6',
    'SYM_GBPUSD_TRAIL_STEP': '0.25',
    'SYM_GBPUSD_BE_AFTER_TP1': '1.0',
    'SYM_GBPUSD_BE_OFFSET_ATR': '0.03',
    'SYM_GBPUSD_AI_MAX_ENTRY_DIST_ATR': '0.25',
    'SYM_GBPUSD_AI_MAX_SL_ATR': '1.6',
    'SYM_GBPUSD_AI_MIN_TP1_ATR': '0.7',
    'SYM_GBPUSD_AI_MAX_TP1_ATR': '1.7',
    'SYM_GBPUSD_AI_MAX_TP2_ATR': '3.0',
    'SYM_GBPUSD_AI_MAX_TP3_ATR': '4.2',
    'SYM_NZDUSD_RISK': '0.27',
    'SYM_NZDUSD_SPREAD': '15.0',
    'SYM_NZDUSD_MIN_SCORE': '0.55',
    'SYM_NZDUSD_MIN_LIQUIDITY': '0.6',
    'SYM_NZDUSD_ATR_MULT': '1.0',
    'SYM_NZDUSD_MIN_ENTRY_DIST': '0.55',
    'SYM_NZDUSD_TRAIL_TRIGGER': '0.65',
    'SYM_NZDUSD_TRAIL_STEP': '0.3',
    'SYM_NZDUSD_BE_AFTER_TP1': '1.0',
    'SYM_NZDUSD_BE_OFFSET_ATR': '0.03',
    'SYM_NZDUSD_AI_MAX_ENTRY_DIST_ATR': '0.25',
    'SYM_NZDUSD_AI_MAX_SL_ATR': '1.6',
    'SYM_NZDUSD_AI_MIN_TP1_ATR': '0.7',
    'SYM_NZDUSD_AI_MAX_TP1_ATR': '1.7',
    'SYM_NZDUSD_AI_MAX_TP2_ATR': '3.0',
    'SYM_NZDUSD_AI_MAX_TP3_ATR': '4.2',
    'SYM_USDCAD_RISK': '0.28',
    'SYM_USDCAD_SPREAD': '12.0',
    'SYM_USDCAD_MIN_SCORE': '0.55',
    'SYM_USDCAD_MIN_LIQUIDITY': '0.6',
    'SYM_USDCAD_ATR_MULT': '1.0',
    'SYM_USDCAD_MIN_ENTRY_DIST': '0.55',
    'SYM_USDCAD_TRAIL_TRIGGER': '0.65',
    'SYM_USDCAD_TRAIL_STEP': '0.3',
    'SYM_USDCAD_BE_AFTER_TP1': '1.0',
    'SYM_USDCAD_BE_OFFSET_ATR': '0.03',
    'SYM_USDCAD_AI_MAX_ENTRY_DIST_ATR': '0.25',
    'SYM_USDCAD_AI_MAX_SL_ATR': '1.6',
    'SYM_USDCAD_AI_MIN_TP1_ATR': '0.7',
    'SYM_USDCAD_AI_MAX_TP1_ATR': '1.7',
    'SYM_USDCAD_AI_MAX_TP2_ATR': '3.0',
    'SYM_USDCAD_AI_MAX_TP3_ATR': '4.2',
    'SYM_USDCHF_RISK': '0.2',
    'SYM_USDCHF_SPREAD': '14.0',
    'SYM_USDCHF_MIN_SCORE': '0.55',
    'SYM_USDCHF_MIN_LIQUIDITY': '0.6',
    'SYM_USDCHF_ATR_MULT': '1.1',
    'SYM_USDCHF_MIN_ENTRY_DIST': '0.6',
    'SYM_USDCHF_TRAIL_TRIGGER': '0.7',
    'SYM_USDCHF_TRAIL_STEP': '0.32',
    'SYM_USDCHF_BE_AFTER_TP1': '1.0',
    'SYM_USDCHF_BE_OFFSET_ATR': '0.03',
    'SYM_USDCHF_AI_MAX_ENTRY_DIST_ATR': '0.25',
    'SYM_USDCHF_AI_MAX_SL_ATR': '1.5',
    'SYM_USDCHF_AI_MIN_TP1_ATR': '0.7',
    'SYM_USDCHF_AI_MAX_TP1_ATR': '1.6',
    'SYM_USDCHF_AI_MAX_TP2_ATR': '2.8',
    'SYM_USDCHF_AI_MAX_TP3_ATR': '4.0',
    'SYM_USDJPY_RISK': '0.28',
    'SYM_USDJPY_SPREAD': '19.0',
    'SYM_USDJPY_MIN_SCORE': '0.55',
    'SYM_USDJPY_MIN_LIQUIDITY': '0.6',
    'SYM_USDJPY_ATR_MULT': '0.9',
    'SYM_USDJPY_MIN_ENTRY_DIST': '0.45',
    'SYM_USDJPY_TRAIL_TRIGGER': '0.55',
    'SYM_USDJPY_TRAIL_STEP': '0.25',
    'SYM_USDJPY_BE_AFTER_TP1': '1.0',
    'SYM_USDJPY_BE_OFFSET_ATR': '0.03',
    'SYM_USDJPY_AI_MAX_ENTRY_DIST_ATR': '0.25',
    'SYM_USDJPY_AI_MAX_SL_ATR': '1.5',
    'SYM_USDJPY_AI_MIN_TP1_ATR': '0.7',
    'SYM_USDJPY_AI_MAX_TP1_ATR': '1.6',
    'SYM_USDJPY_AI_MAX_TP2_ATR': '2.8',
    'SYM_USDJPY_AI_MAX_TP3_ATR': '4.0',
    'SYM_XAGUSD_RISK': '0.02',
    'SYM_XAGUSD_SPREAD': '22.0',
    'SYM_XAGUSD_MIN_SCORE': '0.55',
    'SYM_XAGUSD_MIN_LIQUIDITY': '0.6',
    'SYM_XAGUSD_ATR_MULT': '1.6',
    'SYM_XAGUSD_MIN_ENTRY_DIST': '0.95',
    'SYM_XAGUSD_TRAIL_TRIGGER': '1.05',
    'SYM_XAGUSD_TRAIL_STEP': '0.45',
    'SYM_XAGUSD_BE_AFTER_TP1': '1.0',
    'SYM_XAGUSD_BE_OFFSET_ATR': '0.05',
    'SYM_XAGUSD_AI_MAX_ENTRY_DIST_ATR': '0.45',
    'SYM_XAGUSD_AI_MAX_SL_ATR': '2.4',
    'SYM_XAGUSD_AI_MIN_TP1_ATR': '1.0',
    'SYM_XAGUSD_AI_MAX_TP1_ATR': '2.4',
    'SYM_XAGUSD_AI_MAX_TP2_ATR': '4.2',
    'SYM_XAGUSD_AI_MAX_TP3_ATR': '5.8',
    'SYM_XAUUSD_RISK': '0.1',
    'SYM_XAUUSD_SPREAD': '24.0',
    'SYM_XAUUSD_MIN_SCORE': '0.55',
    'SYM_XAUUSD_MIN_LIQUIDITY': '0.6',
    'SYM_XAUUSD_ATR_MULT': '1.4',
    'SYM_XAUUSD_MIN_ENTRY_DIST': '0.8',
    'SYM_XAUUSD_TRAIL_TRIGGER': '0.9',
    'SYM_XAUUSD_TRAIL_STEP': '0.4',
    'SYM_XAUUSD_BE_AFTER_TP1': '1.0',
    'SYM_XAUUSD_BE_OFFSET_ATR': '0.05',
    'SYM_XAUUSD_AI_MAX_ENTRY_DIST_ATR': '0.4',
    'SYM_XAUUSD_AI_MAX_SL_ATR': '2.2',
    'SYM_XAUUSD_AI_MIN_TP1_ATR': '0.9',
    'SYM_XAUUSD_AI_MAX_TP1_ATR': '2.2',
    'SYM_XAUUSD_AI_MAX_TP2_ATR': '4.0',
    'SYM_XAUUSD_AI_MAX_TP3_ATR': '5.5',
}
FIRST_RUN_DEFAULTS.update({
    spec.key: ("true" if spec.default is True else "false" if spec.default is False else str(spec.default))
    for spec in SETTING_SPECS
})


def _write_defaults_if_missing():
    """Write FIRST_RUN_DEFAULTS into .env for any key not already present."""
    existing = _read_env()
    to_write = {k: v for k, v in FIRST_RUN_DEFAULTS.items() if k not in existing}
    if to_write:
        _write_env(to_write)


def register_routes(app):

    @app.before_request
    def _refresh_env_before_request():
        # Keep dashboard/API state aligned with settings changed from another
        # browser, tablet, editor or a freshly written .env file.
        _sync_config_from_env_if_changed()

    @app.route("/")
    def home():
        if request.args.get("view") == "desktop":
            return render_template_string(HTML)
        if request.args.get("view") == "mobile":
            return render_template_string(HTML_MOBILE)
        if _is_phone_request():
            return render_template_string(HTML_MOBILE)
        return render_template_string(HTML)

    @app.route("/classic")
    def classic_dashboard():
        return render_template_string(HTML)

    @app.route("/mobile")
    def mobile_dashboard():
        return render_template_string(HTML_MOBILE)

    @app.route("/api/mt5_installed")
    def api_mt5_installed():
        """Check common MT5 install locations and return the first found path."""
        import glob
        candidates = [
            r"C:\Program Files\MetaTrader 5\terminal64.exe",
            r"C:\Program Files (x86)\MetaTrader 5\terminal64.exe",
        ]
        # Also scan Program Files for any broker-branded MT5 installs
        for pattern in [
            r"C:\Program Files\*\terminal64.exe",
            r"C:\Program Files (x86)\*\terminal64.exe",
        ]:
            candidates.extend(glob.glob(pattern))

        for path in candidates:
            if os.path.isfile(path):
                return jsonify({"installed": True, "path": path})
        return jsonify({"installed": False, "path": None})

    @app.route("/api/env_status")
    def api_env_status():
        env_exists = os.path.exists(".env")
        return jsonify({
            "env_exists": env_exists,
            "setup_mode": not env_exists,
        })

    @app.route("/api/start", methods=["POST"])
    def api_start():
        """Called after first-time setup save - initializes MT5 and starts trading loop."""
        try:
            env = _read_env()
            if env.get("MT5_LOGIN"):
                try:
                    CONFIG["MT5_LOGIN"] = int(env["MT5_LOGIN"])
                except ValueError:
                    pass
            if env.get("MT5_PASSWORD"):
                CONFIG["MT5_PASSWORD"] = env["MT5_PASSWORD"]
            if env.get("MT5_SERVER"):
                CONFIG["MT5_SERVER"] = env["MT5_SERVER"]
            if env.get("MT5_PATH"):
                CONFIG["MT5_PATH"] = env["MT5_PATH"]

            _write_defaults_if_missing()
            full_env = _read_env()
            os.environ.update({key: str(value) for key, value in full_env.items()})
            reload_config(full_env)

            import sys
            if getattr(sys, "frozen", False):
                import __main__ as _main
            else:
                import main as _main
            ok, err = _main.start_trading()
            if ok:
                return jsonify({"ok": True})
            else:
                return jsonify({"ok": False, "error": err}), 500
        except ValueError as e:
            return jsonify({"ok": False, "error": str(e)}), 400
        except Exception as e:
            return jsonify({"ok": False, "error": str(e)}), 500

    # -- GET /api/data ------------------------------------------
    # Account numbers (balance, equity, P&L, positions) are fetched
    # directly from MT5 on every request so the dashboard always shows
    # live values regardless of the trading loop delay.
    @app.route("/api/data")
    def api_data():
        uptime_s = int(time.time() - DASHBOARD.get("start_time", time.time()))
        h, rem   = divmod(uptime_s, 3600)
        m, s     = divmod(rem, 60)

        # -- Fresh MT5 reads (fast - no indicator work) ----------
        live = {}
        try:
            _sync_broker_time_offset()
            account = mt5.account_info()
            if account:
                live["balance"] = round(account.balance, 2)
                live["equity"]  = round(account.equity,  2)

            positions = mt5.positions_get() or []
            live["open_positions"] = len(positions)
            live["open_pnl"]       = round(sum(p.profit for p in positions), 2)
            open_risk_pct = 0.0
            for pos in positions:
                try:
                    open_risk_pct += float(trade_params(CONFIG, pos.symbol).get("risk", 0.0))
                except Exception:
                    pass
            live["portfolio_open_risk_pct"] = round(open_risk_pct, 2)

            live["daily_pnl"] = _sum_current_day_closed_pnl()
        except Exception as e:
            pass  # fall back to last loop values already in DASHBOARD

        # -- Fresh per-symbol tick + position data --------------
        # Copies the symbols dict and patches in live bid/ask/spread/pnl/pos
        # so the scanner table reflects current prices, not loop-delayed ones.
        symbols_live = {}
        for sym, snap in DASHBOARD.get("symbols", {}).items():
            entry = dict(snap)
            # Override disabled with live set - don't wait for trading loop tick
            entry["disabled"] = sym in DASHBOARD["disabled_symbols"]
            try:
                tick = mt5.symbol_info_tick(sym)
                if tick:
                    entry["bid"]    = round(tick.bid, 5)
                    entry["ask"]    = round(tick.ask, 5)
                    info = mt5.symbol_info(sym)
                    point = float(getattr(info, "point", 0) or 0)
                    if point > 0:
                        entry["spread"] = round((tick.ask - tick.bid) / point, 1)
                pos_list = mt5.positions_get(symbol=sym) or []
                entry["pnl"]       = round(sum(p.profit for p in pos_list), 2)
                entry["positions"] = len(pos_list)
                if pos_list:
                    buys  = sum(1 for p in pos_list if p.type == mt5.ORDER_TYPE_BUY)
                    sells = len(pos_list) - buys
                    entry["pos_side"] = "buy" if buys and not sells else "sell" if sells and not buys else "mixed"
                else:
                    entry["pos_side"] = "none"
            except Exception:
                pass
            symbols_live[sym] = entry

        mt5_ok = mt5.terminal_info() is not None and mt5.account_info() is not None
        payload  = {
            **{k: v for k, v in DASHBOARD.items() if k not in ("disabled_symbols", "symbols")},
            **live,          # overwrite stale account numbers
            "symbols":      symbols_live,
            "uptime":       f"{h:02d}:{m:02d}:{s:02d}",
            "loop_delay":   CONFIG.get("LOOP_DELAY", 5),
            "mt5_connected": mt5_ok,
            "env_version":  _ENV_VERSION,
        }
        return jsonify(payload)

    @app.route("/api/console-log")
    def api_console_log():
        try:
            limit = int(request.args.get("limit", "1000"))
        except ValueError:
            limit = 1000
        limit = max(100, min(limit, 100000))
        path = os.path.abspath("bot.log")
        try:
            from collections import deque
            with open(path, encoding="utf-8", errors="replace") as f:
                lines = [clean_log_text(line.rstrip("\r\n")) for line in deque(f, maxlen=limit)]
        except FileNotFoundError:
            lines = []
        return jsonify({"path": path, "lines": lines, "count": len(lines)})

    # -- GET /api/settings --------------------------------------
    @app.route("/api/settings")
    def api_settings_get():
        env = _read_env()
        return jsonify({
            **settings_payload(CONFIG),
            "settings_schema": specs_payload(),
            "env_version": _ENV_VERSION,

            "risk_percent": 0,
            "loop_delay":   CONFIG.get("LOOP_DELAY", 5),
            "magic":        CONFIG.get("MAGIC", 20260616),
            "local_timezone": CONFIG.get("LOCAL_TIMEZONE", "Europe/Amsterdam"),
            "trading_day_reset_time": CONFIG.get("TRADING_DAY_RESET_TIME", "23:00"),
            "session_time_mode": CONFIG.get("SESSION_TIME_MODE", "local"),
            "dashboard_port": CONFIG.get("DASHBOARD_PORT", 5001),
            "mt5_login":    env.get("MT5_LOGIN", ""),
            "mt5_server":         env.get("MT5_SERVER", ""),
            "mt5_path":           env.get("MT5_PATH", ""),
            # Never return password to browser
            # Portfolio risk
            "portfolio_risk_enabled":        CONFIG.get("PORTFOLIO_RISK_ENABLED", True),
            "portfolio_max_daily_loss_pct":   CONFIG.get("PORTFOLIO_MAX_DAILY_LOSS_PCT",   100.0),
            "portfolio_max_daily_profit_pct": CONFIG.get("PORTFOLIO_MAX_DAILY_PROFIT_PCT", 30.0),
            "portfolio_max_drawdown_pct":     CONFIG.get("PORTFOLIO_MAX_DRAWDOWN_PCT",     25.0),
            "portfolio_max_open_risk_pct":    CONFIG.get("PORTFOLIO_MAX_OPEN_RISK_PCT",    25.0),
            "portfolio_max_daily_trades":     CONFIG.get("PORTFOLIO_MAX_DAILY_TRADES",     200),
            "session_london_enabled": CONFIG.get("SESSION_LONDON_ENABLED",  True),
            "session_london_start":   CONFIG.get("SESSION_LONDON_START",   13),
            "session_london_end":     CONFIG.get("SESSION_LONDON_END",     15),
            "session_newyork_enabled": CONFIG.get("SESSION_NEWYORK_ENABLED", True),
            "session_newyork_start":  CONFIG.get("SESSION_NEWYORK_START",  15),
            "session_newyork_end":    CONFIG.get("SESSION_NEWYORK_END",    21),
            "session_asia_enabled":   CONFIG.get("SESSION_ASIA_ENABLED",  True),
            "session_asia_start":     CONFIG.get("SESSION_ASIA_START",     2),
            "session_asia_end":       CONFIG.get("SESSION_ASIA_END",       4),
            "open_profit_lock_enabled":             CONFIG.get("OPEN_PROFIT_LOCK_ENABLED", True),
            "open_profit_lock_interval_secs":       CONFIG.get("OPEN_PROFIT_LOCK_INTERVAL_SECS", 300),
            "open_profit_lock_min_profit":          CONFIG.get("OPEN_PROFIT_LOCK_MIN_PROFIT", 10.0),
            "open_profit_lock_fraction":            CONFIG.get("OPEN_PROFIT_LOCK_FRACTION", 0.25),
            "open_profit_lock_min_net_gain":        CONFIG.get("OPEN_PROFIT_LOCK_MIN_NET_GAIN", 5.0),
            "open_profit_lock_fast_enabled":        CONFIG.get("OPEN_PROFIT_LOCK_FAST_ENABLED", True),
            "open_profit_lock_fast_interval_secs":  CONFIG.get("OPEN_PROFIT_LOCK_FAST_INTERVAL_SECS", 60),
            "open_profit_lock_fast_min_profit":     CONFIG.get("OPEN_PROFIT_LOCK_FAST_MIN_PROFIT", 5.0),
            "open_profit_lock_fast_fraction":       CONFIG.get("OPEN_PROFIT_LOCK_FAST_FRACTION", 0.50),
            "open_profit_lock_fast_min_net_gain":   CONFIG.get("OPEN_PROFIT_LOCK_FAST_MIN_NET_GAIN", 5.0),
            "open_pnl_basket_guard_enabled":        CONFIG.get("OPEN_PNL_BASKET_GUARD_ENABLED", False),
            "open_pnl_basket_guard_target":         CONFIG.get("OPEN_PNL_BASKET_GUARD_TARGET", 150.0),
            "open_pnl_basket_guard_cooldown_secs":  CONFIG.get("OPEN_PNL_BASKET_GUARD_COOLDOWN_SECS", 300),
        })

    # -- POST /api/settings -------------------------------------
    @app.route("/api/settings", methods=["POST"])
    def api_settings_post():
        body = request.get_json(force=True)
        try:
            config_before_save = dict(CONFIG)
            current_env = _read_env()
            env_data = {}
            if "loop_delay" in body:
                env_data["LOOP_DELAY"] = str(int(body["loop_delay"]))
            if "magic" in body:
                env_data["MAGIC"] = str(int(body["magic"]))
            if body.get("mt5_login"):
                env_data["MT5_LOGIN"] = str(body["mt5_login"]).strip()
            if body.get("mt5_password"):
                env_data["MT5_PASSWORD"] = str(body["mt5_password"])
            if body.get("mt5_server"):
                env_data["MT5_SERVER"] = str(body["mt5_server"]).strip()
            if body.get("mt5_path"):
                env_data["MT5_PATH"] = str(body["mt5_path"]).strip()

            mt5_credentials = {
                "MT5_LOGIN": int(env_data.get("MT5_LOGIN", current_env.get("MT5_LOGIN", CONFIG.get("MT5_LOGIN", 0)))),
                "MT5_PASSWORD": env_data.get("MT5_PASSWORD", current_env.get("MT5_PASSWORD", CONFIG.get("MT5_PASSWORD", ""))),
                "MT5_SERVER": env_data.get("MT5_SERVER", current_env.get("MT5_SERVER", CONFIG.get("MT5_SERVER", ""))),
                "MT5_PATH": env_data.get("MT5_PATH", current_env.get("MT5_PATH", CONFIG.get("MT5_PATH", ""))),
            }
            mt5_changed = any(
                str(mt5_credentials[key]) != str(CONFIG.get(key, ""))
                for key in ("MT5_LOGIN", "MT5_PASSWORD", "MT5_SERVER", "MT5_PATH")
            )
            reconnect_info = {}

            # -- Live-reload helper --------------------------------
            changed = []
            schema_env, schema_changed = apply_settings_payload(CONFIG, body)
            env_data.update(schema_env)
            changed.extend(schema_changed)

            if "trading_day_reset_time" in body:
                parts = str(body["trading_day_reset_time"]).split(":", 1)
                if len(parts) != 2 or not 0 <= int(parts[0]) <= 23 or not 0 <= int(parts[1]) <= 59:
                    raise ValueError("Trading day reset time must be HH:MM")
            if "dashboard_port" in body and not 1024 <= int(body["dashboard_port"]) <= 65535:
                raise ValueError("Dashboard Port must be between 1024 and 65535")

            def _set(cfg_key, body_key, cast=str, env_key=None):
                """Write to env_data AND update CONFIG in-memory so the
                trading loop picks up the new value without a restart."""
                if body_key not in body:
                    return
                val = cast(body[body_key])
                old_val = CONFIG.get(cfg_key)
                env_data[env_key or cfg_key] = str(val)
                CONFIG[cfg_key] = val
                if str(old_val) != str(val):
                    changed.append(f"{cfg_key}: {old_val} -> {val}")

            # Trading core (symbol-managed params not here - they live in symbol_overrides)
            _set("LOOP_DELAY",  "loop_delay",  int)
            _set("MAGIC", "magic", int)
            _set("LOCAL_TIMEZONE", "local_timezone", str)
            _set("TRADING_DAY_RESET_TIME", "trading_day_reset_time", str)
            _set("SESSION_TIME_MODE", "session_time_mode", str)
            _set("DASHBOARD_PORT", "dashboard_port", int)
            # Portfolio risk
            _set("PORTFOLIO_RISK_ENABLED",        "portfolio_risk_enabled",        lambda v: v if isinstance(v, bool) else str(v).lower()=="true")
            _set("PORTFOLIO_MAX_DAILY_LOSS_PCT",  "portfolio_max_daily_loss_pct",  float)
            _set("PORTFOLIO_MAX_DAILY_PROFIT_PCT","portfolio_max_daily_profit_pct",float)
            _set("PORTFOLIO_MAX_DRAWDOWN_PCT",    "portfolio_max_drawdown_pct",    float)
            _set("PORTFOLIO_MAX_OPEN_RISK_PCT",   "portfolio_max_open_risk_pct",   float)
            _set("PORTFOLIO_MAX_DAILY_TRADES",    "portfolio_max_daily_trades",    int)
            # Sessions
            _set("SESSION_LONDON_ENABLED",  "session_london_enabled",  lambda v: v if isinstance(v, bool) else str(v).lower()=="true")
            _set("SESSION_LONDON_START",    "session_london_start",    int)
            _set("SESSION_LONDON_END",      "session_london_end",      int)
            _set("SESSION_NEWYORK_ENABLED", "session_newyork_enabled", lambda v: v if isinstance(v, bool) else str(v).lower()=="true")
            _set("SESSION_NEWYORK_START",   "session_newyork_start",   int)
            _set("SESSION_NEWYORK_END",     "session_newyork_end",     int)
            _set("SESSION_ASIA_ENABLED",    "session_asia_enabled",    lambda v: v if isinstance(v, bool) else str(v).lower()=="true")
            _set("SESSION_ASIA_START",      "session_asia_start",      int)
            _set("SESSION_ASIA_END",        "session_asia_end",        int)

            # -- Per-symbol spread overrides -----------------------
            # Each override is stored as its own SPREAD_<SYMBOL> key in .env.

            _set("OPEN_PROFIT_LOCK_ENABLED",            "open_profit_lock_enabled",            bool)
            _set("OPEN_PROFIT_LOCK_INTERVAL_SECS",      "open_profit_lock_interval_secs",      int)
            _set("OPEN_PROFIT_LOCK_MIN_PROFIT",         "open_profit_lock_min_profit",         float)
            _set("OPEN_PROFIT_LOCK_FRACTION",           "open_profit_lock_fraction",           float)
            _set("OPEN_PROFIT_LOCK_MIN_NET_GAIN",       "open_profit_lock_min_net_gain",       float)
            _set("OPEN_PROFIT_LOCK_FAST_ENABLED",       "open_profit_lock_fast_enabled",       bool)
            _set("OPEN_PROFIT_LOCK_FAST_INTERVAL_SECS", "open_profit_lock_fast_interval_secs", int)
            _set("OPEN_PROFIT_LOCK_FAST_MIN_PROFIT",    "open_profit_lock_fast_min_profit",    float)
            _set("OPEN_PROFIT_LOCK_FAST_FRACTION",      "open_profit_lock_fast_fraction",      float)
            _set("OPEN_PROFIT_LOCK_FAST_MIN_NET_GAIN",  "open_profit_lock_fast_min_net_gain",  float)
            _set("OPEN_PNL_BASKET_GUARD_ENABLED",       "open_pnl_basket_guard_enabled",       bool)
            _set("OPEN_PNL_BASKET_GUARD_TARGET",        "open_pnl_basket_guard_target",        float)
            _set("OPEN_PNL_BASKET_GUARD_COOLDOWN_SECS", "open_pnl_basket_guard_cooldown_secs", int)

            if mt5_changed and os.path.exists(".env"):
                import sys
                if getattr(sys, "frozen", False):
                    import __main__ as _main
                else:
                    import main as _main
                ok, error, reconnect_info = _main.reconnect_mt5(mt5_credentials)
                if not ok:
                    CONFIG.clear()
                    CONFIG.update(config_before_save)
                    return jsonify({
                        "ok": False,
                        "error": f"MT5 account switch failed: {error}",
                    }), 400
            elif mt5_changed:
                CONFIG.update(mt5_credentials)

            _write_env(env_data)

            if changed:
                log("[Settings] Live changes applied:")
                for c in changed:
                    log(f"  {c}")
                with DASHBOARD_LOCK:
                    for c in changed:
                        DASHBOARD["log"].insert(0, {
                            "time": __import__("time").strftime("%H:%M:%S"),
                            "msg":  f"[Settings] {c}",
                        })
                    if len(DASHBOARD["log"]) > 200:
                        DASHBOARD["log"] = DASHBOARD["log"][:200]
            return jsonify({
                "ok": True,
                "changed": changed,
                "mt5_reconnected": bool(reconnect_info),
                "mt5_account": reconnect_info,
            })
        except ValueError as e:
            return jsonify({"ok": False, "error": str(e)}), 400
        except Exception as e:
            return jsonify({"ok": False, "error": str(e)}), 500

    # -- POST /api/risk_halt -----------------------------------
    @app.route("/api/risk_halt", methods=["POST"])
    def api_risk_halt():
        """
        Manually override the portfolio risk halt.
        POST {"enabled": true}  -> force-halt trading
        POST {"enabled": false} -> clear the halt so the loop resumes
        """
        body    = request.get_json(force=True)
        enabled = bool(body.get("enabled", True))
        with DASHBOARD_LOCK:
            DASHBOARD["risk_halt"]        = enabled
            DASHBOARD["risk_halt_reason"] = "Manual override" if enabled else ""
        return jsonify({"ok": True, "risk_halt": enabled})

    # -- POST /api/toggle ---------------------------------------
    @app.route("/api/toggle", methods=["POST"])
    def api_toggle():
        body   = request.get_json(force=True)
        symbol = body.get("symbol", "").upper()
        active = bool(body.get("active", True))
        if not symbol:
            return jsonify({"ok": False, "error": "missing symbol"}), 400
        with DASHBOARD_LOCK:
            if active:
                DASHBOARD["disabled_symbols"].discard(symbol)
            else:
                DASHBOARD["disabled_symbols"].add(symbol)
        return jsonify({"ok": True, "symbol": symbol, "active": active})

    # -- POST /api/trade ----------------------------------------
    @app.route("/api/trade", methods=["POST"])
    def api_trade():
        from execution_engine import ExecutionEngine
        from risk_engine import RiskEngine

        body      = request.get_json(force=True)
        symbol    = body.get("symbol", "").upper()
        direction = body.get("direction", "").upper()

        if symbol not in DASHBOARD["symbols"]:
            return jsonify({"ok": False, "error": "symbol not in cache"}), 400
        if direction not in ("BUY", "SELL"):
            return jsonify({"ok": False, "error": "direction must be BUY or SELL"}), 400

        try:
            tick = mt5.symbol_info_tick(symbol)
            if tick is None:
                return jsonify({"ok": False, "error": "no tick"}), 500

            sym_data    = DASHBOARD["symbols"][symbol]
            params      = trade_params(CONFIG, symbol)
            spread_pts  = sym_data.get("spread") or params["spread"]
            info        = mt5.symbol_info(symbol)
            point       = info.point if info else 0.00001
            atr_fallback = spread_pts * point * 3

            risk = RiskEngine(CONFIG)
            lot  = risk.lot_size(symbol, atr_fallback)
            order_type = mt5.ORDER_TYPE_BUY if direction == "BUY" else mt5.ORDER_TYPE_SELL
            price = tick.ask if direction == "BUY" else tick.bid

            signal = {
                "strategy": "Manual",
                "type":     order_type,
                "lot":      lot,
                "sl":  price - atr_fallback * params["atr_mult"] if direction == "BUY" else price + atr_fallback * params["atr_mult"],
                "tp":  price + atr_fallback * params["atr_mult"] * params["rr"] if direction == "BUY" else price - atr_fallback * params["atr_mult"] * params["rr"],
                "atr": atr_fallback,
            }

            from mt5_client import MT5Client
            mt5c = MT5Client(CONFIG)
            eng  = ExecutionEngine(mt5c, CONFIG)
            eng.locks = {}
            ok, val = eng.execute(symbol, signal, max_pos=params["max_pos"])

            if not ok:
                return jsonify({"ok": False, "error": val}), 200

            return jsonify({"ok": True, "symbol": symbol, "direction": direction, "lot": val})

        except Exception as e:
            return jsonify({"ok": False, "error": str(e)}), 500

    # -- GET /api/candles/<symbol> ------------------------------
    @app.route("/api/candles/<symbol>")
    def api_candles(symbol):
        TF_MAP = {
            "M1":  mt5.TIMEFRAME_M1,  "M5":  mt5.TIMEFRAME_M5,
            "M15": mt5.TIMEFRAME_M15, "M30": mt5.TIMEFRAME_M30,
            "H1":  mt5.TIMEFRAME_H1,  "H4":  mt5.TIMEFRAME_H4,
        }
        tf_str = request.args.get("tf", "M1").upper()
        tf     = TF_MAP.get(tf_str, mt5.TIMEFRAME_M1)
        rates  = mt5.copy_rates_from_pos(symbol.upper(), tf, 0, 100)
        if rates is None:
            return jsonify([])
        out = [{"t": int(r["time"]), "o": float(r["open"]),
                "h": float(r["high"]), "l": float(r["low"]),
                "c": float(r["close"])} for r in rates]
        return jsonify(out)

    # -- POST /api/close/<symbol> -------------------------------
    @app.route("/api/close/<symbol>", methods=["POST"])
    def api_close_symbol(symbol):
        symbol = symbol.upper()
        try:
            deviation = int(CONFIG.get("MANUAL_CLOSE_DEVIATION_POINTS", 20))
            positions = mt5.positions_get(symbol=symbol)
            if not positions:
                return jsonify({"ok": True, "closed": 0})
            closed = 0
            for pos in positions:
                tick = mt5.symbol_info_tick(symbol)
                if tick is None:
                    continue
                close_type  = mt5.ORDER_TYPE_SELL if pos.type == mt5.ORDER_TYPE_BUY else mt5.ORDER_TYPE_BUY
                close_price = tick.bid             if pos.type == mt5.ORDER_TYPE_BUY else tick.ask
                req = {
                    "action":       mt5.TRADE_ACTION_DEAL,
                    "symbol":       symbol,
                    "volume":       pos.volume,
                    "type":         close_type,
                    "position":     pos.ticket,
                    "price":        close_price,
                    "deviation":    deviation,
                    "magic":        CONFIG.get("MAGIC", 0),
                    "comment":      "NEXTGEN:ManualClose",
                    "type_time":    mt5.ORDER_TIME_GTC,
                    "type_filling": mt5.ORDER_FILLING_IOC,
                }
                result = mt5.order_send(req)
                if result and result.retcode == mt5.TRADE_RETCODE_DONE:
                    record_event(pos.ticket, "manual_close", price=close_price)
                    closed += 1
            return jsonify({"ok": True, "closed": closed})
        except Exception as e:
            return jsonify({"ok": False, "error": str(e)}), 500

    # -- POST /api/close_position/<ticket> ----------------------
    @app.route("/api/close_position/<int:ticket>", methods=["POST"])
    def api_close_position(ticket):
        """Close one complete MT5 position by ticket."""
        try:
            deviation = int(CONFIG.get("MANUAL_CLOSE_DEVIATION_POINTS", 20))
            positions = mt5.positions_get(ticket=ticket) or []
            if not positions:
                return jsonify({"ok": False, "error": f"Position #{ticket} was not found"}), 404

            pos = positions[0]
            tick = mt5.symbol_info_tick(pos.symbol)
            if tick is None:
                return jsonify({"ok": False, "error": f"No live price available for {pos.symbol}"}), 503

            close_type = mt5.ORDER_TYPE_SELL if pos.type == mt5.ORDER_TYPE_BUY else mt5.ORDER_TYPE_BUY
            close_price = tick.bid if pos.type == mt5.ORDER_TYPE_BUY else tick.ask
            req = {
                "action":       mt5.TRADE_ACTION_DEAL,
                "symbol":       pos.symbol,
                "volume":       pos.volume,
                "type":         close_type,
                "position":     pos.ticket,
                "price":        close_price,
                "deviation":    deviation,
                "magic":        CONFIG.get("MAGIC", 0),
                "comment":      "NEXTGEN:ManualClose",
                "type_time":    mt5.ORDER_TIME_GTC,
                "type_filling": mt5.ORDER_FILLING_IOC,
            }
            result = mt5.order_send(req)
            if not result:
                return jsonify({"ok": False, "error": "MT5 returned no order result"}), 502
            if result.retcode != mt5.TRADE_RETCODE_DONE:
                detail = getattr(result, "comment", "") or f"MT5 retcode {result.retcode}"
                return jsonify({"ok": False, "error": detail, "retcode": result.retcode}), 409

            record_event(pos.ticket, "manual_close", price=close_price)
            return jsonify({"ok": True, "ticket": pos.ticket, "symbol": pos.symbol})
        except Exception as e:
            return jsonify({"ok": False, "error": str(e)}), 500

    # -- POST /api/close_all ------------------------------------
    @app.route("/api/close_all", methods=["POST"])
    def api_close_all():
        try:
            deviation = int(CONFIG.get("MANUAL_CLOSE_DEVIATION_POINTS", 20))
            positions = mt5.positions_get()
            if not positions:
                return jsonify({"ok": True, "closed": 0})
            closed = 0
            for pos in positions:
                tick = mt5.symbol_info_tick(pos.symbol)
                if tick is None:
                    continue
                close_type  = mt5.ORDER_TYPE_SELL if pos.type == mt5.ORDER_TYPE_BUY else mt5.ORDER_TYPE_BUY
                close_price = tick.bid             if pos.type == mt5.ORDER_TYPE_BUY else tick.ask
                req = {
                    "action":       mt5.TRADE_ACTION_DEAL,
                    "symbol":       pos.symbol,
                    "volume":       pos.volume,
                    "type":         close_type,
                    "position":     pos.ticket,
                    "price":        close_price,
                    "deviation":    deviation,
                    "magic":        CONFIG.get("MAGIC", 0),
                    "comment":      "NEXTGEN:EmptyBasket",
                    "type_time":    mt5.ORDER_TIME_GTC,
                    "type_filling": mt5.ORDER_FILLING_IOC,
                }
                result = mt5.order_send(req)
                if result and result.retcode == mt5.TRADE_RETCODE_DONE:
                    record_event(pos.ticket, "empty_basket", price=close_price)
                    closed += 1
            return jsonify({"ok": True, "closed": closed})
        except Exception as e:
            return jsonify({"ok": False, "error": str(e)}), 500

    # -- GET /api/symbol_overrides ----------------------------------
    def _is_symbol_artifact(symbol):
        upper = str(symbol).strip().upper()
        return upper.endswith("_AI_MIN") or upper.endswith("_AI_MAX")

    @app.route("/api/symbol_overrides")
    def api_symbol_overrides_get():
        env     = _read_env()
        symbols = [s for s in CONFIG.get("SYMBOLS", []) if not _is_symbol_artifact(s)]
        _FIELDS = SYMBOL_FIELDS

        # Also discover any extra symbols saved via the manager
        # (symbols not in CONFIG["SYMBOLS"] but with SYM_*_* keys in .env)
        extra_keys = {k for k in env if k.startswith("SYM_")}
        for ek in extra_keys:
            parsed = split_symbol_env_key(ek)
            if not parsed:
                continue
            sym_key, _field = parsed
            sym = sym_key
            for known in CONFIG.get("SYMBOLS", []):
                if known == sym_key or known.replace("-", "_") == sym_key:
                    sym = known
                    break
            if _is_symbol_artifact(sym):
                continue
            # Deduplicate: skip if a hyphen-variant is already in the list
            if sym not in symbols and sym.replace("-", "_") not in [s.replace("-", "_") for s in symbols]:
                symbols.append(sym)

        out = {}
        for sym in symbols:
            row = {}
            for f in _FIELDS:
                env_key = next((key for key in symbol_env_keys(sym, f) if key in env), None)
                if env_key:
                    if f in TEXT_SYMBOL_FIELDS:
                        row[f] = env[env_key]
                    else:
                        try:
                            row[f] = float(env[env_key])
                        except ValueError:
                            pass
            out[sym] = row
        return jsonify(out)

    # -- POST /api/symbol_overrides ---------------------------------
    @app.route("/api/symbol_overrides", methods=["POST"])
    def api_symbol_overrides_post():
        payload = request.get_json(force=True)
        if "overrides" in payload:
            body = payload.get("overrides") or {}
            requested_symbols = payload.get("symbols") or []
            deleted_symbols = {
                str(symbol).strip().upper()
                for symbol in (payload.get("deleted") or [])
                if str(symbol).strip()
            }
        else:
            body = payload
            requested_symbols = []
            deleted_symbols = set()

        symbols = CONFIG.get("SYMBOLS", [])
        _FIELDS = SYMBOL_FIELDS
        env_data = {}

        if requested_symbols:
            active_symbols = dedupe_symbol_names(
                symbol for symbol in requested_symbols
                if str(symbol).strip().upper() not in deleted_symbols and not _is_symbol_artifact(symbol)
            )
            env_data["SYMBOLS"] = ",".join(active_symbols)
        else:
            active_symbols = [s for s in symbols if not _is_symbol_artifact(s)]

        # Accept any symbol from the body while preserving its exact broker name.
        all_syms = dedupe_symbol_names(
            list(active_symbols)
            + [symbol for symbol in body.keys() if not _is_symbol_artifact(symbol)]
            + [symbol for symbol in deleted_symbols if not _is_symbol_artifact(symbol)]
        )
        for sym in all_syms:
            # Accept body data under either form (hyphen or underscore)
            sym_under = sym.replace("-","_")
            if sym not in body and sym_under not in body:
                continue
            row_src = sym if sym in body else sym_under
            row = body[row_src]
            for f in _FIELDS:
                env_key = symbol_env_key(sym, f)
                legacy_key = legacy_symbol_env_key(sym, f)
                val     = row.get(f)
                if val is None or val == "":
                    env_data[env_key] = None
                elif f in TEXT_SYMBOL_FIELDS:
                    env_data[env_key] = str(val).strip()
                else:
                    try:
                        env_data[env_key] = str(float(val))
                    except (ValueError, TypeError):
                        pass
                if legacy_key != env_key:
                    env_data[legacy_key] = None

        _write_env(env_data)

        if requested_symbols:
            CONFIG["SYMBOLS"] = active_symbols

        if "SYMBOL_OVERRIDES" not in CONFIG:
            CONFIG["SYMBOL_OVERRIDES"] = {}
        for sym in all_syms:
            sym_under = sym.replace("-","_")
            if sym not in body and sym_under not in body:
                continue
            row_src2 = sym if sym in body else sym_under
            row = body[row_src2]
            # Store under original form (e.g. CL-OIL) so strategy lookup works
            CONFIG["SYMBOL_OVERRIDES"][sym] = {}
            for f in _FIELDS:
                if row.get(f) in (None, ""):
                    continue
                CONFIG["SYMBOL_OVERRIDES"][sym][f] = (
                    str(row[f]).strip() if f in TEXT_SYMBOL_FIELDS else float(row[f])
                )
            # Remove stale underscore variant if present
            if sym != sym_under and sym_under in CONFIG["SYMBOL_OVERRIDES"]:
                del CONFIG["SYMBOL_OVERRIDES"][sym_under]

        for deleted in deleted_symbols:
            deleted_identity = deleted.replace("-", "_")
            for configured in list(CONFIG["SYMBOL_OVERRIDES"]):
                if configured.replace("-", "_") == deleted_identity:
                    del CONFIG["SYMBOL_OVERRIDES"][configured]

        return jsonify({"ok": True, "symbols": active_symbols})

    # -- GET /api/pnl_week -----------------------------------------
    # Returns closed P&L summed per configured trading day for the last 7 days
    # (oldest to newest), so the dashboard chart matches Today P&L.
    @app.route("/api/pnl_week")
    def api_pnl_week():
        try:
            import datetime as _dt
            _sync_broker_time_offset()
            now_utc = _dt.datetime.now(_dt.timezone.utc)
            labels = trading_day_labels(CONFIG, now_utc, 7)
            labels_set = set(labels)
            current_label = trading_day_label(CONFIG, now_utc)

            date_from = (now_utc - _dt.timedelta(days=10)).replace(tzinfo=None)
            date_to = (now_utc + _dt.timedelta(days=2)).replace(tzinfo=None)
            all_deals = mt5.history_deals_get(date_from, date_to) or []

            by_day: dict = {}
            pos_map = {}
            for deal in all_deals:
                if not getattr(deal, "position_id", 0):
                    continue
                pos_map.setdefault(deal.position_id, []).append(deal)
            for deals in pos_map.values():
                if not _position_matches_current_magic(deals):
                    continue
                for cd in deals:
                    if cd.entry not in (1, 2):
                        continue
                    key = trading_day_label_for_timestamp(cd.time, CONFIG)
                    if key not in labels_set:
                        continue
                    by_day[key] = round(by_day.get(key, 0.0) + cd.profit, 2)

            rows = []
            for day in labels:
                rows.append({
                    "date": day,
                    "pnl": round(by_day.get(day, 0.0), 2),
                    "is_today": day == current_label,
                })

            return jsonify({"days": rows})
        except Exception as e:
            return jsonify({"days": [], "error": str(e)})

        # -- GET /api/trades_panel ----------------------------------
    # Returns open positions + today's closed deal history so the
    # Trades Panel modal can display a live, unified view matching
    # the screenshot the user sent (ticket, symbol, dir, lot,
    # open price, close price, open/close time, duration, P&L).
    @app.route("/api/trades_panel")
    def api_trades_panel():
        try:
            import datetime as _dt
            _sync_broker_time_offset()

            # -- Open positions -----------------------------------
            open_rows = []
            positions = mt5.positions_get() or []
            for p in positions:
                if int(getattr(p, "magic", 0) or 0) != _current_magic():
                    continue
                tick = mt5.symbol_info_tick(p.symbol)
                close_price = None
                if tick:
                    close_price = round(tick.bid if p.type == mt5.ORDER_TYPE_BUY else tick.ask, 5)
                open_time_str = format_local_timestamp(p.time, CONFIG)
                elapsed_s = int(_dt.datetime.now(_dt.timezone.utc).timestamp()) - p.time
                h, r = divmod(elapsed_s, 3600); m, s = divmod(r, 60)
                duration = f"{h}h {m}m" if h else f"{m}m {s}s"
                open_rows.append({
                    "ticket":      p.ticket,
                    "symbol":      p.symbol,
                    "dir":         "BUY" if p.type == mt5.ORDER_TYPE_BUY else "SELL",
                    "lot":         p.volume,
                    "open_price":  round(p.price_open, 5),
                    "close_price": close_price,
                    "open_time":   open_time_str,
                    "close_time":  None,
                    "duration":    duration,
                    "comment":     p.comment or "",
                    "pnl":         round(p.profit, 2),
                    "status":      "open",
                })

            # -- Today's closed deals -----------------------------
            today_str = None
            date_from, date_to = history_query_window(CONFIG)
            all_deals = mt5.history_deals_get(date_from, date_to) or []

            # Group by position_id; pair entry deal with close deal(s)
            pos_map = {}
            for d in all_deals:
                pos_map.setdefault(d.position_id, []).append(d)

            closed_rows = []
            for pid, deals in pos_map.items():
                if not _position_matches_current_magic(deals):
                    continue
                deals_sorted = sorted(deals, key=lambda x: x.time)
                entry_deal = next((d for d in deals_sorted if d.entry == 0), None)
                close_deals = [d for d in deals_sorted if d.entry in (1, 2)]
                for cd in close_deals:
                    cd_date = _dt.datetime.fromtimestamp(
                        cd.time, tz=_dt.timezone.utc
                    ).strftime("%Y-%m-%d")
                    if not timestamp_in_trading_day(cd.time, CONFIG):
                        continue
                    open_price  = round(entry_deal.price, 5) if entry_deal else None
                    close_price = round(cd.price, 5)
                    open_time_str = format_local_timestamp(entry_deal.time, CONFIG) if entry_deal else "-"
                    close_time_str = format_local_timestamp(cd.time, CONFIG)
                    if entry_deal:
                        elapsed_s = cd.time - entry_deal.time
                        h, r = divmod(elapsed_s, 3600); m, s = divmod(r, 60)
                        duration = f"{h}h {m}m" if h else f"{m}m {s}s"
                    else:
                        duration = "-"
                    dir_str = "BUY" if cd.type == mt5.ORDER_TYPE_BUY else "SELL"
                    closed_rows.append({
                        "ticket":      cd.position_id,
                        "symbol":      cd.symbol,
                        "dir":         dir_str,
                        "lot":         cd.volume,
                        "open_price":  open_price,
                        "close_price": close_price,
                        "open_time":   open_time_str,
                        "close_time":  close_time_str,
                        "duration":    duration,
                        "comment":     cd.comment or "",
                        "pnl":         round(cd.profit, 2),
                        "status":      "closed",
                    })

            closed_rows.sort(key=lambda x: x["close_time"] or "", reverse=True)

            # -- Summary stats ------------------------------------
            all_rows = open_rows + closed_rows
            total_pnl = round(sum(r["pnl"] for r in all_rows), 2)
            wins  = [r for r in closed_rows if r["pnl"] > 0]
            losses = [r for r in closed_rows if r["pnl"] < 0]
            win_rate = round(len(wins) / len(closed_rows) * 100) if closed_rows else 0
            avg_win  = round(sum(r["pnl"] for r in wins)   / len(wins),   2) if wins   else 0
            avg_loss = round(sum(r["pnl"] for r in losses) / len(losses), 2) if losses else 0

            return jsonify({
                "open":   open_rows,
                "closed": closed_rows,
                "stats": {
                    "total_trades": len(closed_rows),
                    "open_count":   len(open_rows),
                    "total_pnl":    total_pnl,
                    "win_rate":     win_rate,
                    "wins":         len(wins),
                    "losses":       len(losses),
                    "avg_win":      avg_win,
                    "avg_loss":     avg_loss,
                },
            })
        except Exception as e:
            return jsonify({"error": str(e)}), 500

    # -- GET /api/trades/open ----------------------------------
    @app.route("/api/trades/open")
    def api_trades_open():
        """Return all currently open positions."""
        try:
            positions = mt5.positions_get() or []
            trades = []
            for p in positions:
                if int(getattr(p, "magic", 0) or 0) != _current_magic():
                    continue
                tick = mt5.symbol_info_tick(p.symbol)
                current = None
                if tick:
                    current = round(tick.bid if p.type == mt5.ORDER_TYPE_BUY else tick.ask, 6)
                trades.append({
                    "ticket":        p.ticket,
                    "symbol":        p.symbol,
                    "type":          p.type,
                    "volume":        p.volume,
                    "price_open":    p.price_open,
                    "price_current": current,
                    "sl":            p.sl,
                    "tp":            p.tp,
                    "profit":        round(p.profit, 2),
                    "time":          p.time,
                    "comment":       p.comment or "",
                })
            trades.sort(key=lambda x: x["time"], reverse=True)
            return jsonify({"ok": True, "trades": trades, "count": len(trades)})
        except Exception as e:
            return jsonify({"error": str(e)}), 500

    # -- GET /api/trades/history -------------------------------
    @app.route("/api/trades/history")
    def api_trades_history():
        """Return closed positions from MT5 deal history, grouped by position_id."""
        try:
            import datetime as _dt
            _sync_broker_time_offset()
            date_from = _dt.datetime(2000, 1, 1)
            date_to   = _dt.datetime.now(_dt.timezone.utc) + _dt.timedelta(days=1)
            all_deals = mt5.history_deals_get(date_from, date_to) or []
            # Only entry (0) and close (1) deals; skip balance/correction ops
            relevant = [d for d in all_deals if d.entry in (0, 1)]
            # Group by position_id
            pos_map = {}
            for d in relevant:
                pos_map.setdefault(d.position_id, []).append(d)
            trades = []
            for pid, deals in pos_map.items():
                if not _position_matches_current_magic(deals):
                    continue
                deals_s    = sorted(deals, key=lambda x: x.time)
                entry_deal = next((d for d in deals_s if d.entry == 0), None)
                close_deals = [d for d in deals_s if d.entry == 1]
                if not close_deals:
                    continue  # still open - no close deal yet
                close_deal = close_deals[-1]
                pnl = round(sum(d.profit for d in deals_s), 2)
                trades.append({
                    "ticket":      pid,
                    "symbol":      (entry_deal or close_deal).symbol,
                    "type":        entry_deal.type if entry_deal else close_deal.type,
                    "volume":      entry_deal.volume if entry_deal else close_deal.volume,
                    "price_open":  round(entry_deal.price, 6) if entry_deal else None,
                    "price_close": round(close_deal.price, 6),
                    "time":        entry_deal.time if entry_deal else close_deal.time,
                    "time_close":  close_deal.time,
                    "trading_day": trading_day_label_for_timestamp(close_deal.time, CONFIG),
                    "profit":      pnl,
                    "comment":     (entry_deal or close_deal).comment or "",
                })
            trades.sort(key=lambda x: x["time_close"], reverse=True)
            return jsonify({"ok": True, "trades": trades[:2000], "count": len(trades)})
        except Exception as e:
            return jsonify({"error": str(e)}), 500

    @app.route("/api/statistics")
    def api_statistics():
        """Aggregate closed MT5 positions into tweak-oriented performance statistics."""
        try:
            import datetime as _dt
            _sync_broker_time_offset()

            days_raw = request.args.get("days", "30").lower()
            rolling_24h = days_raw in {"24h", "24", "1d"}
            days = None if days_raw == "all" or rolling_24h else max(1, min(int(days_raw), 3650))
            now = _dt.datetime.now(_dt.timezone.utc)
            date_from = _dt.datetime(2000, 1, 1, tzinfo=_dt.timezone.utc)
            period_start = now - _dt.timedelta(hours=24) if rolling_24h else None
            period_labels = set(trading_day_labels(CONFIG, now, days)) if days is not None and not rolling_24h else None
            date_to = now + _dt.timedelta(days=1)
            all_deals = mt5.history_deals_get(date_from, date_to) or []
            snapshot_records = load_trade_snapshots()
            excursion_records = load_trade_excursions()

            positions = {}
            for deal in all_deals:
                if deal.entry not in (0, 1, 2) or not getattr(deal, "position_id", 0):
                    continue
                positions.setdefault(deal.position_id, []).append(deal)

            def _session(hour):
                active = []
                for name, prefix in (
                    ("London", "SESSION_LONDON"),
                    ("New York", "SESSION_NEWYORK"),
                    ("Asia", "SESSION_ASIA"),
                ):
                    if not CONFIG.get(f"{prefix}_ENABLED", False):
                        continue
                    start = int(CONFIG.get(f"{prefix}_START", 0))
                    end = int(CONFIG.get(f"{prefix}_END", 0))
                    inside = hour_in_range(hour, start, end)
                    if inside:
                        active.append(name)
                return " + ".join(active) if active else "Outside sessions"

            def _exit_reason(close, excursion):
                comment = (getattr(close, "comment", "") or "").upper()
                if "MANUALCLOSE" in comment:
                    return "Manual close"
                if "EMPTYBASKET" in comment:
                    return "Close all"
                if "PNLGUARD" in comment:
                    return "P&L Guard"
                if "PROFITLOCK" in comment:
                    return "Open Profit Lock"
                if "PROFITGUARD" in comment:
                    return "Profit Protection"
                if any(label in comment for label in ("TP1", "TP2", "TP3")):
                    return "Partial TP"
                reason = getattr(close, "reason", None)
                if reason == getattr(mt5, "DEAL_REASON_SL", object()):
                    return "Trailing SL" if (excursion or {}).get("trail_updates", 0) else "Stop loss"
                if reason == getattr(mt5, "DEAL_REASON_TP", object()):
                    return "Take profit"
                last_event = (excursion or {}).get("last_event", "")
                return {
                    "manual_close": "Manual close",
                    "empty_basket": "Close all",
                    "pnl_guard": "P&L Guard",
                    "open_profit_lock": "Open Profit Lock",
                    "profit_guard": "Profit Protection",
                }.get(last_event, "Other")

            trades = []
            for position_id, deals in positions.items():
                if not _position_matches_current_magic(deals):
                    continue
                ordered = sorted(deals, key=lambda item: item.time)
                entry = next((item for item in ordered if item.entry == 0), None)
                closes = [item for item in ordered if item.entry in (1, 2)]
                if not entry or not closes:
                    continue
                close = closes[-1]
                snapshot = find_trade_snapshot(position_id, entry, snapshot_records)
                entry_stats_time = entry.time
                entry_stats_time_is_system = False
                if snapshot and isinstance(snapshot.get("recorded_at"), (int, float)):
                    entry_stats_time = snapshot["recorded_at"]
                    entry_stats_time_is_system = True
                if entry_stats_time_is_system:
                    opened = system_local_datetime_from_timestamp(entry_stats_time, CONFIG)
                    if str(CONFIG.get("SESSION_TIME_MODE", "local") or "local").lower() == "utc":
                        session_hour = _dt.datetime.fromtimestamp(entry_stats_time, tz=_dt.timezone.utc).hour
                    else:
                        session_hour = opened.hour
                else:
                    opened = local_datetime_from_timestamp(entry_stats_time, CONFIG)
                    session_hour = session_hour_from_timestamp(entry_stats_time, CONFIG)
                snapshot_context = snapshot.get("context", {}) if isinstance(snapshot, dict) else {}
                stored_session = snapshot_context.get("entry_session") if isinstance(snapshot_context, dict) else None
                stored_hour = snapshot_context.get("entry_hour") if isinstance(snapshot_context, dict) else None
                stored_weekday = snapshot_context.get("entry_weekday") if isinstance(snapshot_context, dict) else None
                if isinstance(stored_hour, (int, float)):
                    session_hour = int(stored_hour) % 24
                session_label = str(stored_session) if stored_session else _session(session_hour)
                weekday_label = str(stored_weekday) if stored_weekday else opened.strftime("%a")
                close_day_label = trading_day_label_for_timestamp(close.time, CONFIG)
                closed = local_datetime_from_timestamp(close.time, CONFIG)
                closed_utc = closed.astimezone(_dt.timezone.utc)
                if period_start is not None and closed_utc < period_start:
                    continue
                if period_labels is not None and close_day_label not in period_labels:
                    continue
                net = sum(
                    float(getattr(item, "profit", 0.0) or 0.0)
                    + float(getattr(item, "commission", 0.0) or 0.0)
                    + float(getattr(item, "swap", 0.0) or 0.0)
                    + float(getattr(item, "fee", 0.0) or 0.0)
                    for item in ordered
                )
                excursion = find_trade_excursion(position_id, excursion_records)
                if not excursion or "mfe_distance" not in excursion:
                    excursion = None
                close_distance = (
                    float(close.price) - float(entry.price)
                    if entry.type == mt5.ORDER_TYPE_BUY
                    else float(entry.price) - float(close.price)
                )
                mfe_distance = float((excursion or {}).get("mfe_distance", 0) or 0)
                mae_distance = float((excursion or {}).get("mae_distance", 0) or 0)
                initial_atr = float((excursion or {}).get("initial_atr", 0) or 0)
                giveback_distance = max(0.0, mfe_distance - close_distance)
                capture_pct = (
                    max(0.0, min(100.0, close_distance / mfe_distance * 100))
                    if mfe_distance > 0 else None
                )
                peak_profit = float((excursion or {}).get("peak_profit", 0) or 0)
                trades.append({
                    "ticket": position_id,
                    "symbol": entry.symbol,
                    "strategy": _normalize_strategy_comment(getattr(entry, "comment", "")),
                    "session": session_label,
                    "hour": session_hour,
                    "weekday": weekday_label,
                    "direction": "BUY" if entry.type == mt5.ORDER_TYPE_BUY else "SELL",
                    "opened": entry.time,
                    "closed": close.time,
                    "duration_minutes": max(0, round((close.time - entry.time) / 60, 1)),
                    "pnl": round(net, 2),
                    "snapshot": snapshot,
                    "exit_reason": _exit_reason(close, excursion),
                    "excursion": {
                        "mfe_distance": mfe_distance,
                        "mae_distance": mae_distance,
                        "mfe_atr": round(mfe_distance / initial_atr, 3) if initial_atr > 0 else None,
                        "mae_atr": round(abs(mae_distance) / initial_atr, 3) if initial_atr > 0 else None,
                        "giveback_atr": round(giveback_distance / initial_atr, 3) if initial_atr > 0 else None,
                        "capture_pct": round(capture_pct, 1) if capture_pct is not None else None,
                        "peak_profit": round(peak_profit, 2),
                        "profit_giveback": round(max(0.0, peak_profit - net), 2),
                        "trail_updates": int((excursion or {}).get("trail_updates", 0) or 0),
                        "tp_levels": (excursion or {}).get("tp_levels", []),
                    } if excursion else None,
                })

            trades.sort(key=lambda item: item["closed"])

            def _summary(rows):
                count = len(rows)
                wins = [row for row in rows if row["pnl"] > 0]
                losses = [row for row in rows if row["pnl"] < 0]
                gross_profit = sum(row["pnl"] for row in wins)
                gross_loss = abs(sum(row["pnl"] for row in losses))
                pnl = sum(row["pnl"] for row in rows)
                tracked = [row for row in rows if row.get("excursion")]
                captures = [
                    row["excursion"]["capture_pct"] for row in tracked
                    if row["excursion"].get("capture_pct") is not None
                ]
                mfe_atr = [
                    row["excursion"]["mfe_atr"] for row in tracked
                    if row["excursion"].get("mfe_atr") is not None
                ]
                mae_atr = [
                    row["excursion"]["mae_atr"] for row in tracked
                    if row["excursion"].get("mae_atr") is not None
                ]
                giveback_atr = [
                    row["excursion"]["giveback_atr"] for row in tracked
                    if row["excursion"].get("giveback_atr") is not None
                ]
                return {
                    "trades": count,
                    "wins": len(wins),
                    "losses": len(losses),
                    "pnl": round(pnl, 2),
                    "win_rate": round(len(wins) / count * 100, 1) if count else 0,
                    "profit_factor": round(gross_profit / gross_loss, 2) if gross_loss else (999 if gross_profit else 0),
                    "expectancy": round(pnl / count, 2) if count else 0,
                    "avg_win": round(gross_profit / len(wins), 2) if wins else 0,
                    "avg_loss": round(-gross_loss / len(losses), 2) if losses else 0,
                    "avg_duration": round(sum(row["duration_minutes"] for row in rows) / count, 1) if count else 0,
                    "tracked_trades": len(tracked),
                    "avg_peak_profit": round(sum(row["excursion"]["peak_profit"] for row in tracked) / len(tracked), 2) if tracked else 0,
                    "avg_profit_giveback": round(sum(row["excursion"]["profit_giveback"] for row in tracked) / len(tracked), 2) if tracked else 0,
                    "avg_capture_pct": round(sum(captures) / len(captures), 1) if captures else None,
                    "avg_mfe_atr": round(sum(mfe_atr) / len(mfe_atr), 2) if mfe_atr else None,
                    "avg_mae_atr": round(sum(mae_atr) / len(mae_atr), 2) if mae_atr else None,
                    "avg_giveback_atr": round(sum(giveback_atr) / len(giveback_atr), 2) if giveback_atr else None,
                }

            def _breakdown(key):
                grouped = {}
                for trade in trades:
                    grouped.setdefault(str(trade[key]), []).append(trade)
                rows = [{"name": name, **_summary(items)} for name, items in grouped.items()]
                return sorted(rows, key=lambda item: (item["pnl"], item["trades"]), reverse=True)

            cumulative = 0.0
            peak = 0.0
            max_drawdown = 0.0
            equity_curve = []
            win_streak = loss_streak = max_win_streak = max_loss_streak = 0
            for trade in trades:
                cumulative += trade["pnl"]
                peak = max(peak, cumulative)
                max_drawdown = max(max_drawdown, peak - cumulative)
                equity_curve.append({"time": trade["closed"], "value": round(cumulative, 2)})
                if trade["pnl"] > 0:
                    win_streak += 1
                    loss_streak = 0
                elif trade["pnl"] < 0:
                    loss_streak += 1
                    win_streak = 0
                max_win_streak = max(max_win_streak, win_streak)
                max_loss_streak = max(max_loss_streak, loss_streak)

            summary = _summary(trades)
            summary.update({
                "max_drawdown": round(max_drawdown, 2),
                "best_trade": round(max((row["pnl"] for row in trades), default=0), 2),
                "worst_trade": round(min((row["pnl"] for row in trades), default=0), 2),
                "max_win_streak": max_win_streak,
                "max_loss_streak": max_loss_streak,
            })

            breakdowns = {
                "symbols": _breakdown("symbol"),
                "sessions": _breakdown("session"),
                "hours": _breakdown("hour"),
                "weekdays": _breakdown("weekday"),
                "directions": _breakdown("direction"),
                "exit_reasons": _breakdown("exit_reason"),
            }

            insights = []
            if len(trades) < 30:
                insights.append({
                    "level": "warning",
                    "title": "Small sample",
                    "text": f"Only {len(trades)} closed trades are available. Avoid major parameter changes until a group has at least 30 trades.",
                })
            for label, key in (("symbol", "symbols"), ("session", "sessions"), ("exit reason", "exit_reasons")):
                qualified = [row for row in breakdowns[key] if row["trades"] >= 5]
                if qualified:
                    best = max(qualified, key=lambda row: row["expectancy"])
                    worst = min(qualified, key=lambda row: row["expectancy"])
                    insights.append({
                        "level": "positive",
                        "title": f"Best {label}: {best['name']}",
                        "text": f"{best['trades']} trades, {best['win_rate']}% win rate and ${best['expectancy']:.2f} expectancy per trade.",
                    })
                    if worst["expectancy"] < 0:
                        insights.append({
                            "level": "negative",
                            "title": f"Review {label}: {worst['name']}",
                            "text": f"{worst['trades']} trades produced ${worst['expectancy']:.2f} expectancy. Review symbols, sessions and exits before changing risk.",
                        })
            if summary["profit_factor"] and summary["profit_factor"] < 1:
                insights.append({
                    "level": "negative",
                    "title": "Profit factor below 1",
                    "text": "Gross losses exceed gross profits. Compare symbol, session, hour and exit-reason tables before increasing risk or loosening entry thresholds.",
                })
            if summary["max_drawdown"] > max(summary["pnl"], 0):
                insights.append({
                    "level": "warning",
                    "title": "Drawdown is large relative to return",
                    "text": f"Maximum closed-trade drawdown was ${summary['max_drawdown']:.2f}. Review losing streaks, risk per symbol and session overlap.",
                })
            tracked_count = int(summary.get("tracked_trades", 0) or 0)
            capture = summary.get("avg_capture_pct")
            if tracked_count >= 10 and capture is not None and capture < 60:
                insights.insert(0, {
                    "level": "warning",
                    "title": "A large share of peak profit is being returned",
                    "text": (
                        f"Across {tracked_count} measured trades, exits retained an average "
                        f"{capture:.1f}% of the maximum favorable move. Compare exit reasons, "
                        "symbols, sessions and exit reasons before tightening the trailing stop."
                    ),
                })
            elif tracked_count >= 10 and capture is not None and capture >= 80:
                insights.insert(0, {
                    "level": "positive",
                    "title": "Profit capture is currently efficient",
                    "text": (
                        f"Across {tracked_count} measured trades, exits retained an average "
                        f"{capture:.1f}% of the maximum favorable move."
                    ),
                })

            return jsonify({
                "ok": True,
                "period_days": days,
                "summary": summary,
                "breakdowns": breakdowns,
                "equity_curve": equity_curve[-500:],
                "insights": insights[:8],
                "excursion_coverage": {
                    "matched": sum(1 for trade in trades if trade.get("excursion")),
                    "total": len(trades),
                },
            })
        except Exception as e:
            return jsonify({"ok": False, "error": str(e)}), 500

    return app
