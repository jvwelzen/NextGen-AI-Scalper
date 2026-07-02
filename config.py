import os
from dotenv import load_dotenv
from settings_schema import load_config_values

load_dotenv()

CONFIG = {
    "MT5_LOGIN":    int(os.getenv("MT5_LOGIN", 0)),
    "MT5_PASSWORD": os.getenv("MT5_PASSWORD", ""),
    "MT5_SERVER":   os.getenv("MT5_SERVER", ""),
    "MT5_PATH":     os.getenv("MT5_PATH", ""),
    "LOCAL_TIMEZONE": os.getenv("LOCAL_TIMEZONE", "Europe/Amsterdam"),
    "TRADING_DAY_RESET_TIME": os.getenv("TRADING_DAY_RESET_TIME", "23:00"),
    "SESSION_TIME_MODE": os.getenv("SESSION_TIME_MODE", "local"),
    "BROKER_UTC_OFFSET_HOURS": float(os.getenv("BROKER_UTC_OFFSET_HOURS", "0")),
    "DAILY_RESET_HOUR":  int(os.getenv("DAILY_RESET_HOUR", "0")),
    "SYMBOLS":      os.getenv("SYMBOLS", "EURUSD,GBPUSD,USDJPY,XAUUSD,XAGUSD").split(","),
    "MAGIC":        int(os.getenv("MAGIC", "20260616")),
    "LOOP_DELAY":   int(os.getenv("LOOP_DELAY", "5")),

    # -- Second position rules -------------------------------------
    # SECOND_POS_MIN_PROFIT_PCT - each existing position must have profit of at
    #   least this % of its initial risk (SL distance x lot x contract size)
    #   before a 2nd position is allowed.  E.g. 10 = 10% of risk in profit.
    #   Set to 0 to disable the threshold entirely.
    "SECOND_POS_MIN_PROFIT_PCT": float(os.getenv("SECOND_POS_MIN_PROFIT_PCT", "25.0")),

    # -- Trading Sessions ------------------------------------------
    "SESSION_LONDON_ENABLED": os.getenv("SESSION_LONDON_ENABLED", "true").lower() == "true",
    "SESSION_LONDON_START":   int(os.getenv("SESSION_LONDON_START",  "13")),
    "SESSION_LONDON_END":     int(os.getenv("SESSION_LONDON_END",   "15")),
    "SESSION_NEWYORK_ENABLED": os.getenv("SESSION_NEWYORK_ENABLED", "true").lower() == "true",
    "SESSION_NEWYORK_START":  int(os.getenv("SESSION_NEWYORK_START", "15")),
    "SESSION_NEWYORK_END":    int(os.getenv("SESSION_NEWYORK_END",  "21")),
    "SESSION_ASIA_ENABLED":   os.getenv("SESSION_ASIA_ENABLED", "true").lower() == "true",
    "SESSION_ASIA_START":     int(os.getenv("SESSION_ASIA_START",   "2")),
    "SESSION_ASIA_END":       int(os.getenv("SESSION_ASIA_END",     "4")),

    # -- Portfolio Risk Limits -------------------------------------
    "PORTFOLIO_RISK_ENABLED":        os.getenv("PORTFOLIO_RISK_ENABLED", "true").lower() == "true",
    "PORTFOLIO_MAX_DAILY_LOSS_PCT":  float(os.getenv("PORTFOLIO_MAX_DAILY_LOSS_PCT",  "100.0")),
    "PORTFOLIO_MAX_DAILY_PROFIT_PCT": float(os.getenv("PORTFOLIO_MAX_DAILY_PROFIT_PCT", "30.0")),
    "PORTFOLIO_MAX_DRAWDOWN_PCT":    float(os.getenv("PORTFOLIO_MAX_DRAWDOWN_PCT",    "25.0")),
    "PORTFOLIO_MAX_OPEN_RISK_PCT":   float(os.getenv("PORTFOLIO_MAX_OPEN_RISK_PCT",   "25.0")),
    "PORTFOLIO_MAX_DAILY_TRADES":    int(os.getenv("PORTFOLIO_MAX_DAILY_TRADES",      "200")),

    # Runner trailing is always enabled. Per-symbol trigger, step and
    # break-even behavior are configured in Symbol Manager.
    "TRAIL_ENABLED": True,

    # -- Webserver -------------------------------------------------
    "DASHBOARD_PORT":        int(os.getenv("DASHBOARD_PORT", "5001")),

    # Legacy P&L guard and old partial-TP switches are intentionally inert.
    # The active replacement is OPEN_PROFIT_LOCK_* plus AI basket TP1/TP2/TP3.
    "PNL_GUARD_ENABLED":       False,
    "PNL_GUARD_INTERVAL_SECS": 300,
    "PNL_GUARD_DEEP_PCT":      1.0,
    "PNL_GUARD_CLOSE_LIGHT":   0.50,
    "PNL_GUARD_CLOSE_DEEP":    0.75,
    "PNL_GUARD_MIN_NET_GAIN":  1.0,
    "PNL_GUARD_LOCKIN_ENABLED":      False,
    "PNL_GUARD_LOCKIN_MIN_PROFIT":   5.0,
    "PNL_GUARD_LOCKIN_FRACTION":     0.5,
    "PNL_GUARD_LOCKIN_INTERVAL_SECS": 60,
    "OPEN_PROFIT_LOCK_ENABLED":       os.getenv("OPEN_PROFIT_LOCK_ENABLED", "true").lower() == "true",
    "OPEN_PROFIT_LOCK_INTERVAL_SECS": int(os.getenv("OPEN_PROFIT_LOCK_INTERVAL_SECS", "300")),
    "OPEN_PROFIT_LOCK_MIN_PROFIT":    float(os.getenv("OPEN_PROFIT_LOCK_MIN_PROFIT", "10.0")),
    "OPEN_PROFIT_LOCK_FRACTION":      float(os.getenv("OPEN_PROFIT_LOCK_FRACTION", "0.25")),
    "OPEN_PROFIT_LOCK_MIN_NET_GAIN":  float(os.getenv("OPEN_PROFIT_LOCK_MIN_NET_GAIN", "5.0")),
    "OPEN_PROFIT_LOCK_FAST_ENABLED":       os.getenv("OPEN_PROFIT_LOCK_FAST_ENABLED", "true").lower() == "true",
    "OPEN_PROFIT_LOCK_FAST_INTERVAL_SECS": int(os.getenv("OPEN_PROFIT_LOCK_FAST_INTERVAL_SECS", "60")),
    "OPEN_PROFIT_LOCK_FAST_MIN_PROFIT":    float(os.getenv("OPEN_PROFIT_LOCK_FAST_MIN_PROFIT", "5.0")),
    "OPEN_PROFIT_LOCK_FAST_FRACTION":      float(os.getenv("OPEN_PROFIT_LOCK_FAST_FRACTION", "0.50")),
    "OPEN_PROFIT_LOCK_FAST_MIN_NET_GAIN":  float(os.getenv("OPEN_PROFIT_LOCK_FAST_MIN_NET_GAIN", "5.0")),
    "OPEN_PNL_BASKET_GUARD_ENABLED":       os.getenv("OPEN_PNL_BASKET_GUARD_ENABLED", "false").lower() == "true",
    "OPEN_PNL_BASKET_GUARD_TARGET":        float(os.getenv("OPEN_PNL_BASKET_GUARD_TARGET", "150.0")),
    "OPEN_PNL_BASKET_GUARD_COOLDOWN_SECS": int(os.getenv("OPEN_PNL_BASKET_GUARD_COOLDOWN_SECS", "300")),
    "DEFAULT_PARTIAL_TP_ENABLED": False,
}

CONFIG.update(load_config_values(os.environ))


def reload_config(environ=None):
    """Reload every runtime setting from a mapping while preserving CONFIG identity."""
    source = os.environ if environ is None else environ

    def value(key, default=""):
        return source.get(key, default)

    refreshed = {
        "MT5_LOGIN": int(value("MT5_LOGIN", 0)),
        "MT5_PASSWORD": value("MT5_PASSWORD", ""),
        "MT5_SERVER": value("MT5_SERVER", ""),
        "MT5_PATH": value("MT5_PATH", ""),
        "LOCAL_TIMEZONE": value("LOCAL_TIMEZONE", "Europe/Amsterdam"),
        "TRADING_DAY_RESET_TIME": value("TRADING_DAY_RESET_TIME", "23:00"),
        "SESSION_TIME_MODE": value("SESSION_TIME_MODE", "local"),
        "BROKER_UTC_OFFSET_HOURS": float(value("BROKER_UTC_OFFSET_HOURS", "0")),
        "DAILY_RESET_HOUR": int(value("DAILY_RESET_HOUR", "0")),
        "SYMBOLS": [item.strip() for item in value(
            "SYMBOLS", "EURUSD,GBPUSD,USDJPY,XAUUSD,XAGUSD"
        ).split(",") if item.strip()],
        "MAGIC": int(value("MAGIC", "20260616")),
        "LOOP_DELAY": int(value("LOOP_DELAY", "5")),
        "SECOND_POS_MIN_PROFIT_PCT": float(value("SECOND_POS_MIN_PROFIT_PCT", "25.0")),
        "SESSION_LONDON_ENABLED": value("SESSION_LONDON_ENABLED", "true").lower() == "true",
        "SESSION_LONDON_START": int(value("SESSION_LONDON_START", "13")),
        "SESSION_LONDON_END": int(value("SESSION_LONDON_END", "15")),
        "SESSION_NEWYORK_ENABLED": value("SESSION_NEWYORK_ENABLED", "true").lower() == "true",
        "SESSION_NEWYORK_START": int(value("SESSION_NEWYORK_START", "15")),
        "SESSION_NEWYORK_END": int(value("SESSION_NEWYORK_END", "21")),
        "SESSION_ASIA_ENABLED": value("SESSION_ASIA_ENABLED", "true").lower() == "true",
        "SESSION_ASIA_START": int(value("SESSION_ASIA_START", "2")),
        "SESSION_ASIA_END": int(value("SESSION_ASIA_END", "4")),
        "PORTFOLIO_RISK_ENABLED": value("PORTFOLIO_RISK_ENABLED", "true").lower() == "true",
        "PORTFOLIO_MAX_DAILY_LOSS_PCT": float(value("PORTFOLIO_MAX_DAILY_LOSS_PCT", "100.0")),
        "PORTFOLIO_MAX_DAILY_PROFIT_PCT": float(value("PORTFOLIO_MAX_DAILY_PROFIT_PCT", "30.0")),
        "PORTFOLIO_MAX_DRAWDOWN_PCT": float(value("PORTFOLIO_MAX_DRAWDOWN_PCT", "25.0")),
        "PORTFOLIO_MAX_OPEN_RISK_PCT": float(value("PORTFOLIO_MAX_OPEN_RISK_PCT", "25.0")),
        "PORTFOLIO_MAX_DAILY_TRADES": int(value("PORTFOLIO_MAX_DAILY_TRADES", "200")),
        "TRAIL_ENABLED": True,
        "DASHBOARD_PORT": int(value("DASHBOARD_PORT", "5001")),
        "PNL_GUARD_ENABLED": False,
        "PNL_GUARD_INTERVAL_SECS": 300,
        "PNL_GUARD_DEEP_PCT": 1.0,
        "PNL_GUARD_CLOSE_LIGHT": 0.50,
        "PNL_GUARD_CLOSE_DEEP": 0.75,
        "PNL_GUARD_MIN_NET_GAIN": 1.0,
        "PNL_GUARD_LOCKIN_ENABLED": False,
        "PNL_GUARD_LOCKIN_MIN_PROFIT": 5.0,
        "PNL_GUARD_LOCKIN_FRACTION": 0.5,
        "PNL_GUARD_LOCKIN_INTERVAL_SECS": 60,
        "OPEN_PROFIT_LOCK_ENABLED": value("OPEN_PROFIT_LOCK_ENABLED", "true").lower() == "true",
        "OPEN_PROFIT_LOCK_INTERVAL_SECS": int(value("OPEN_PROFIT_LOCK_INTERVAL_SECS", "300")),
        "OPEN_PROFIT_LOCK_MIN_PROFIT": float(value("OPEN_PROFIT_LOCK_MIN_PROFIT", "10.0")),
        "OPEN_PROFIT_LOCK_FRACTION": float(value("OPEN_PROFIT_LOCK_FRACTION", "0.25")),
        "OPEN_PROFIT_LOCK_MIN_NET_GAIN": float(value("OPEN_PROFIT_LOCK_MIN_NET_GAIN", "5.0")),
        "OPEN_PROFIT_LOCK_FAST_ENABLED": value("OPEN_PROFIT_LOCK_FAST_ENABLED", "true").lower() == "true",
        "OPEN_PROFIT_LOCK_FAST_INTERVAL_SECS": int(value("OPEN_PROFIT_LOCK_FAST_INTERVAL_SECS", "60")),
        "OPEN_PROFIT_LOCK_FAST_MIN_PROFIT": float(value("OPEN_PROFIT_LOCK_FAST_MIN_PROFIT", "5.0")),
        "OPEN_PROFIT_LOCK_FAST_FRACTION": float(value("OPEN_PROFIT_LOCK_FAST_FRACTION", "0.50")),
        "OPEN_PROFIT_LOCK_FAST_MIN_NET_GAIN": float(value("OPEN_PROFIT_LOCK_FAST_MIN_NET_GAIN", "5.0")),
        "OPEN_PNL_BASKET_GUARD_ENABLED": value("OPEN_PNL_BASKET_GUARD_ENABLED", "false").lower() == "true",
        "OPEN_PNL_BASKET_GUARD_TARGET": float(value("OPEN_PNL_BASKET_GUARD_TARGET", "150.0")),
        "OPEN_PNL_BASKET_GUARD_COOLDOWN_SECS": int(value("OPEN_PNL_BASKET_GUARD_COOLDOWN_SECS", "300")),
        "DEFAULT_PARTIAL_TP_ENABLED": False,
    }
    refreshed.update(load_config_values(source))
    CONFIG.clear()
    CONFIG.update(refreshed)
    return CONFIG
