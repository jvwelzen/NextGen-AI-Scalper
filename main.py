import json
import os
import threading
import time
import datetime

import MetaTrader5 as mt5
from dotenv import set_key
from waitress import serve
from flask import Flask

from config import CONFIG, reload_config
from logger import clean_log_text, log
from mt5_client import MT5Client
from market_cache import MarketCache
from risk_engine import RiskEngine
from execution_engine import ExecutionEngine
from trail_engine import TrailEngine
from dashboard_state import DASHBOARD, DASHBOARD_LOCK
from dashboard import register_routes
from daytime import (
    format_local_timestamp,
    format_system_local_timestamp,
    history_query_window,
    hour_in_range,
    session_now,
    timestamp_in_trading_day,
    trading_day_label,
)
from metrics import compute as compute_metrics
from symbol_manager import (
    get as symbol_setting,
    load_symbol_overrides,
    missing_required,
    resolve_broker_symbol_names,
    symbol_env_key,
    trade_params,
)

from strategies.ai_chart import AIChartStrategy
from indicators import atr as calc_atr
from pnl_guard import PnlGuard
from trade_excursion import update_open_positions
from settings_schema import (
    SETTING_SPECS,
    STRATEGY_CLASS_TO_ID,
    STRATEGY_ENABLED_KEYS,
    STRATEGY_NAME_TO_ID,
)

app = Flask(__name__, static_folder="static", static_url_path="/static")
register_routes(app)

RUNNING = True
_MT5_RECONNECTING = threading.Event()
_TRADING_ITERATION_ACTIVE = threading.Event()
_MT5_RECONNECT_LOCK = threading.Lock()
_ENV_MTIME = None

# Cache for today's closed P&L - refreshed once per minute to avoid
# hammering MT5 history on every loop tick.
_daily_pnl_cache: float = 0.0
_daily_pnl_last_update: float = 0.0
_DAILY_PNL_TTL: float = 60.0   # seconds
_broker_offset_sync_last: float = 0.0

# File that persists the last-seen UTC trade day across restarts.
# Without this, every bot restart resets _last_trade_day to "" and the
# first-tick comparison (today != "") is always True - clearing signals_fired
# on every restart and silently bypassing PORTFOLIO_MAX_DAILY_TRADES.
_TRADE_DAY_FILE = "data/last_trade_day.json"


# -- Trading session filter ---------------------------------------------------
# Forex pairs are only traded during active sessions (spread is tighter,
# volume is real).
# Metals (XAUUSD, XAGUSD) follow the forex market week (Mon-Fri) but have
# their own always-on hours within that week.
_METALS = {"XAGUSD", "XAUUSD"}


def _read_env_file() -> dict:
    env = {}
    try:
        with open(".env", encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if line and not line.startswith("#") and "=" in line:
                    key, _, value = line.partition("=")
                    env[key.strip()] = value.strip()
    except FileNotFoundError:
        pass
    return env


def _sync_config_from_env_if_changed(force: bool = False) -> bool:
    """Hot-reload .env changes so dashboard/tablet edits become runtime config."""
    global _ENV_MTIME
    try:
        mtime = os.path.getmtime(".env")
    except OSError:
        return False
    if not force and mtime == _ENV_MTIME:
        return False

    _ENV_MTIME = mtime
    env = _read_env_file()
    os.environ.update({key: str(value) for key, value in env.items()})
    reload_config(env)
    load_symbol_overrides(CONFIG, env)
    log("[Settings] Detected .env change - runtime settings reloaded")
    return True


def _sym_override(symbol: str, field: str, default=None):
    """Compatibility wrapper: Symbol Manager is the source of trade params."""
    return symbol_setting(CONFIG, symbol, field, default)


# -- Spread limit resolver -----------------------------------------------------
def _spread_limit(symbol: str) -> float:
    """Return the Symbol Manager spread limit for this symbol."""
    return float(trade_params(CONFIG, symbol)["spread"])


def _spread_quality_score(spread_pts, max_spread: float) -> float | None:
    """Return a 0..1 tradability score based on spread room.

    The spread limit itself is the hard maximum. A symbol that is still inside
    that limit should not display as near-zero liquidity, otherwise the scanner
    looks dead during normal London/New York hours when tight user limits are
    used. At the limit the score is 0.50; tighter spreads move toward 1.00.
    """
    if spread_pts is None or max_spread <= 0:
        return None
    ratio = float(spread_pts) / float(max_spread)
    return max(0.0, min(1.0, 1.0 - (ratio * 0.5)))


def _market_liquidity_score(data: dict, spread_pts, max_spread: float) -> float | None:
    """Return a 0..1 market-activity proxy for live liquidity.

    MT5 spot forex/CFD feeds usually do not expose true exchange liquidity.
    This blends recent M1 tick-volume activity with spread quality:
      - activity shows whether the market is currently printing ticks
      - spread quality shows whether execution cost is still acceptable
    """
    spread_quality = _spread_quality_score(spread_pts, max_spread)
    activity_score = None
    try:
        m1 = data.get("m1")
        if m1 is not None and "tick_volume" in m1 and len(m1) >= 25:
            volumes = m1["tick_volume"].astype(float)
            recent = float(volumes.tail(5).mean())
            baseline_window = volumes.iloc[-65:-5] if len(volumes) >= 70 else volumes.iloc[:-5]
            baseline = float(baseline_window.mean()) if len(baseline_window) else 0.0
            if baseline > 0:
                ratio = recent / baseline
                activity_score = max(0.0, min(1.0, ratio / 1.5))
    except Exception:
        activity_score = None

    if activity_score is None:
        return spread_quality
    if spread_quality is None:
        return activity_score
    return round(activity_score * 0.65 + spread_quality * 0.35, 3)

def _in_active_session(symbol: str) -> bool:
    """Return True if it is a good time to trade this symbol.
    Sessions are read live from CONFIG so settings changes take effect
    immediately without a bot restart.
    """
    now  = session_now(CONFIG)
    hour = now.hour
    dow  = now.weekday()   # 0=Mon ... 6=Sun

    # Metals + Forex: no trading on weekends, and only during active sessions.
    if dow >= 5:
        return False

    # Forex weekdays: must be within an enabled trading session
    sessions = [
        ("SESSION_LONDON",  "SESSION_LONDON_ENABLED",  "SESSION_LONDON_START",  "SESSION_LONDON_END"),
        ("SESSION_NEWYORK", "SESSION_NEWYORK_ENABLED", "SESSION_NEWYORK_START", "SESSION_NEWYORK_END"),
        ("SESSION_ASIA",    "SESSION_ASIA_ENABLED",    "SESSION_ASIA_START",    "SESSION_ASIA_END"),
    ]
    for _, enabled_key, start_key, end_key in sessions:
        if not CONFIG.get(enabled_key, False):
            continue
        start = CONFIG.get(start_key, 0)
        end   = CONFIG.get(end_key,   0)
        if hour_in_range(hour, start, end):
            return True
    return False


def _current_session_context() -> dict:
    """Snapshot the session label at entry time for stable statistics."""
    now = session_now(CONFIG)
    hour = now.hour
    active = []
    configured = {}
    for name, prefix in (
        ("London", "SESSION_LONDON"),
        ("New York", "SESSION_NEWYORK"),
        ("Asia", "SESSION_ASIA"),
    ):
        enabled = bool(CONFIG.get(f"{prefix}_ENABLED", False))
        start = int(CONFIG.get(f"{prefix}_START", 0))
        end = int(CONFIG.get(f"{prefix}_END", 0))
        configured[prefix] = {
            "enabled": enabled,
            "start": start,
            "end": end,
        }
        if enabled and hour_in_range(hour, start, end):
            active.append(name)
    return {
        "entry_session": " + ".join(active) if active else "Outside sessions",
        "entry_hour": hour,
        "entry_weekday": now.strftime("%a"),
        "session_time_mode": CONFIG.get("SESSION_TIME_MODE", "local"),
        "session_timezone": CONFIG.get("LOCAL_TIMEZONE", "Europe/Amsterdam"),
        "session_config": configured,
    }


def _load_last_trade_day() -> str:
    try:
        with open(_TRADE_DAY_FILE, "r", encoding="utf-8") as f:
            return json.load(f).get("day", "")
    except (FileNotFoundError, ValueError, KeyError):
        return ""


def _save_last_trade_day(day: str):
    try:
        os.makedirs("data", exist_ok=True)
        with open(_TRADE_DAY_FILE, "w", encoding="utf-8") as f:
            json.dump({"day": day}, f)
    except Exception as e:
        log(f"[DailyReset] WARNING - could not save trade day file: {e}")


# Load from disk on startup so restarts inherit the correct date.
_last_trade_day: str = _load_last_trade_day()
_last_halt_reason: str = ""  # suppress repeated risk halt log entries
_last_halt_key: str = ""
_last_halt_log_ts: float = 0.0
_spread_logged: set = set()  # symbols whose spread debug line has been logged once


def _sync_broker_time_offset(force: bool = False):
    """Detect whether MT5 timestamps are broker-server time rather than UTC."""
    global _broker_offset_sync_last
    now = time.time()
    if not force and now - _broker_offset_sync_last < 60:
        return
    _broker_offset_sync_last = now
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


def _restore_signals_fired():
    """Restore today's fired AI basket signals after a restart.

    One NextGen AI signal opens a three-position TP1/TP2/TP3 basket. MT5 stores
    those as separate opening deals, so restoring signals from raw deal count
    would overstate the day by roughly 3x.
    """
    try:
        _sync_broker_time_offset(force=True)
        date_from, date_to = history_query_window(CONFIG)
        deals = mt5.history_deals_get(date_from, date_to) or []
        entry_deals = 0
        seen_positions = set()
        magic = int(CONFIG.get("MAGIC", 0) or 0)
        for d in deals:
            if d.entry != 0:   # only count opening deals (entry=0) as a "trade fired"
                continue
            if magic and int(getattr(d, "magic", 0) or 0) != magic:
                continue
            comment = (getattr(d, "comment", "") or "").upper()
            if "NEXTGEN" not in comment and "AI CHART" not in comment:
                continue
            if not timestamp_in_trading_day(d.time, CONFIG):
                continue
            position_id = getattr(d, "position_id", 0) or getattr(d, "ticket", 0)
            if position_id in seen_positions:
                continue
            seen_positions.add(position_id)
            entry_deals += 1
        count = (entry_deals + 2) // 3
        if count > 0:
            with DASHBOARD_LOCK:
                DASHBOARD["signals_fired"] = count
            log(f"[Startup] Restored signals_fired={count} from {entry_deals} AI basket entry deals")
    except Exception as e:
        log(f"[Startup] Could not restore signals_fired: {e}")


def _reset_daily_counters_if_needed():
    """Reset all daily counters at the configured reset hour (UTC).

    DAILY_RESET_HOUR in .env lets you align with your broker's day rollover.
    Brokers on UTC+2 server time roll over at 00:00 broker = 22:00 UTC prev day,
    but MT5 history resets at broker midnight - set DAILY_RESET_HOUR=0 to match
    broker midnight exactly (e.g. 0 for UTC+0, 22 for UTC+2 broker = 00:00 local).
    Default is 0 (UTC midnight).
    """
    global _last_trade_day, _daily_pnl_cache, _daily_pnl_last_update, _last_halt_reason, _last_halt_key, _last_halt_log_ts
    trading_day = trading_day_label(CONFIG)
    if trading_day != _last_trade_day:
        _last_trade_day = trading_day
        _save_last_trade_day(trading_day)
        # Force daily P&L cache to refresh immediately
        _daily_pnl_cache       = 0.0
        _daily_pnl_last_update = 0.0
        # Clear halt reason so the new day starts clean
        _last_halt_reason = ""
        _last_halt_key = ""
        _last_halt_log_ts = 0.0
        with DASHBOARD_LOCK:
            if DASHBOARD.get("signals_fired", 0) > 0:
                log(f"[DailyReset] New trading day {trading_day} - resetting daily counters")
            DASHBOARD["signals_fired"] = 0
            DASHBOARD["daily_pnl"]     = 0.0
            DASHBOARD["risk_halt"]        = False
            DASHBOARD["risk_halt_reason"] = ""


def _best_signal(symbol, data, regime_type: str = "RANGE"):
    """Run every strategy compatible with the current regime and return the
    highest-confidence signal, or None.

    AI Chart uses its own confidence and Symbol Manager guardrails.
    """
    params = trade_params(CONFIG, symbol)
    min_score = None

    candidates = []
    allowed_ids = set()
    for strategy in strategies:
        strategy_id = STRATEGY_CLASS_TO_ID.get(strategy.__class__.__name__, "")
        enabled_key = STRATEGY_ENABLED_KEYS.get(strategy_id)
        if enabled_key and not CONFIG.get(enabled_key, True):
            continue
        if allowed_ids and strategy_id not in allowed_ids:
            continue
        # -- Regime filter --------------------------------------------
        allowed_regimes = getattr(strategy, "REGIMES", {"TREND", "RANGE"})
        if regime_type not in allowed_regimes:
            continue

        try:
            sig = strategy.signal(symbol, data)
            if sig is None:
                continue
            # Confidence: use explicit score or derive from SL/TP geometry
            if "score" in sig:
                confidence = float(sig["score"])
            else:
                entry = data["m15"]["close"].values[-1]
                sl_dist = abs(entry - sig["sl"])
                tp_dist = abs(sig["tp"] - entry)
                total = sl_dist + tp_dist
                confidence = tp_dist / total if total > 0 else 0.5
            # -- Score threshold filter --------------------------------
            # AI Chart already uses AI_CHART_MIN_CONFIDENCE and per-symbol
            # AI guardrails. Do not also block it with the generic symbol
            # SCORE, otherwise "AI only" setups become almost silent.
            if strategy_id != "ai_chart" and min_score is not None and confidence < float(min_score):
                log(f"[Strategy] {symbol} {strategy.__class__.__name__} "
                    f"score {confidence:.2f} < min {min_score:.2f} - skipped")
                continue
            candidates.append((confidence, sig))
        except Exception as e:
            log(f"[Strategy] {symbol} {strategy.__class__.__name__} error: {e}")

    if not candidates:
        return None
    candidates.sort(key=lambda x: x[0], reverse=True)
    best = candidates[0][1]

    import MetaTrader5 as _mt5
    atr_val = best.get("atr", 0)
    entry = data["m15"]["close"].values[-1]
    is_buy = best["type"] == _mt5.ORDER_TYPE_BUY

    if atr_val > 0 and not best.get("preserve_sl_tp"):
        sl_dist = atr_val * params["atr_mult"]
        tp_dist = sl_dist * 2.0

        if is_buy:
            best["sl"] = entry - sl_dist
            best["tp"] = entry + tp_dist
        else:
            best["sl"] = entry + sl_dist
            best["tp"] = entry - tp_dist

        log(f"[Strategy] {symbol} Symbol Manager: "
            f"ATR_MULT={params['atr_mult']} "
            f"sl={best['sl']:.5f} tp={best['tp']:.5f}")

    return best


def _build_trade_snapshot(symbol, signal, metrics, spread_pts, params):
    strategy_name = signal.get("strategy", "Unknown")
    strategy_id = STRATEGY_NAME_TO_ID.get(strategy_name, "")
    group_by_strategy = {
        "breakout": "breakout",
        "rsi": "rsi_reversion",
        "vwap": "vwap",
        "bb_squeeze": "bb_squeeze",
        "momentum": "momentum",
        "ai_chart": "ai_chart",
    }
    strategy_group = group_by_strategy.get(strategy_id)
    settings = {
        spec.key: CONFIG.get(spec.key, spec.default)
        for spec in SETTING_SPECS
        if spec.group in {"regime", strategy_group}
    }
    settings.update({
        symbol_env_key(symbol, "RISK"): params["risk"],
        symbol_env_key(symbol, "ATR_MULT"): params["atr_mult"],
        symbol_env_key(symbol, "SPREAD"): params["spread"],
        symbol_env_key(symbol, "MIN_SCORE"): params["min_score"],
        symbol_env_key(symbol, "MIN_LIQUIDITY"): params["min_liquidity"],
        symbol_env_key(symbol, "MIN_ENTRY_DIST"): params["min_entry_dist"],
        symbol_env_key(symbol, "TRAIL_TRIGGER"): params["trail_trigger"],
        symbol_env_key(symbol, "TRAIL_STEP"): params["trail_step"],
    })
    excluded = {"type", "lot", "sl", "tp", "strategy", "_snapshot", "preserve_sl_tp"}
    features = {
        key: value
        for key, value in signal.items()
        if key not in excluded and isinstance(value, (int, float))
    }
    features.update({
        "dashboard_score": metrics.get("score"),
        "strength": metrics.get("strength"),
        "spread_points": spread_pts,
    })
    session_context = _current_session_context()
    return {
        "symbol": symbol,
        "strategy": strategy_name,
        "direction": "BUY" if signal["type"] == mt5.ORDER_TYPE_BUY else "SELL",
        "features": features,
        "settings": settings,
        "context": {
            "regime": metrics.get("regime"),
            "regime_type": metrics.get("regime_type"),
            "m1": metrics.get("m1"),
            "m15": metrics.get("m15"),
            "h1": metrics.get("h1"),
            **session_context,
        },
    }

mt5_client       = MT5Client(CONFIG)
market_cache     = MarketCache(mt5_client)
risk_engine      = RiskEngine(CONFIG)
execution_engine = ExecutionEngine(mt5_client, CONFIG)
trail_engine     = TrailEngine(CONFIG, market_cache)
pnl_guard        = PnlGuard(CONFIG)

strategies = [
    AIChartStrategy(risk_engine, CONFIG),
]


def _dash_log(msg):
    """Append to activity log (500 entries max) and print."""
    msg = clean_log_text(msg)
    log(msg)
    entry = {"time": format_system_local_timestamp(time.time(), CONFIG, "%H:%M:%S"), "msg": msg}
    with DASHBOARD_LOCK:
        DASHBOARD["log"].insert(0, entry)
        if len(DASHBOARD["log"]) > 500:
            DASHBOARD["log"] = DASHBOARD["log"][:500]


def _get_today_closed_pnl() -> float:
    """Sum profit of all deals closed since UTC midnight today.

    MT5's history_deals_get uses broker server-time for its date range,
    which can be UTC+2 or UTC+3 depending on the broker. To avoid missing
    deals or including yesterday's deals, we pass a wide window to MT5
    (28 hours back) and then filter strictly by UTC timestamp ourselves.

    Result is cached for _DAILY_PNL_TTL seconds.
    """
    global _daily_pnl_cache, _daily_pnl_last_update
    now = time.time()
    if now - _daily_pnl_last_update < _DAILY_PNL_TTL:
        return _daily_pnl_cache

    try:
        _sync_broker_time_offset()
        # Give MT5 a wide window so broker timezone offset never causes missed deals.
        date_from, date_to = history_query_window(CONFIG)
        deals = mt5.history_deals_get(date_from, date_to) or []

        total = 0.0
        for d in deals:
            if d.entry not in (1, 2):
                continue
            if timestamp_in_trading_day(d.time, CONFIG):
                total += d.profit

        _daily_pnl_cache = round(total, 2)
        _daily_pnl_last_update = now
    except Exception as e:
        log(f"[DailyPnL] error fetching deals: {e}")

    return _daily_pnl_cache


def update_account_info():
    try:
        account = mt5.account_info()
        if account:
            with DASHBOARD_LOCK:
                DASHBOARD["equity"]  = round(account.equity,  2)
                DASHBOARD["balance"] = round(account.balance, 2)

        positions = mt5.positions_get()
        pos_list  = positions if positions else []
        with DASHBOARD_LOCK:
            DASHBOARD["open_positions"] = len(pos_list)
            DASHBOARD["open_pnl"] = round(sum(p.profit for p in pos_list), 2)

        daily_pnl = _get_today_closed_pnl()
        with DASHBOARD_LOCK:
            DASHBOARD["daily_pnl"] = daily_pnl

    except Exception as e:
        log(f"[Account] error: {e}")


def update_symbol_positions(symbol):
    try:
        positions = mt5.positions_get(symbol=symbol)
        if not positions:
            return 0.0, 0, "none"
        pnl   = round(sum(p.profit for p in positions), 2)
        count = len(positions)
        buys  = sum(1 for p in positions if p.type == mt5.ORDER_TYPE_BUY)
        sells = count - buys
        if buys > 0 and sells == 0:
            side = "buy"
        elif sells > 0 and buys == 0:
            side = "sell"
        else:
            side = "mixed"
        return pnl, count, side
    except Exception:
        return 0.0, 0, "none"


def _halt_log_key(reason: str) -> str:
    reason_l = (reason or "").lower()
    if "drawdown" in reason_l:
        return "drawdown"
    if "daily loss" in reason_l:
        return "daily_loss"
    if "daily profit" in reason_l:
        return "daily_profit"
    if "open risk" in reason_l:
        return "open_risk"
    if "daily signals" in reason_l or "daily trades" in reason_l:
        return "daily_signals"
    return reason_l[:80]


def _portfolio_risk_halt() -> tuple[bool, str]:
    """
    Check all portfolio-level risk limits.
    Returns (halted: bool, reason: str).
    Runs inside the trading loop before any new signals are processed.
    When PORTFOLIO_RISK_ENABLED is False (toggled off in Settings) all
    limit checks are bypassed - useful for testing.
    """
    try:
        if not CONFIG.get("PORTFOLIO_RISK_ENABLED", True):
            DASHBOARD["risk_halt"]        = False
            DASHBOARD["risk_halt_reason"] = ""
            return False, ""

        account = mt5.account_info()
        if account is None:
            return False, ""

        balance = account.balance or 1.0
        equity  = account.equity
        positions = mt5.positions_get() or []
        open_risk_pct = 0.0
        for pos in positions:
            try:
                open_risk_pct += float(trade_params(CONFIG, pos.symbol).get("risk", 0.0))
            except Exception:
                open_risk_pct += 0.0

        with DASHBOARD_LOCK:
            DASHBOARD["portfolio_open_risk_pct"] = round(open_risk_pct, 2)

        # -- Max drawdown: equity vs balance ----------------------
        max_dd_pct = CONFIG.get("PORTFOLIO_MAX_DRAWDOWN_PCT", 5.0)
        drawdown_pct = (balance - equity) / balance * 100
        if drawdown_pct >= max_dd_pct:
            reason = f"Max drawdown {max_dd_pct:.1f}% breached ({drawdown_pct:.2f}% down)"
            DASHBOARD["risk_halt"]        = True
            DASHBOARD["risk_halt_reason"] = reason
            return True, reason

        # -- Max daily loss: today's realised + open P&L ----------
        max_loss_pct = CONFIG.get("PORTFOLIO_MAX_DAILY_LOSS_PCT", 100.0)
        daily_pnl    = DASHBOARD.get("daily_pnl", 0.0) + DASHBOARD.get("open_pnl", 0.0)
        daily_loss_pct = -daily_pnl / balance * 100  # positive = loss
        if daily_loss_pct >= max_loss_pct:
            reason = f"Max daily loss {max_loss_pct:.1f}% breached (${daily_pnl:.2f} today)"
            DASHBOARD["risk_halt"]        = True
            DASHBOARD["risk_halt_reason"] = reason
            return True, reason

        # -- Max daily profit: lock in gains for the day --------
        max_profit_pct = CONFIG.get("PORTFOLIO_MAX_DAILY_PROFIT_PCT", 5.0)
        daily_profit_pct = daily_pnl / balance * 100  # positive = profit
        if daily_profit_pct >= max_profit_pct:
            reason = f"Max daily profit {max_profit_pct:.1f}% reached (${daily_pnl:.2f} today) - locking in gains"
            DASHBOARD["risk_halt"]        = True
            DASHBOARD["risk_halt_reason"] = reason
            return True, reason

        # -- Max open risk: sum actual per-symbol risk overrides ------
        max_open_pct  = CONFIG.get("PORTFOLIO_MAX_OPEN_RISK_PCT", 5.0)
        if open_risk_pct >= max_open_pct:
            reason = (f"Max open risk {max_open_pct:.1f}% reached "
                      f"({len(positions)} open positions = {open_risk_pct:.2f}%)")
            DASHBOARD["risk_halt"]        = True
            DASHBOARD["risk_halt_reason"] = reason
            return True, reason

        # -- Max daily signals -------------------------------------
        max_trades = CONFIG.get("PORTFOLIO_MAX_DAILY_TRADES", 200)
        fired      = DASHBOARD.get("signals_fired", 0)
        if fired >= max_trades:
            reason = f"Max daily signals ({max_trades}) reached"
            DASHBOARD["risk_halt"]        = True
            DASHBOARD["risk_halt_reason"] = reason
            return True, reason

        # All clear
        DASHBOARD["risk_halt"]        = False
        DASHBOARD["risk_halt_reason"] = ""
        return False, ""

    except Exception as e:
        log(f"[PortfolioRisk] check error: {e}")
        return False, ""


def trading_loop():
    while RUNNING:
        while _MT5_RECONNECTING.is_set():
            time.sleep(0.1)
        _TRADING_ITERATION_ACTIVE.set()
        if _MT5_RECONNECTING.is_set():
            _TRADING_ITERATION_ACTIVE.clear()
            continue
        try:
            _sync_config_from_env_if_changed()
            market_cache.update()
            snapshot = market_cache.snapshot()
            update_account_info()
            tracked_positions = mt5.positions_get()
            if tracked_positions is not None:
                update_open_positions(
                    tracked_positions,
                    CONFIG.get("MAGIC", 0),
                )

            # -- Reset daily counters at UTC midnight --------------
            _reset_daily_counters_if_needed()

            # -- Portfolio risk gate ------------------------------
            global _last_halt_reason, _last_halt_key, _last_halt_log_ts
            halted, halt_reason = _portfolio_risk_halt()
            halt_key = _halt_log_key(halt_reason) if halted else ""
            now_ts = time.time()
            if halted and halt_reason and (halt_key != _last_halt_key or now_ts - _last_halt_log_ts > 300):
                _dash_log(f"RISK HALT: {halt_reason}")
                _last_halt_log_ts = now_ts
            _last_halt_reason = halt_reason if halted else ""
            _last_halt_key = halt_key

            # -- Trailing SL (runs every loop, before new signals) --
            trail_engine.run()

            # -- Today P&L Guard ----------------------------------
            pnl_guard.run()

            for symbol, data in snapshot.items():
                tick    = data.get("tick")
                metrics = compute_metrics(symbol, data, CONFIG)

                sym_pnl, sym_pos, sym_side = update_symbol_positions(symbol)

                # Fetch symbol_info once per symbol per loop tick.
                # Used for correct spread calculation (varies per instrument)
                # and reused by the spread filter below to avoid a duplicate call.
                info = mt5.symbol_info(symbol) if tick else None
                if tick and info:
                    raw_gap = tick.ask - tick.bid
                    digits  = getattr(info, 'digits', 5)
                    raw_point = float(getattr(info, "point", 0) or 10 ** (-digits))
                    raw_spread = round(raw_gap / raw_point, 1)
                    if symbol not in _spread_logged:
                        _spread_logged.add(symbol)
                        log(f"[Spread] {symbol}: ask={tick.ask} bid={tick.bid} "
                            f"gap={raw_gap:.6f} digits={digits} "
                            f"raw_point={raw_point} info.point={info.point} "
                            f"info.spread={getattr(info,'spread','N/A')} "
                            f"-> display={raw_spread}pts")
                    spread_pts = raw_spread
                else:
                    spread_pts = None
                liquidity_score = None
                try:
                    max_spread_for_liquidity = _spread_limit(symbol)
                    if max_spread_for_liquidity > 0 and spread_pts is not None:
                        liquidity_score = _market_liquidity_score(data, spread_pts, max_spread_for_liquidity)
                except Exception:
                    liquidity_score = None

                sym_entry = {
                    "bid":             round(tick.bid,  5) if tick else None,
                    "ask":             round(tick.ask,  5) if tick else None,
                    "spread":          spread_pts,
                    "score":           metrics["score"],
                    "strength":        metrics["strength"],
                    "m1":              metrics["m1"],
                    "m15":             metrics["m15"],
                    "h1":              metrics["h1"],
                    "regime":          metrics["regime"],
                    "regime_type":     metrics["regime_type"],
                    "liquidity":       liquidity_score,
                    "active_strategy": None,
                    "pnl":             sym_pnl,
                    "positions":       sym_pos,
                    "pos_side":        sym_side,
                    "max_pos":         1,
                    "disabled":        symbol in DASHBOARD["disabled_symbols"],
                }
                # Lock the dict-level write so the Flask thread never reads
                # a partially-constructed entry.
                with DASHBOARD_LOCK:
                    DASHBOARD["symbols"][symbol] = sym_entry

                # -- Skip new signals when risk-halted or symbol disabled --
                if halted or symbol in DASHBOARD["disabled_symbols"]:
                    continue

                # -- Skip symbol if still in cooldown ----------------
                if execution_engine.locked(symbol):
                    continue

                # -- Session filter - no new entries outside active hours --
                if not _in_active_session(symbol):
                    continue

                missing = missing_required(CONFIG, symbol)
                if missing:
                    log(f"[SymbolManager] {symbol} missing {', '.join(missing)} - skipping")
                    continue
                symbol_params = trade_params(CONFIG, symbol)

                # -- Score filter - require enough market quality before AI entry --
                min_score = float(symbol_params.get("min_score", 0.0) or 0.0)
                if min_score > 0:
                    score_now = float(metrics.get("score", 0.0) or 0.0)
                    if score_now < min_score:
                        log(
                            f"[Score] {symbol} score {score_now:.2f} "
                            f"< min {min_score:.2f} - skipping"
                        )
                        continue

                # -- Spread filter - skip when market is too wide ----
                max_spread = _spread_limit(symbol)
                if max_spread > 0 and spread_pts is not None:
                    min_liquidity = float(symbol_params.get("min_liquidity", 0.0) or 0.0)
                    liquidity = _market_liquidity_score(data, spread_pts, max_spread)
                    if min_liquidity > 0 and liquidity < min_liquidity:
                        log(
                            f"[Liquidity] {symbol} liquidity {liquidity:.2f} "
                            f"< min {min_liquidity:.2f} "
                            f"(spread {spread_pts:.0f}/{max_spread:.0f}pts) - skipping"
                        )
                        continue
                    if spread_pts > max_spread:
                        log(
                            f"WARNING SPREAD {symbol} {spread_pts:.0f}pts "
                            f"> limit {max_spread:.0f}pts - skipping"
                        )
                        continue

                # -- Evaluate strategies compatible with current regime --
                regime_type = metrics.get("regime_type", "RANGE")

                # -- AI basket mode: one active TP1/TP2/TP3 basket per symbol --
                current_pos = execution_engine.position_count(symbol)
                if current_pos >= 1:
                    continue

                # -- Per-symbol min entry distance -----------------------------
                min_dist_ov = symbol_params["min_entry_dist"]
                if min_dist_ov > 0:
                    atr_now = metrics.get("m15_atr", None)
                    # Fallback: read ATR from market data directly
                    if atr_now is None:
                        _m15 = data.get("m15")
                        if _m15 is not None and len(_m15) >= 15:
                            from indicators import atr as _calc_atr
                            _a = _calc_atr(_m15["high"].values, _m15["low"].values, _m15["close"].values)
                            atr_now = float(_a[-1]) if _a[-1] > 0 else None
                    if atr_now:
                        min_dist = float(min_dist_ov) * atr_now
                        open_pos = mt5.positions_get(symbol=symbol) or []
                        too_close = False
                        tick_now  = data.get("tick")
                        price_now = tick_now.ask if tick_now else None
                        if price_now:
                            for p in open_pos:
                                if abs(price_now - p.price_open) < min_dist:
                                    too_close = True
                                    break
                        if too_close:
                            log(f"[MinDist] {symbol} price too close to open position - skipping")
                            continue

                signal = _best_signal(symbol, data, regime_type)
                if signal:
                    signal["_snapshot"] = _build_trade_snapshot(symbol, signal, metrics, spread_pts, symbol_params)
                    with DASHBOARD_LOCK:
                        DASHBOARD["symbols"][symbol]["active_strategy"] = signal["strategy"]
                    ok, val = execution_engine.execute(symbol, signal, max_pos=1)
                    if ok:
                        _dash_log(
                            f"EXEC {symbol} "
                            f"{'BUY' if signal['type'] == mt5.ORDER_TYPE_BUY else 'SELL'} "
                            f"lot={signal['lot']} strategy={signal['strategy']} "
                            f"regime={regime_type}"
                        )

            DASHBOARD["last_update"] = format_system_local_timestamp(time.time(), CONFIG, "%H:%M:%S")

        except Exception as e:
            log(f"[TradingLoop] ERROR: {e}")

        _TRADING_ITERATION_ACTIVE.clear()
        time.sleep(CONFIG["LOOP_DELAY"])


def _load_symbol_overrides_from_env():
    """On startup, read SYM_<SYMBOL>_<FIELD>=value entries from .env
    and populate CONFIG["SYMBOL_OVERRIDES"] so the hot-apply logic
    in trading_loop, RiskEngine and TrailEngine picks them up
    without requiring a dashboard save first.
    """
    overrides = load_symbol_overrides(CONFIG)
    if overrides:
        CONFIG["SYMBOL_OVERRIDES"] = overrides
        log(f"[Startup] Loaded symbol overrides for: {list(overrides.keys())}")


def _resolve_configured_symbol_names():
    """Repair legacy CL_OIL-style aliases using the exact names exposed by MT5."""
    available = [info.name for info in (mt5.symbols_get() or [])]
    configured = list(CONFIG.get("SYMBOLS", []))
    resolved = resolve_broker_symbol_names(configured, available)
    if resolved == configured:
        return
    CONFIG["SYMBOLS"] = resolved
    set_key(".env", "SYMBOLS", ",".join(resolved), quote_mode="never")
    log(f"[Startup] Corrected broker symbol names: {configured} -> {resolved}")


def start_trading() -> tuple[bool, str]:
    """Initialize MT5 and start the trading loop.
    Called either at startup (when .env exists) or via /api/start
    after the user fills in credentials through the dashboard.
    Returns (ok: bool, error_message: str).
    """
    try:
        mt5_client.initialize()
        _resolve_configured_symbol_names()
        _sync_config_from_env_if_changed(force=True)
        _load_symbol_overrides_from_env()
        _restore_signals_fired()
        threading.Thread(target=trading_loop, daemon=True).start()
        log("[Startup] Trading loop started")
        return True, ""
    except Exception as e:
        log(f"[Startup] Failed to start trading: {e}")
        return False, str(e)


def reconnect_mt5(credentials: dict) -> tuple[bool, str, dict]:
    """Switch the active MT5 account without starting another trading loop."""
    with _MT5_RECONNECT_LOCK:
        old_credentials = {
            "MT5_LOGIN": CONFIG.get("MT5_LOGIN", 0),
            "MT5_PASSWORD": CONFIG.get("MT5_PASSWORD", ""),
            "MT5_SERVER": CONFIG.get("MT5_SERVER", ""),
            "MT5_PATH": CONFIG.get("MT5_PATH", ""),
        }
        try:
            positions = mt5.positions_get() or []
            if positions:
                return False, (
                    f"Close the {len(positions)} open position(s) before switching MT5 accounts"
                ), {}
        except Exception:
            pass

        _MT5_RECONNECTING.set()
        deadline = time.time() + 30
        while _TRADING_ITERATION_ACTIVE.is_set() and time.time() < deadline:
            time.sleep(0.1)
        if _TRADING_ITERATION_ACTIVE.is_set():
            _MT5_RECONNECTING.clear()
            return False, "Trading loop did not become idle in time", {}

        candidate = {**old_credentials, **credentials}
        try:
            mt5.shutdown()
            test_config = {**CONFIG, **candidate}
            MT5Client(test_config).initialize()
            account = mt5.account_info()
            if account is None or int(account.login) != int(candidate["MT5_LOGIN"]):
                raise RuntimeError("MT5 connected to a different account than requested")
            CONFIG.update(candidate)
            _restore_signals_fired()
            with DASHBOARD_LOCK:
                DASHBOARD["symbols"].clear()
                DASHBOARD["trades"].clear()
                DASHBOARD["daily_pnl"] = 0.0
                DASHBOARD["open_pnl"] = 0.0
                DASHBOARD["open_positions"] = 0
            log(
                f"[MT5] Account switched to {account.login} "
                f"on {candidate['MT5_SERVER']}"
            )
            return True, "", {
                "login": int(account.login),
                "server": candidate["MT5_SERVER"],
            }
        except Exception as error:
            log(f"[MT5] Account switch failed: {error}")
            try:
                mt5.shutdown()
                MT5Client({**CONFIG, **old_credentials}).initialize()
                CONFIG.update(old_credentials)
                log(f"[MT5] Restored previous account {old_credentials['MT5_LOGIN']}")
            except Exception as restore_error:
                log(f"[MT5] Could not restore previous account: {restore_error}")
            return False, str(error), {}
        finally:
            _MT5_RECONNECTING.clear()


def _base_dir() -> str:
    """Return the directory where the bot/exe lives - works both frozen and normal."""
    import sys
    if getattr(sys, "frozen", False):
        return os.path.dirname(sys.executable)
    return os.path.dirname(os.path.abspath(__file__))


def _launch_viewer():
    import subprocess
    import sys
    viewer = os.path.join(_base_dir(), "NextGen Viewer.exe")
    if os.path.isfile(viewer):
        try:
            flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
            subprocess.Popen([viewer], creationflags=flags)
            log("[Startup] NextGen Viewer gestart")
        except Exception as e:
            log(f"[Startup] Kon NextGen Viewer niet starten: {e}")
    else:
        log("[Startup] NextGen Viewer.exe niet gevonden naast main.py")


if __name__ == "__main__":
    _dash_log("STARTING NEXTGEN SCALPER v2.20.2")
    port = CONFIG["DASHBOARD_PORT"]

    if os.path.exists(".env"):
        ok, err = start_trading()
        if not ok:
            log(f"[Startup] MT5 init failed: {err} - dashboard running in setup mode")
    else:
        log("[Startup] No .env found - running in setup mode. Open the dashboard to configure.")

    log(f"Dashboard -> http://localhost:{port}")
    _launch_viewer()
    serve(app, host="0.0.0.0", port=port)




