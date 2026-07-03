"""
TrailEngine â€” ATR-based trailing stop-loss manager.

How it works
â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€
Every trading loop tick, TrailEngine fetches all open positions that
were placed by this bot (identified by MAGIC number).  For each position
it calculates the ideal trailing SL:

    BUY  â†’ new_sl = current_bid  - atr * TRAIL_ATR_MULTIPLIER
    SELL â†’ new_sl = current_ask  + atr * TRAIL_ATR_MULTIPLIER

The new SL is only sent to the broker when ALL of these are true:

  1. It improves the existing SL (moves in profit direction).
  2. The improvement is at least TRAIL_STEP_ATR * ATR (avoids spam-modifying
     on every tick for tiny moves â€” most brokers throttle rapid modifications).
  3. The position is at least MIN_PROFIT_ATR * ATR in profit before trailing
     starts (so we don't immediately cut a trade that just opened slightly
     negative).

Config keys (all in .env / CONFIG)
â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€
  TRAIL_ENABLED          true / false          (default: true)
  TRAIL_ATR_MULTIPLIER   SL distance in ATR    (default: 1.5)
  TRAIL_STEP_ATR         min ATR move to update (default: 0.3)
  TRAIL_MIN_PROFIT_ATR   profit needed before trailing starts (default: 0.5)
"""

import json
import os
import time
import MetaTrader5 as mt5
from ai_basket_state import load_ai_baskets, save_ai_baskets
from logger import log
from dashboard_state import DASHBOARD, DASHBOARD_LOCK
from symbol_manager import trade_params
from trade_excursion import record_event

# File that persists partial-TP ticket IDs across restarts.
# Stored next to the bot so no path config is needed.
_PARTIAL_TP_STATE_FILE = "data/partial_tp_done.json"
_COOLDOWN_FILE = "data/cooldown_locks.json"


def _load_partial_tp_state() -> dict:
    """Load partial-TP state: {ticket_id: highest_level_done}  e.g. {123: 1, 456: 2}.
    Legacy list format (all TP1) is handled transparently.
    """
    try:
        with open(_PARTIAL_TP_STATE_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)
            if isinstance(data, list):          # legacy: treat as TP1 done
                return {int(t): 1 for t in data}
            return {int(k): int(v) for k, v in data.items()}
    except (FileNotFoundError, ValueError, KeyError):
        return {}


def _save_partial_tp_state(state: dict):
    """Persist the partial-TP state dict atomically."""
    try:
        os.makedirs("data", exist_ok=True)
        tmp = _PARTIAL_TP_STATE_FILE + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump({str(k): v for k, v in state.items()}, f)
        os.replace(tmp, _PARTIAL_TP_STATE_FILE)
    except Exception as e:
        log(f"[PartialTP] WARNING â€” could not save state file: {e}")


def _set_entry_cooldown(symbol: str, config: dict):
    """Start an entry cooldown for a symbol after its AI basket is complete."""
    try:
        symbol = str(symbol or "").strip()
        cooldown_secs = int(config.get("ENTRY_COOLDOWN_SECS", 300) or 0)
        if not symbol or cooldown_secs <= 0:
            return

        now = time.time()
        locks = {}
        try:
            with open(_COOLDOWN_FILE, "r", encoding="utf-8") as f:
                raw = json.load(f)
                if isinstance(raw, dict):
                    locks.update(raw)
        except (FileNotFoundError, ValueError):
            pass

        existing = float(locks.get(symbol, 0.0) or 0.0)
        locks[symbol] = max(existing, now)

        os.makedirs("data", exist_ok=True)
        tmp = _COOLDOWN_FILE + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(locks, f)
        os.replace(tmp, _COOLDOWN_FILE)
        log(f"[AI Basket] {symbol} basket complete cooldown {cooldown_secs}s")
    except Exception as e:
        log(f"[AI Basket] cooldown write failed for {symbol}: {e}")


class TrailEngine:

    # Minimum seconds between SL-modify requests for the same ticket.
    # Brokers typically enforce ~5-10 s per position; 8 s avoids retcode 10016.
    TRAIL_COOLDOWN_SECS = 30

    def __init__(self, config, market_cache):
        self.config            = config
        self.market_cache      = market_cache
        # Load from disk so partial-TP state survives bot restarts.
        # In-memory only is fine for tests (they construct a fresh instance).
        self._partial_tp_done: dict = _load_partial_tp_state()
        # Per-ticket last-modify timestamp to throttle SL updates (avoid rc=10016)
        self._last_trail_time: dict = {}
        if self._partial_tp_done:
            log(f"[Trail] Loaded {len(self._partial_tp_done)} partial-TP tickets from disk")

    # â”€â”€ public â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€
    def run(self):
        """Call once per trading loop iteration."""
        if not self.config.get("TRAIL_ENABLED", True):
            return

        positions = mt5.positions_get() or []
        if not positions:
            self._handle_ai_baskets([])
            return

        magic = self.config.get("MAGIC", 0)

        open_tickets = {pos.ticket for pos in positions if pos.magic == magic}
        self._handle_ai_baskets(positions)

        for pos in positions:
            if pos.magic != magic:
                continue  # not ours
            if str(getattr(pos, "comment", "") or "").upper().startswith("NEXTGEN:AI"):
                continue
            try:
                self._trail_position(pos)
            except Exception as e:
                log(f"[Trail] ERROR on {pos.symbol} ticket={pos.ticket}: {e}")

        # â”€â”€ Cleanup stale partial-TP state â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€
        # Remove tickets that are no longer open so the state file
        # doesn't grow indefinitely and ticket ID reuse can't cause
        # a new position to be mistakenly treated as already TP'd.
        stale = [t for t in self._partial_tp_done if t not in open_tickets]
        if stale:
            for t in stale:
                del self._partial_tp_done[t]
            _save_partial_tp_state(self._partial_tp_done)
            log(f"[Trail] Cleaned up {len(stale)} stale partial-TP ticket(s)")

        # Also prune _last_trail_time for closed tickets (memory hygiene)
        stale_tt = [t for t in self._last_trail_time if t not in open_tickets]
        for t in stale_tt:
            del self._last_trail_time[t]

    def _position_by_ticket(self, positions, ticket):
        wanted = int(ticket or 0)
        for pos in positions or []:
            if int(getattr(pos, "ticket", 0) or 0) == wanted:
                return pos
        return None

    def _tp1_closed_in_profit(self, basket):
        ticket = int((basket.get("tickets") or {}).get("tp1_ticket") or 0)
        if not ticket:
            return False
        try:
            end = __import__("datetime").datetime.now()
            start = end - __import__("datetime").timedelta(days=2)
            deals = mt5.history_deals_get(start, end) or []
            deal_entry_out = getattr(mt5, "DEAL_ENTRY_OUT", None)
            deal_reason_tp = getattr(mt5, "DEAL_REASON_TP", None)
            direction = basket.get("direction", "")
            tp1 = float(basket.get("tp1", 0) or 0)
            for deal in deals:
                if int(getattr(deal, "position_id", 0) or 0) != ticket:
                    continue
                entry = getattr(deal, "entry", None)
                if deal_entry_out is not None and entry != deal_entry_out:
                    continue
                if deal_reason_tp is not None and getattr(deal, "reason", None) == deal_reason_tp:
                    return True
                profit = float(getattr(deal, "profit", 0.0) or 0.0)
                exit_price = float(getattr(deal, "price", 0.0) or 0.0)
                reached_tp = (
                    direction == "BUY" and exit_price >= tp1
                ) or (
                    direction == "SELL" and exit_price <= tp1
                )
                if profit > 0 or reached_tp:
                    return True
                if profit < 0:
                    return False
        except Exception as error:
            log(f"[AI Basket] TP1 history check failed: {error}")
        return False

    def _closed_deal_for_ticket(self, ticket, lookback_days=5):
        if not ticket:
            return None
        try:
            import datetime as _dt
            end = _dt.datetime.now()
            start = end - _dt.timedelta(days=lookback_days)
            deals = mt5.history_deals_get(start, end) or []
            closing_deals = []
            for deal in deals:
                if int(getattr(deal, "position_id", 0) or 0) != int(ticket):
                    continue
                if getattr(deal, "entry", None) not in (1, 2, getattr(mt5, "DEAL_ENTRY_OUT", 1)):
                    continue
                closing_deals.append(deal)
            return sorted(closing_deals, key=lambda item: getattr(item, "time", 0))[-1] if closing_deals else None
        except Exception as error:
            log(f"[AI Basket] close-history check failed ticket={ticket}: {error}")
            return None

    def _log_ai_level_closed(self, basket, level, ticket):
        if not ticket:
            return False
        logged = set(str(item).upper() for item in basket.get("closed_levels", []))
        level_name = str(level).upper()
        if level_name in logged:
            return False
        deal = self._closed_deal_for_ticket(ticket)
        if deal is None:
            return False

        profit = (
            float(getattr(deal, "profit", 0.0) or 0.0)
            + float(getattr(deal, "commission", 0.0) or 0.0)
            + float(getattr(deal, "swap", 0.0) or 0.0)
            + float(getattr(deal, "fee", 0.0) or 0.0)
        )
        symbol = basket.get("symbol") or getattr(deal, "symbol", "")
        direction = basket.get("direction", "")
        price = float(getattr(deal, "price", 0.0) or 0.0)
        reason = "TP" if getattr(deal, "reason", None) == getattr(mt5, "DEAL_REASON_TP", object()) else "closed"
        sign = "+" if profit >= 0 else "-"
        msg = f"AI {level_name} CLOSED {symbol} {direction} {sign}${abs(profit):.2f} @ {price:.5f} ({reason})"

        log(f"[AI Basket] {msg} ticket={ticket}")
        with DASHBOARD_LOCK:
            DASHBOARD["log"].insert(0, {
                "time": time.strftime("%H:%M:%S"),
                "msg": msg,
            })
            if len(DASHBOARD["log"]) > 500:
                DASHBOARD["log"] = DASHBOARD["log"][:200]

        basket["closed_levels"] = sorted(logged | {level_name})
        return True

    def _valid_sl(self, pos, new_sl):
        info = mt5.symbol_info(pos.symbol)
        tick = mt5.symbol_info_tick(pos.symbol)
        if info is None or tick is None:
            return False
        point = getattr(info, "point", 0) or 0.00001
        min_stop_points = max(
            getattr(info, "trade_stops_level", 0),
            getattr(info, "trade_freeze_level", 0),
            1,
        )
        min_distance = min_stop_points * point
        if pos.type == mt5.POSITION_TYPE_BUY:
            return new_sl < tick.bid - min_distance
        return new_sl > tick.ask + min_distance

    def _modify_runner_sl_tp(self, pos, new_sl, new_tp=0.0):
        info = mt5.symbol_info(pos.symbol)
        digits = info.digits if info else 5
        new_sl = round(float(new_sl), digits)
        new_tp = round(float(new_tp or 0.0), digits) if new_tp else 0.0
        if not self._valid_sl(pos, new_sl):
            return False
        request = {
            "action": mt5.TRADE_ACTION_SLTP,
            "symbol": pos.symbol,
            "position": pos.ticket,
            "sl": new_sl,
            "tp": new_tp,
        }
        result = mt5.order_send(request)
        retcode = result.retcode if result else -1
        if retcode == mt5.TRADE_RETCODE_DONE or retcode == getattr(mt5, "TRADE_RETCODE_NO_CHANGES", 10025):
            return True
        log(f"[AI Basket] {pos.symbol} ticket={pos.ticket} SL/TP modify failed retcode={retcode}")
        return False

    def _protect_ai_runner(self, basket, pos, baskets_changed):
        runners_at_be = set(int(t) for t in basket.get("runners_at_be", []))
        if pos.ticket in runners_at_be:
            return baskets_changed
        params = trade_params(self.config, pos.symbol)
        atr = self._atr_for(pos.symbol) or 0.0
        offset = float(params.get("be_offset_atr", 0.0)) * atr
        is_buy = pos.type == mt5.POSITION_TYPE_BUY
        be_sl = pos.price_open + offset if is_buy else pos.price_open - offset
        if self._modify_runner_sl_tp(pos, be_sl, new_tp=0.0):
            runners_at_be.add(pos.ticket)
            basket["runners_at_be"] = sorted(runners_at_be)
            basket.setdefault("trailing", {})[str(pos.ticket)] = be_sl
            log(f"[AI Basket] {pos.symbol} ticket={pos.ticket} SL->BE and TP opened")
            return True
        return baskets_changed

    def _trail_ai_runner(self, basket, pos):
        params = trade_params(self.config, pos.symbol)
        atr = self._atr_for(pos.symbol)
        if atr is None:
            return False
        tick = mt5.symbol_info_tick(pos.symbol)
        if tick is None:
            return False

        is_buy = pos.type == mt5.POSITION_TYPE_BUY
        price = tick.bid if is_buy else tick.ask
        profit_distance = price - pos.price_open if is_buy else pos.price_open - price
        if profit_distance < atr * float(params.get("trail_trigger", 0.0)):
            return False

        new_sl = price - atr * float(params["atr_mult"]) if is_buy else price + atr * float(params["atr_mult"])
        current_sl = float(pos.sl or pos.price_open)
        step = atr * float(params.get("trail_step", 0.0))
        if is_buy:
            if new_sl <= current_sl or new_sl - current_sl < step:
                return False
        else:
            if new_sl >= current_sl or current_sl - new_sl < step:
                return False

        now = time.monotonic()
        cooldown_secs = self.config.get("TRAIL_COOLDOWN_SECS", self.TRAIL_COOLDOWN_SECS)
        if now - self._last_trail_time.get(pos.ticket, 0.0) < cooldown_secs:
            return False

        if self._modify_runner_sl_tp(pos, new_sl, new_tp=0.0):
            self._last_trail_time[pos.ticket] = time.monotonic()
            basket.setdefault("trailing", {})[str(pos.ticket)] = new_sl
            try:
                record_event(pos.ticket, "ai_trailing_update", old_sl=current_sl, new_sl=new_sl, price=price, atr=atr)
            except Exception as error:
                log(f"[TradeExcursion] {pos.symbol} AI trail event failed: {error}")
            direction = "BUY" if is_buy else "SELL"
            log(f"[AI Basket] TRAIL {pos.symbol} {direction} ticket={pos.ticket} SL {current_sl:.5f}->{new_sl:.5f}")
            with DASHBOARD_LOCK:
                DASHBOARD["trail_updates"] = DASHBOARD.get("trail_updates", 0) + 1
                DASHBOARD["log"].insert(0, {
                    "time": time.strftime("%H:%M:%S"),
                    "msg": f"AI TRAIL {pos.symbol} {direction} SL {current_sl:.5f}->{new_sl:.5f}",
                })
                if len(DASHBOARD["log"]) > 500:
                    DASHBOARD["log"] = DASHBOARD["log"][:200]
            return True
        return False

    def _handle_ai_baskets(self, positions):
        baskets = load_ai_baskets()
        if not baskets:
            return
        magic = self.config.get("MAGIC", 0)
        bot_positions = [p for p in positions or [] if getattr(p, "magic", None) == magic]
        changed = False

        for basket_id, basket in list(baskets.items()):
            tickets = basket.get("tickets") or {}
            tp1_ticket = int(tickets.get("tp1_ticket") or 0)
            runner_tickets = [
                int(tickets.get("tp2_ticket") or 0),
                int(tickets.get("tp3_ticket") or 0),
            ]
            tp1_pos = self._position_by_ticket(bot_positions, tp1_ticket)
            runners = [
                self._position_by_ticket(bot_positions, ticket)
                for ticket in runner_tickets
                if ticket
            ]
            runners = [pos for pos in runners if pos is not None]

            level_tickets = {
                "TP1": tp1_ticket,
                "TP2": int(tickets.get("tp2_ticket") or 0),
                "TP3": int(tickets.get("tp3_ticket") or 0),
            }
            open_ticket_ids = {
                int(getattr(pos, "ticket", 0) or 0)
                for pos in ([tp1_pos] + runners)
                if pos is not None
            }
            for level, ticket in level_tickets.items():
                if ticket and ticket not in open_ticket_ids:
                    changed = self._log_ai_level_closed(basket, level, ticket) or changed

            if tp1_pos is None and not runners:
                symbol = basket.get("symbol")
                _set_entry_cooldown(symbol, self.config)
                del baskets[basket_id]
                changed = True
                log(f"[AI Basket] {symbol} basket complete, state cleared")
                continue

            if not basket.get("tp1_hit") and tp1_pos is None and runners:
                if self._tp1_closed_in_profit(basket) or runners:
                    basket["tp1_hit"] = True
                    changed = True
                    log(f"[AI Basket] {basket.get('symbol')} TP1 hit/closed - protecting runners")

            if basket.get("tp1_hit"):
                for pos in runners:
                    changed = self._protect_ai_runner(basket, pos, changed) or changed
                protected = set(int(t) for t in basket.get("runners_at_be", []))
                for pos in runners:
                    if pos.ticket in protected:
                        changed = self._trail_ai_runner(basket, pos) or changed

            basket["updated_at"] = int(time.time())

        if changed:
            save_ai_baskets(baskets)

    # â”€â”€ internals â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€
    def _atr_for(self, symbol):
        """Return current ATR from the M15 cache, or None."""
        from indicators import atr as calc_atr
        import numpy as np
        snap = self.market_cache.snapshot()
        data = snap.get(symbol)
        if data is None:
            return None
        df = data.get("m15")
        if df is None or len(df) < 20:
            return None
        high  = df["high"].values
        low   = df["low"].values
        close = df["close"].values
        atr_arr = calc_atr(high, low, close)
        val = float(atr_arr[-1])
        return val if val > 0 else None

    def _trail_position(self, pos):
        atr = self._atr_for(pos.symbol)
        if atr is None:
            return

        params = trade_params(self.config, pos.symbol)
        multiplier = params["atr_mult"]
        step_atr = params["trail_step"]
        min_profit_atr = params["trail_trigger"]

        tick = mt5.symbol_info_tick(pos.symbol)
        if tick is None:
            return

        is_buy = (pos.type == mt5.ORDER_TYPE_BUY)

        # Current market price (close price for the position type)
        price = tick.bid if is_buy else tick.ask

        # How far in profit are we (in price units)?
        profit_distance = (price - pos.price_open) if is_buy else (pos.price_open - price)

        # Don't start trailing until we're MIN_PROFIT_ATR into profit
        if profit_distance < atr * min_profit_atr:
            return

        # Ideal new SL
        new_sl = price - atr * multiplier if is_buy else price + atr * multiplier

        # Must improve existing SL
        current_sl = pos.sl
        if is_buy:
            if new_sl <= current_sl:
                return          # not better
            if new_sl - current_sl < atr * step_atr:
                return          # improvement too small, skip this tick
        else:
            if new_sl >= current_sl:
                return
            if current_sl - new_sl < atr * step_atr:
                return

        # Round to symbol's digits
        info = mt5.symbol_info(pos.symbol)
        digits = info.digits if info else 5
        new_sl = round(new_sl, digits)

        # â”€â”€ Rate-limit guard (rc=10016 prevention) â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€
        import time as _time
        _now = _time.monotonic()
        _last = self._last_trail_time.get(pos.ticket, 0.0)
        cooldown_secs = self.config.get("TRAIL_COOLDOWN_SECS", self.TRAIL_COOLDOWN_SECS)
        if _now - _last < cooldown_secs:
            return  # too soon since last modify for this ticket

        # Always send tp=0.0 â€” TP1 already removed it via _breakeven_all(),
        # and we never want a stale pos.tp value to silently re-set a TP
        # on a trailing position (race condition / MT5 caching).
        request = {
            "action":   mt5.TRADE_ACTION_SLTP,
            "symbol":   pos.symbol,
            "position": pos.ticket,
            "sl":       new_sl,
            "tp":       0.0,
        }

        result = mt5.order_send(request)
        retcode = result.retcode if result else -1

        if retcode == mt5.TRADE_RETCODE_DONE:
            self._last_trail_time[pos.ticket] = _time.monotonic()
            record_event(
                pos.ticket,
                "trailing_update",
                old_sl=current_sl,
                new_sl=new_sl,
                price=price,
                atr=atr,
            )
            direction = "BUY" if is_buy else "SELL"
            log(
                f"[Trail] {pos.symbol} {direction} ticket={pos.ticket} "
                f"SL {current_sl:.5f} -> {new_sl:.5f} "
                f"(price={price:.5f} atr={atr:.6f})"
            )
            with DASHBOARD_LOCK:
                DASHBOARD["trail_updates"] = DASHBOARD.get("trail_updates", 0) + 1
                # Log to activity feed
                entry = {
                    "time": __import__("time").strftime("%H:%M:%S"),
                    "msg":  f"TRAIL {pos.symbol} {direction} SL {current_sl:.5f}->{new_sl:.5f}"
                }
                DASHBOARD["log"].insert(0, entry)
                if len(DASHBOARD["log"]) > 500:
                    DASHBOARD["log"] = DASHBOARD["log"][:200]
        else:
            log(
                f"[Trail] {pos.symbol} ticket={pos.ticket} "
                f"modify failed retcode={retcode}"
            )

