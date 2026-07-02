import time
import threading

# Global lock — acquire before reading or writing DASHBOARD from any thread.
# Usage:
#   with DASHBOARD_LOCK:
#       DASHBOARD["signals_fired"] += 1
DASHBOARD_LOCK = threading.Lock()

DASHBOARD = {
    # Account
    "equity":          0.0,
    "balance":         0.0,
    "open_positions":  0,
    "daily_pnl":       0.0,
    "open_pnl":        0.0,
    "signals_fired":   0,
    "trail_updates":   0,
    "status":          "RUNNING",
    "start_time":      time.time(),
    "last_update":     None,

    # Per-symbol live data
    "symbols": {},

    # Last 50 executed trades
    "trades": [],

    # Activity log (newest first, capped at 200)
    "log": [],

    # Portfolio risk gate
    "risk_halt":        False,
    "risk_halt_reason": "",

    # Symbols the user has manually disabled via the dashboard toggle
    "disabled_symbols": set(),
}
