"""
PnlGuard — Today P&L recovery by partially closing winning positions.

Logic
─────
When today's **closed** P&L is negative the guard looks for open positions
that are currently in profit and closes a portion of them to recover
some of the day's loss.  Open (unrealised) P&L is intentionally ignored
so that floating losses do not trigger the guard.

Profit Lock-in
──────────────
In addition to the standard guard, a separate "lock-in" pass runs when
today's closed P&L is negative AND an open position's floating profit
exceeds PNL_GUARD_LOCKIN_MIN_PROFIT (default $5).  A fraction of that
position is closed immediately to bank the gain before the market turns.
This prevents the common scenario where a healthy floating profit melts
away and closes at break-even or a loss while the day is already red.

Lock-in respects its own interval (PNL_GUARD_LOCKIN_INTERVAL_SECS) so
it can act more frequently than the main guard.

Severity tiers (based on daily loss as % of balance):
  Light  (0 – PNL_GUARD_DEEP_PCT %)  → close PNL_GUARD_CLOSE_LIGHT % of the lot
  Deep   (> PNL_GUARD_DEEP_PCT %)    → close PNL_GUARD_CLOSE_DEEP  % of the lot

Minimum secured profit
──────────────────────
A partial close is only executed when the expected profit on the portion
being closed is above the configured minimum gain. The bot no longer adds
its own estimated cost model here; MT5 deal history is the source of truth
for realised P&L.

Cadence
───────
The guard runs at most once every PNL_GUARD_INTERVAL_SECS seconds so it
doesn't spam the broker.  After acting on one position it stops for that
interval — one action at a time.

Config keys (.env / CONFIG)
────────────────────────────
  PNL_GUARD_ENABLED              true / false          (default: false)
  PNL_GUARD_INTERVAL_SECS        seconds between runs  (default: 300)
  PNL_GUARD_DEEP_PCT             % loss threshold for deep tier (default: 1.0)
  PNL_GUARD_CLOSE_LIGHT          fraction to close in light tier (default: 0.50)
  PNL_GUARD_CLOSE_DEEP           fraction to close in deep tier  (default: 0.75)
  PNL_GUARD_MIN_NET_GAIN         min $ profit to secure (default: 1.0)

  PNL_GUARD_LOCKIN_ENABLED       true / false          (default: false)
  PNL_GUARD_LOCKIN_MIN_PROFIT    min $ floating profit to trigger lock-in (default: 5.0)
  PNL_GUARD_LOCKIN_FRACTION      fraction to close for lock-in (default: 0.50)
  PNL_GUARD_LOCKIN_INTERVAL_SECS seconds between lock-in runs  (default: 60)
"""

import time
import json
import os
import MetaTrader5 as mt5
from logger import log
from trade_excursion import record_event
from dashboard_state import DASHBOARD, DASHBOARD_LOCK
from daytime import format_system_local_timestamp, history_query_window, timestamp_in_trading_day

_COOLDOWN_FILE = "data/cooldown_locks.json"


class PnlGuard:

    def __init__(self, config):
        self.config = config
        self._last_run: float = 0.0
        self._last_lockin_run: float = 0.0
        self._last_open_profit_run: float = 0.0
        self._last_open_profit_fast_run: float = 0.0
        self._last_open_pnl_basket_run: float = 0.0

    # ── public ────────────────────────────────────────────────────
    def run(self):
        """Call once per trading loop iteration."""
        now = time.time()

        # Main guard (partial close best winner)
        if self.config.get("PNL_GUARD_ENABLED", False):
            interval = self.config.get("PNL_GUARD_INTERVAL_SECS", 300)
            if now - self._last_run >= interval:
                self._last_run = now
                self._check()

        # ── Profit lock-in (bank floating gains before they evaporate) ─
        if self.config.get("PNL_GUARD_LOCKIN_ENABLED", False):
            lockin_interval = self.config.get("PNL_GUARD_LOCKIN_INTERVAL_SECS", 60)
            if now - self._last_lockin_run >= lockin_interval:
                self._last_lockin_run = now
                self._check_lockin()

        if self.config.get("OPEN_PNL_BASKET_GUARD_ENABLED", False):
            interval = self.config.get("OPEN_PNL_BASKET_GUARD_COOLDOWN_SECS", 300)
            if now - self._last_open_pnl_basket_run >= interval:
                self._last_open_pnl_basket_run = now
                if self._check_open_pnl_basket_guard():
                    return

        # Open profit lock: protects larger floating winners regardless of
        # closed day P&L. It never closes losing positions.
        open_profit_acted = False
        if self.config.get("OPEN_PROFIT_LOCK_ENABLED", False):
            interval = self.config.get("OPEN_PROFIT_LOCK_INTERVAL_SECS", 300)
            if now - self._last_open_profit_run >= interval:
                self._last_open_profit_run = now
                open_profit_acted = self._check_open_profit_lock("LOCK")

        if not open_profit_acted and self.config.get("OPEN_PROFIT_LOCK_FAST_ENABLED", False):
            interval = self.config.get("OPEN_PROFIT_LOCK_FAST_INTERVAL_SECS", 60)
            if now - self._last_open_profit_fast_run >= interval:
                self._last_open_profit_fast_run = now
                self._check_open_profit_lock("FAST")

    # ── private ───────────────────────────────────────────────────
    def _get_daily_pnl_and_balance(self):
        # Calculate daily P&L using the same date-string method as the dashboard
        # so the guard triggers on exactly the number the user sees on screen.
        try:
            date_from, date_to = history_query_window(self.config)
            all_deals = mt5.history_deals_get(date_from, date_to) or []
            daily_total = 0.0
            for deal in all_deals:
                if deal.entry in (1, 2) and timestamp_in_trading_day(deal.time, self.config):
                    daily_total += deal.profit
            daily_pnl = round(daily_total, 2)
        except Exception:
            with DASHBOARD_LOCK:
                daily_pnl = DASHBOARD.get("daily_pnl", 0.0)
        with DASHBOARD_LOCK:
            balance = DASHBOARD.get("balance", 1.0) or 1.0
        return daily_pnl, balance

    def _check(self):
        try:
            daily_pnl, balance = self._get_daily_pnl_and_balance()

            # Only trigger on closed P&L — open positions are excluded
            if daily_pnl >= 0:
                return  # closed P&L is positive, nothing to do

            # How deep are we as % of balance?
            loss_pct = abs(daily_pnl) / balance * 100
            deep_pct = self.config.get("PNL_GUARD_DEEP_PCT", 1.0)

            if loss_pct >= deep_pct:
                close_fraction = self.config.get("PNL_GUARD_CLOSE_DEEP", 0.75)
                tier = "DEEP"
            else:
                close_fraction = self.config.get("PNL_GUARD_CLOSE_LIGHT", 0.50)
                tier = "LIGHT"

            min_net = self.config.get("PNL_GUARD_MIN_NET_GAIN", 1.0)
            magic   = self.config.get("MAGIC", 0)

            # ── Gather our winning positions, sorted best profit first ──
            positions = mt5.positions_get() or []
            winners = [
                p for p in positions
                if p.magic == magic and p.profit > 0
            ]
            if not winners:
                return

            winners.sort(key=lambda p: p.profit, reverse=True)

            for pos in winners:
                acted = self._partial_close(pos, close_fraction, min_net, tier, abs(daily_pnl))
                if acted:
                    break  # one action per interval

        except Exception as e:
            log(f"[PnlGuard] error: {e}")

    def _check_lockin(self):
        """
        Lock in floating profits when today's closed P&L is negative.
        Targets any open position whose profit >= PNL_GUARD_LOCKIN_MIN_PROFIT,
        closing a fraction to bank the gain before the market can take it back.
        """
        try:
            daily_pnl, balance = self._get_daily_pnl_and_balance()

            # Only act when the day is red on closed trades
            if daily_pnl >= 0:
                return

            min_profit = self.config.get("PNL_GUARD_LOCKIN_MIN_PROFIT", 5.0)
            fraction   = self.config.get("PNL_GUARD_LOCKIN_FRACTION",   0.50)
            min_net    = self.config.get("PNL_GUARD_MIN_NET_GAIN",       1.0)
            magic      = self.config.get("MAGIC", 0)

            positions = mt5.positions_get() or []
            candidates = [
                p for p in positions
                if p.magic == magic and p.profit >= min_profit
            ]
            if not candidates:
                return False

            # Act on the single most profitable candidate
            candidates.sort(key=lambda p: p.profit, reverse=True)
            best = candidates[0]

            acted = self._partial_close(best, fraction, min_net, "LOCK-IN", abs(daily_pnl))
            if acted:
                log(
                    f"[PnlGuard] Lock-in triggered on {best.symbol} "
                    f"profit=${best.profit:.2f} (threshold=${min_profit:.2f}) "
                    f"while day is -${abs(daily_pnl):.2f}"
                )

        except Exception as e:
            log(f"[PnlGuard] lock-in error: {e}")

    def _check_open_profit_lock(self, tier: str):
        """
        Bank part of a large floating winner without looking at closed P&L.
        The normal and fast tiers use separate thresholds, fractions and
        intervals. Only profitable positions can qualify.
        """
        try:
            prefix = "OPEN_PROFIT_LOCK_FAST" if tier == "FAST" else "OPEN_PROFIT_LOCK"
            min_profit = self.config.get(f"{prefix}_MIN_PROFIT", 25.0 if tier == "FAST" else 10.0)
            fraction = self.config.get(f"{prefix}_FRACTION", 0.50 if tier == "FAST" else 0.25)
            min_net = self.config.get(f"{prefix}_MIN_NET_GAIN", 1.0)
            magic = self.config.get("MAGIC", 0)

            positions = mt5.positions_get() or []
            candidates = [
                p for p in positions
                if p.magic == magic and p.profit >= min_profit
            ]
            if not candidates:
                return

            candidates.sort(key=lambda p: p.profit, reverse=True)
            best = candidates[0]
            acted = self._partial_close(
                best,
                fraction,
                min_net,
                f"OPEN-{tier}",
                0.0,
                event_name="open_profit_lock",
                comment_prefix="ProfitLock",
                message_prefix="OPEN PROFIT LOCK",
            )
            if acted:
                log(
                    f"[PnlGuard] Open profit lock {tier} on {best.symbol} "
                    f"profit=${best.profit:.2f} threshold=${min_profit:.2f}"
                )
            return acted

        except Exception as e:
            log(f"[PnlGuard] open profit lock error: {e}")
            return False

    def _check_open_pnl_basket_guard(self) -> bool:
        """
        Close every open bot position once total floating P&L reaches the
        configured basket target, then lock all symbols for a cooldown period.
        """
        try:
            target = float(self.config.get("OPEN_PNL_BASKET_GUARD_TARGET", 150.0))
            if target <= 0:
                return False

            magic = self.config.get("MAGIC", 0)
            positions = [
                p for p in (mt5.positions_get() or [])
                if getattr(p, "magic", 0) == magic
            ]
            if not positions:
                return False

            total_pnl = round(sum(float(getattr(p, "profit", 0.0)) for p in positions), 2)
            if total_pnl < target:
                return False

            closed = 0
            failed = 0
            for pos in sorted(positions, key=lambda p: p.profit):
                if self._close_position_full(pos, "OpenPnlBasket"):
                    closed += 1
                else:
                    failed += 1

            cooldown = int(self.config.get("OPEN_PNL_BASKET_GUARD_COOLDOWN_SECS", 300))
            self._set_entry_cooldown(cooldown)
            msg = (
                f"OPEN P&L BASKET GUARD closed {closed}/{len(positions)} positions "
                f"at floating P&L ${total_pnl:.2f} (target ${target:.2f}); "
                f"cooldown {cooldown}s"
            )
            if failed:
                msg += f"; failed {failed}"
            log(msg)
            with DASHBOARD_LOCK:
                entry = {"time": format_system_local_timestamp(time.time(), self.config, "%H:%M:%S"), "msg": msg}
                DASHBOARD["log"].insert(0, entry)
                if len(DASHBOARD["log"]) > 500:
                    DASHBOARD["log"] = DASHBOARD["log"][:500]
            return closed > 0

        except Exception as e:
            log(f"[PnlGuard] open P&L basket guard error: {e}")
            return False

    def _set_entry_cooldown(self, cooldown_secs: int):
        try:
            now = time.time()
            entry_cooldown = int(self.config.get("ENTRY_COOLDOWN_SECS", 300))
            lock_timestamp = now - entry_cooldown + max(0, int(cooldown_secs))
            symbols = [s.strip() for s in self.config.get("SYMBOLS", []) if str(s).strip()]
            locks = {}
            try:
                with open(_COOLDOWN_FILE, "r", encoding="utf-8") as f:
                    raw = json.load(f)
                    if isinstance(raw, dict):
                        locks.update(raw)
            except (FileNotFoundError, ValueError):
                pass
            for symbol in symbols:
                locks[symbol] = lock_timestamp
            os.makedirs("data", exist_ok=True)
            tmp = _COOLDOWN_FILE + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(locks, f)
            os.replace(tmp, _COOLDOWN_FILE)
            self._last_open_pnl_basket_run = now
        except Exception as e:
            log(f"[PnlGuard] cooldown write failed: {e}")

    def _close_position_full(self, pos, comment_prefix: str) -> bool:
        try:
            tick = mt5.symbol_info_tick(pos.symbol)
            if tick is None:
                return False

            is_buy = (pos.type == mt5.ORDER_TYPE_BUY)
            close_type = mt5.ORDER_TYPE_SELL if is_buy else mt5.ORDER_TYPE_BUY
            close_price = tick.bid if is_buy else tick.ask
            request = {
                "action": mt5.TRADE_ACTION_DEAL,
                "symbol": pos.symbol,
                "volume": pos.volume,
                "type": close_type,
                "position": pos.ticket,
                "price": close_price,
                "deviation": int(self.config.get("PROTECTIVE_CLOSE_DEVIATION_POINTS", 10)),
                "magic": self.config.get("MAGIC", 0),
                "comment": f"NEXTGEN:{comment_prefix}",
                "type_time": mt5.ORDER_TIME_GTC,
                "type_filling": mt5.ORDER_FILLING_IOC,
            }
            result = mt5.order_send(request)
            retcode = result.retcode if result else -1
            if retcode == mt5.TRADE_RETCODE_DONE:
                record_event(
                    pos.ticket,
                    "open_pnl_basket_guard",
                    volume=pos.volume,
                    secured_profit=round(pos.profit, 2),
                    estimated_gross=round(pos.profit, 2),
                )
                return True
            log(f"[PnlGuard] basket close failed {pos.symbol} ticket={pos.ticket} retcode={retcode}")
            return False
        except Exception as e:
            log(f"[PnlGuard] basket close error {getattr(pos, 'symbol', '?')}: {e}")
            return False

    def _partial_close(self, pos, fraction: float, min_net: float,
                       tier: str, deficit: float, event_name: str = "pnl_guard",
                       comment_prefix: str = "PnlGuard",
                       message_prefix: str = "PNL GUARD") -> bool:
        """
        Attempt a partial close of `pos`.
        Returns True if the order was sent successfully.
        """
        try:
            info = mt5.symbol_info(pos.symbol)
            if info is None:
                return False

            lot_step = info.volume_step if info.volume_step > 0 else 0.01
            vol_min  = info.volume_min  if info.volume_min  > 0 else lot_step

            # How much to close (rounded down to lot step)
            raw_close = pos.volume * fraction
            steps     = int(raw_close / lot_step)
            close_vol = round(steps * lot_step, 10)
            close_vol = round(max(vol_min, min(pos.volume, close_vol)), 2)

            if close_vol <= 0:
                return False

            profit_per_lot  = pos.profit / pos.volume if pos.volume > 0 else 0.0
            tick = mt5.symbol_info_tick(pos.symbol)
            if tick is None:
                return False

            expected_profit = profit_per_lot * close_vol
            secured_gain = expected_profit

            if secured_gain < min_net:
                log(
                    f"[PnlGuard] {pos.symbol} ticket={pos.ticket} "
                    f"skip - profit ${secured_gain:.2f} < min ${min_net:.2f}"
                )
                return False

            is_buy      = (pos.type == mt5.ORDER_TYPE_BUY)
            close_type  = mt5.ORDER_TYPE_SELL if is_buy else mt5.ORDER_TYPE_BUY
            close_price = tick.bid if is_buy else tick.ask

            request = {
                "action":       mt5.TRADE_ACTION_DEAL,
                "symbol":       pos.symbol,
                "volume":       close_vol,
                "type":         close_type,
                "position":     pos.ticket,
                "price":        close_price,
                "deviation":    int(self.config.get("PROTECTIVE_CLOSE_DEVIATION_POINTS", 10)),
                "magic":        self.config.get("MAGIC", 0),
                "comment":      f"NEXTGEN:{comment_prefix}:{tier}",
                "type_time":    mt5.ORDER_TIME_GTC,
                "type_filling": mt5.ORDER_FILLING_IOC,
            }

            result  = mt5.order_send(request)
            retcode = result.retcode if result else -1

            if retcode == mt5.TRADE_RETCODE_DONE:
                record_event(
                    pos.ticket,
                    event_name,
                    tier=tier,
                    volume=close_vol,
                    secured_profit=round(secured_gain, 2),
                    estimated_gross=round(expected_profit, 2),
                )
                direction = "BUY" if is_buy else "SELL"
                if event_name == "open_profit_lock":
                    msg = (
                        f"{message_prefix} [{tier}] secured {pos.symbol} "
                        f"{direction} {close_vol} lot "
                        f"(was {pos.volume}) - profit ~${secured_gain:.2f} "
                        f"| floating profit ${pos.profit:.2f}"
                    )
                else:
                    msg = (
                        f"{message_prefix} [{tier}] partial close {pos.symbol} "
                        f"{direction} {close_vol} lot "
                        f"(was {pos.volume}) - "
                        f"profit ~${secured_gain:.2f} "
                        f"| day deficit ${deficit:.2f}"
                    )
                log(msg)
                with DASHBOARD_LOCK:
                    entry = {"time": format_system_local_timestamp(time.time(), self.config, "%H:%M:%S"), "msg": msg}
                    DASHBOARD["log"].insert(0, entry)
                    if len(DASHBOARD["log"]) > 500:
                        DASHBOARD["log"] = DASHBOARD["log"][:500]
                return True
            else:
                log(
                    f"[PnlGuard] {pos.symbol} ticket={pos.ticket} "
                    f"partial close failed retcode={retcode}"
                )
                return False

        except Exception as e:
            log(f"[PnlGuard] _partial_close error: {e}")
            return False
