import json
import os
import time
import uuid
import MetaTrader5 as mt5
from copy import deepcopy
from ai_basket_state import upsert_ai_basket
from logger import log
from dashboard_state import DASHBOARD, DASHBOARD_LOCK
from trade_journal import record_trade_snapshot
from trade_excursion import start_trade

_COOLDOWN_FILE = "data/cooldown_locks.json"


def _load_cooldown_locks(cooldown_secs=10) -> dict:
    """Load cooldown timestamps so restarts don't let a symbol trade immediately
    after a previous bot crash mid-order-send."""
    try:
        with open(_COOLDOWN_FILE, "r", encoding="utf-8") as f:
            raw = json.load(f)
            # Only restore locks that haven't expired yet
            now = time.time()
            return {sym: ts for sym, ts in raw.items() if now - ts < cooldown_secs}
    except (FileNotFoundError, ValueError):
        return {}


def _save_cooldown_locks(locks: dict):
    try:
        os.makedirs("data", exist_ok=True)
        tmp = _COOLDOWN_FILE + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(locks, f)
        os.replace(tmp, _COOLDOWN_FILE)
    except Exception:
        pass  # non-critical — don't log on every tick


class ExecutionEngine:

    MAX_TRADES = 50

    def __init__(self, mt5_client, config):
        self.mt5 = mt5_client
        self.config = config
        # Load persisted cooldowns so a crashed/restarted bot doesn't
        # immediately re-enter a symbol that was just ordered.
        self.locks = _load_cooldown_locks(self.config.get("ENTRY_COOLDOWN_SECS", 300))

    def locked(self, symbol):
        self.locks.update(_load_cooldown_locks(self.config.get("ENTRY_COOLDOWN_SECS", 300)))
        if symbol not in self.locks:
            return False
        return time.time() - self.locks[symbol] < self.config.get("ENTRY_COOLDOWN_SECS", 300)

    def position_count(self, symbol):
        positions = mt5.positions_get(symbol=symbol)
        return len(positions) if positions else 0

    def _position_id(self, result):
        identifiers = [
            getattr(result, "order", 0),
            getattr(result, "deal", 0),
        ]
        try:
            deal_id = getattr(result, "deal", 0)
            deals = mt5.history_deals_get(ticket=deal_id) or [] if deal_id else []
            identifiers = [
                getattr(deal, "position_id", 0) for deal in deals
            ] + identifiers
        except Exception:
            pass
        return next((int(value) for value in identifiers if value), 0)

    def _adjust_stops_for_broker(self, symbol, order_type, price, sl, tp):
        info = mt5.symbol_info(symbol)
        tick = mt5.symbol_info_tick(symbol)
        if info is None or tick is None:
            return sl, tp
        static_min = max(getattr(info, "trade_stops_level", 0), 1) * info.point
        live_spread = tick.ask - tick.bid
        min_stop = max(static_min, live_spread) * self.config.get("MIN_STOP_FACTOR", 1.1)
        if order_type == mt5.ORDER_TYPE_BUY:
            return min(sl, price - min_stop), max(tp, price + min_stop)
        return max(sl, price + min_stop), min(tp, price - min_stop)

    def _execute_ai_basket(self, symbol, signal):
        """Open the XAUUSD-style three-position basket: TP1, TP2 and TP3."""
        if self.position_count(symbol) > 0:
            reason = f"AI basket blocked - {symbol} already has open bot positions"
            log(f"[Execution] {symbol} {reason}")
            return False, reason

        self.locks[symbol] = time.time()
        _save_cooldown_locks(self.locks)

        tick = self.mt5.tick(symbol)
        if tick is None:
            reason = f"No tick data available for {symbol}"
            log(f"[Execution] {reason}")
            return False, reason

        order_type = signal["type"]
        direction = "BUY" if order_type == mt5.ORDER_TYPE_BUY else "SELL"
        price = tick.ask if order_type == mt5.ORDER_TYPE_BUY else tick.bid
        basket_id = f"{symbol}-{int(time.time())}-{uuid.uuid4().hex[:6]}"
        tp_levels = [
            ("tp1", float(signal["ai_tp1"])),
            ("tp2", float(signal["ai_tp2"])),
            ("tp3", float(signal["ai_tp3"])),
        ]
        tickets = {}
        results = []

        for level, tp in tp_levels:
            sl, adjusted_tp = self._adjust_stops_for_broker(
                symbol,
                order_type,
                price,
                float(signal["sl"]),
                tp,
            )
            request = {
                "action": mt5.TRADE_ACTION_DEAL,
                "symbol": symbol,
                "volume": signal["lot"],
                "type": order_type,
                "price": price,
                "sl": sl,
                "tp": adjusted_tp,
                "deviation": int(self.config.get("ORDER_DEVIATION_POINTS", 10)),
                "magic": self.config["MAGIC"],
                "comment": "NEXTGEN:AI Chart",
                "type_time": mt5.ORDER_TIME_GTC,
                "type_filling": mt5.ORDER_FILLING_IOC,
            }
            result = mt5.order_send(request)
            retcode = result.retcode if result else -1
            log(
                f"[Execution] {symbol} {direction} {level.upper()} "
                f"lot={signal['lot']} sl={sl:.5f} tp={adjusted_tp:.5f} retcode={retcode}"
            )
            if retcode != mt5.TRADE_RETCODE_DONE:
                reason = f"AI basket {level.upper()} rejected by broker - retcode {retcode}"
                log(f"[Execution] {symbol} {reason}")
                if level == "tp1" and not tickets:
                    return False, reason
                break

            ticket = self._position_id(result)
            if ticket:
                tickets[f"{level}_ticket"] = ticket
            results.append((level, result, sl, adjusted_tp, ticket))

            snapshot = deepcopy(signal.get("_snapshot") or {})
            if snapshot:
                snapshot["tp_level"] = level.upper()
                snapshot["basket_id"] = basket_id
                try:
                    record_trade_snapshot(result, snapshot)
                except Exception as error:
                    log(f"[TradeJournal] {symbol} snapshot save failed: {error}")
                try:
                    start_trade(result, snapshot, price, signal["lot"])
                except Exception as error:
                    log(f"[TradeExcursion] {symbol} tracker start failed: {error}")

        if not results:
            return False, "AI basket placed no orders"

        upsert_ai_basket(basket_id, {
            "basket_id": basket_id,
            "symbol": symbol,
            "direction": direction,
            "strategy": signal.get("strategy", "AI Chart"),
            "entry": price,
            "sl": float(signal["sl"]),
            "tp1": float(signal["ai_tp1"]),
            "tp2": float(signal["ai_tp2"]),
            "tp3": float(signal["ai_tp3"]),
            "tickets": tickets,
            "tp1_hit": False,
            "runners_at_be": [],
            "trailing": {},
            "created_at": int(time.time()),
        })

        with DASHBOARD_LOCK:
            DASHBOARD["signals_fired"] += 1
            for level, _result, sl, tp, ticket in reversed(results):
                DASHBOARD["trades"].insert(0, {
                    "time": time.strftime("%H:%M:%S"),
                    "symbol": symbol,
                    "direction": direction,
                    "lot": signal["lot"],
                    "strategy": "AI Chart",
                    "price": round(price, 5),
                    "sl": round(sl, 5),
                    "tp": round(tp, 5),
                    "ticket": ticket,
                    "retcode": mt5.TRADE_RETCODE_DONE,
                })
            history_limit = int(self.config.get("EXECUTION_MAX_TRADES", self.MAX_TRADES))
            DASHBOARD["trades"] = DASHBOARD["trades"][:history_limit]

        return True, signal["lot"] * len(results)

    def _second_position_allowed(self, symbol, signal):
        """
        For a 2nd+ position: require ALL of the following:
          0. The new signal direction matches ALL existing positions on this
             symbol.  A BUY may only be added to existing BUYs, a SELL only
             to existing SELLs.  Opposite-direction adds are never allowed —
             they would create an internal hedge, not a pyramid.
          1. Each existing position has reached the minimum profit threshold
             (SECOND_POS_MIN_PROFIT_PCT % of its initial risk amount).
          2. The combined net P&L across all existing positions is positive.
          3. The short-term trend (M1 + M15 from dashboard metrics) aligns
             with the new signal direction.
        Returns (True, "") if allowed, or (False, reason_string) to block.
        """
        positions = mt5.positions_get(symbol=symbol)
        if not positions:
            return True, ""  # no existing positions — not a second entry

        # ── Condition 0: direction must match all existing positions ──
        # Pyramiding in the same direction is allowed; hedging is not.
        new_is_buy = (signal["type"] == mt5.ORDER_TYPE_BUY)
        for pos in positions:
            pos_is_buy = (pos.type == mt5.ORDER_TYPE_BUY)
            if pos_is_buy != new_is_buy:
                new_dir      = "BUY"  if new_is_buy else "SELL"
                existing_dir = "BUY"  if pos_is_buy else "SELL"
                reason = (
                    f"2nd position blocked — cannot add {new_dir} "
                    f"while ticket {pos.ticket} is {existing_dir} "
                    f"(same-direction only)"
                )
                log(f"[Execution] {symbol} {reason}")
                return False, reason

        min_profit_pct = self.config.get("SECOND_POS_MIN_PROFIT_PCT", 25.0) / 100.0

        # ── Condition 1: every existing position must be in enough profit ──
        for pos in positions:
            sl_distance = abs(pos.price_open - pos.sl) if pos.sl != 0 else 0.0
            if sl_distance > 0:
                info = mt5.symbol_info(pos.symbol)
                contract_size = info.trade_contract_size if info else 100_000
                risk_amount = sl_distance * pos.volume * contract_size
                min_profit = risk_amount * min_profit_pct
            else:
                min_profit = 0.0
            if pos.profit < min_profit:
                reason = (
                    f"2nd position blocked — ticket {pos.ticket} profit "
                    f"${pos.profit:.2f} below minimum ${min_profit:.2f} "
                    f"({min_profit_pct * 100:.0f}% of risk)"
                )
                log(f"[Execution] {symbol} {reason}")
                return False, reason

        # ── Condition 2: combined net P&L must be positive ──
        total_pnl = sum(p.profit for p in positions)
        if total_pnl <= 0:
            reason = f"2nd position blocked — open P&L ${total_pnl:.2f} must be positive"
            log(f"[Execution] {symbol} {reason}")
            return False, reason

        # ── Condition 3: trend must align with signal direction ──
        from dashboard_state import DASHBOARD
        sym_data = DASHBOARD.get("symbols", {}).get(symbol, {})
        m1  = sym_data.get("m1",  "")   # 'up' | 'down' | 'flat'
        m15 = sym_data.get("m15", "")
        is_buy = (signal["type"] == mt5.ORDER_TYPE_BUY)
        want = "up" if is_buy else "down"

        m1_ok  = (m1  == want)
        m15_ok = (m15 == want)
        if not (m1_ok or m15_ok):
            direction = "BUY" if is_buy else "SELL"
            reason = f"2nd position blocked — M1={m1 or '?'} M15={m15 or '?'} not aligned with {direction}"
            log(f"[Execution] {symbol} {reason}")
            return False, reason

        log(
            f"[Execution] {symbol} 2nd position approved — "
            f"P&L=${total_pnl:.2f} min={min_profit_pct*100:.0f}% M1={m1} M15={m15}"
        )
        return True, ""

    def execute(self, symbol, signal, max_pos=None):
        """
        Returns (True, lot) on successful order send,
        or (False, reason_string) when blocked/failed.
        """
        if self.locked(symbol):
            reason = f"{symbol} is in cooldown — wait a few seconds"
            log(f"[Execution] {reason}")
            return False, reason

        if signal.get("strategy") == "AI Chart" and all(k in signal for k in ("ai_tp1", "ai_tp2", "ai_tp3")):
            return self._execute_ai_basket(symbol, signal)

        if max_pos is None:
            reason = "Missing Symbol Manager MAX_POS"
            log(f"[Execution] {symbol} {reason}")
            return False, reason
        current_count = self.position_count(symbol)
        if current_count >= max_pos:
            reason = f"Max positions ({max_pos}) already open on {symbol}"
            log(f"[Execution] {reason}")
            return False, reason

        # NOTE: _second_position_allowed only triggers when MAX_POSITIONS_PER_SYMBOL > 1.
        # With the default of 1 the guard above always fires first, so this block is
        # dead unless you raise the limit in .env (e.g. MAX_POSITIONS_PER_SYMBOL=2).
        if current_count >= 1:
            allowed, reason = self._second_position_allowed(symbol, signal)
            if not allowed:
                return False, reason

        self.locks[symbol] = time.time()
        _save_cooldown_locks(self.locks)   # persist so restarts don't bypass cooldown

        tick = self.mt5.tick(symbol)
        if tick is None:
            reason = f"No tick data available for {symbol}"
            log(f"[Execution] {reason}")
            return False, reason

        price = tick.ask if signal["type"] == mt5.ORDER_TYPE_BUY else tick.bid

        sl = signal["sl"]
        tp = signal["tp"]

        # ── Enforce broker minimum stop distance (prevents retcode 10016) ──
        # The effective minimum is the LARGER of:
        #   • trade_stops_level × point  (static broker setting)
        #   • current spread             (during spread spikes — common on CHF pairs
        #                                 — the live spread often exceeds the static level)
        # Using only trade_stops_level was causing persistent 10016 on EURCHF/GBPCHF/USDCHF.
        info = mt5.symbol_info(symbol)
        if info is not None:
            static_min   = max(info.trade_stops_level, 1) * info.point
            live_spread  = (tick.ask - tick.bid)           # in price units
            min_stop_pts = max(static_min, live_spread) * self.config.get("MIN_STOP_FACTOR", 1.1)
            is_buy = (signal["type"] == mt5.ORDER_TYPE_BUY)
            if is_buy:
                sl = min(sl, price - min_stop_pts)
                tp = max(tp, price + min_stop_pts)
            else:
                sl = max(sl, price + min_stop_pts)
                tp = min(tp, price - min_stop_pts)

        request = {
            "action": mt5.TRADE_ACTION_DEAL,
            "symbol": symbol,
            "volume": signal["lot"],
            "type": signal["type"],
            "price": price,
            "sl": sl,
            "tp": tp,
            "deviation": int(self.config.get("ORDER_DEVIATION_POINTS", 10)),
            "magic": self.config["MAGIC"],
            "comment": f"NEXTGEN:{signal.get('strategy', 'N/A')}",
            "type_time": mt5.ORDER_TIME_GTC,
            "type_filling": mt5.ORDER_FILLING_IOC,
        }

        result = mt5.order_send(request)
        direction = "BUY" if signal["type"] == mt5.ORDER_TYPE_BUY else "SELL"
        retcode = result.retcode if result else -1
        log(f"[Execution] {symbol} {direction} lot={signal['lot']} "
            f"strategy={signal.get('strategy')} retcode={retcode}")

        if retcode != mt5.TRADE_RETCODE_DONE:
            reason = f"Order rejected by broker — retcode {retcode}"
            log(f"[Execution] {symbol} {reason}")
            return False, reason

        snapshot = signal.get("_snapshot")
        if snapshot:
            try:
                record_trade_snapshot(result, snapshot)
            except Exception as error:
                log(f"[TradeJournal] {symbol} snapshot save failed: {error}")
            try:
                start_trade(result, snapshot, price, signal["lot"])
            except Exception as error:
                log(f"[TradeExcursion] {symbol} tracker start failed: {error}")

        # Record trade for dashboard (lock for thread-safe read-modify-write)
        trade_record = {
            "time": time.strftime("%H:%M:%S"),
            "symbol": symbol,
            "direction": direction,
            "lot": signal["lot"],
            "strategy": signal.get("strategy", "?"),
            "price": round(price, 5),
            "sl": round(signal["sl"], 5),
            "tp": round(signal["tp"], 5),
            "retcode": retcode,
        }
        with DASHBOARD_LOCK:
            DASHBOARD["signals_fired"] += 1
            DASHBOARD["trades"].insert(0, trade_record)
            history_limit = int(self.config.get("EXECUTION_MAX_TRADES", self.MAX_TRADES))
            DASHBOARD["trades"] = DASHBOARD["trades"][:history_limit]

        # ── If this was a 2nd+ position: move all prior positions to break even ──
        # The new trade opening means the setup is confirmed; protect the earlier
        # positions so a reversal cannot turn them into losses.
        if current_count >= 1:
            prior_positions = mt5.positions_get(symbol=symbol) or []
            info    = mt5.symbol_info(symbol)
            digits  = info.digits if info else 5
            magic   = self.config.get("MAGIC", 0)
            for p in prior_positions:
                if p.magic != magic:
                    continue
                if p.ticket == (result.order if result else -1):
                    continue  # skip the trade we just opened
                be_sl = round(p.price_open, digits)
                if p.sl == be_sl:
                    continue  # already at break even
                be_req = {
                    "action":   mt5.TRADE_ACTION_SLTP,
                    "symbol":   p.symbol,
                    "position": p.ticket,
                    "sl":       be_sl,
                    "tp":       p.tp,
                }
                res = mt5.order_send(be_req)
                rc  = res.retcode if res else -1
                if rc == mt5.TRADE_RETCODE_DONE:
                    log(f"[Execution] {symbol} ticket={p.ticket} SL->breakeven {be_sl:.{digits}f} (2nd entry protection)")
                else:
                    log(f"[Execution] {symbol} ticket={p.ticket} breakeven failed retcode={rc}")

        return True, signal["lot"]
