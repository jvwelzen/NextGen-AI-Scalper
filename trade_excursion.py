import copy
import json
import os
import threading
import time


_FILE = "data/trade_excursions.json"
_MAX_RECORDS = 5000
_SAVE_INTERVAL = 10.0
_LOCK = threading.RLock()
_LAST_SAVE = 0.0


def _load():
    try:
        with open(_FILE, "r", encoding="utf-8") as handle:
            payload = json.load(handle)
        records = payload.get("records", {}) if isinstance(payload, dict) else {}
        return records if isinstance(records, dict) else {}
    except (FileNotFoundError, ValueError, OSError):
        return {}


_RECORDS = _load()


def _save(force=False):
    global _LAST_SAVE
    now = time.time()
    if not force and now - _LAST_SAVE < _SAVE_INTERVAL:
        return
    os.makedirs(os.path.dirname(_FILE), exist_ok=True)
    temp_path = _FILE + ".tmp"
    records = dict(
        sorted(
            _RECORDS.items(),
            key=lambda item: item[1].get("last_seen", 0),
        )[-_MAX_RECORDS:]
    )
    try:
        with open(temp_path, "w", encoding="utf-8") as handle:
            json.dump({"version": 1, "records": records}, handle, separators=(",", ":"))
        for attempt in range(3):
            try:
                os.replace(temp_path, _FILE)
                _LAST_SAVE = now
                return
            except OSError:
                if attempt == 2:
                    return
                time.sleep(0.05)
    finally:
        try:
            if os.path.exists(temp_path):
                os.remove(temp_path)
        except OSError:
            pass


def _position_id(result):
    identifiers = [
        getattr(result, "order", 0),
        getattr(result, "deal", 0),
    ]
    try:
        import MetaTrader5 as mt5

        deal_id = getattr(result, "deal", 0)
        deals = mt5.history_deals_get(ticket=deal_id) or [] if deal_id else []
        identifiers = [
            getattr(deal, "position_id", 0) for deal in deals
        ] + identifiers
    except Exception:
        pass
    return next((int(value) for value in identifiers if value), 0)


def start_trade(result, snapshot, entry_price, volume):
    """Create the durable excursion record immediately after a successful entry."""
    ticket = _position_id(result)
    if not ticket:
        return
    now = int(time.time())
    features = (snapshot or {}).get("features", {})
    atr = features.get("atr")
    with _LOCK:
        existing = _RECORDS.get(str(ticket), {})
        _RECORDS[str(ticket)] = {
            **existing,
            "ticket": ticket,
            "symbol": (snapshot or {}).get("symbol", ""),
            "direction": (snapshot or {}).get("direction", ""),
            "strategy": (snapshot or {}).get("strategy", "Unknown"),
            "entry_price": float(entry_price or 0),
            "initial_volume": float(volume or 0),
            "initial_atr": float(atr) if isinstance(atr, (int, float)) and atr > 0 else None,
            "opened_at": existing.get("opened_at", now),
            "last_seen": now,
            "open": True,
            "mfe_distance": float(existing.get("mfe_distance", 0)),
            "mae_distance": float(existing.get("mae_distance", 0)),
            "peak_profit": float(existing.get("peak_profit", 0)),
            "trough_profit": float(existing.get("trough_profit", 0)),
            "trail_updates": int(existing.get("trail_updates", 0)),
            "tp_levels": existing.get("tp_levels", []),
            "events": existing.get("events", []),
        }
        _save(force=True)


def update_open_positions(positions, magic):
    """Sample price and floating P&L for every open bot position."""
    now = int(time.time())
    open_tickets = set()
    dirty = False
    with _LOCK:
        for pos in positions or []:
            if getattr(pos, "magic", None) != magic:
                continue
            ticket = int(pos.ticket)
            open_tickets.add(ticket)
            key = str(ticket)
            direction = "BUY" if pos.type == 0 else "SELL"
            entry_price = float(pos.price_open or 0)
            current_price = float(getattr(pos, "price_current", 0) or entry_price)
            distance = (
                current_price - entry_price
                if direction == "BUY"
                else entry_price - current_price
            )
            profit = float(getattr(pos, "profit", 0) or 0)
            record = _RECORDS.setdefault(key, {
                "ticket": ticket,
                "symbol": pos.symbol,
                "direction": direction,
                "strategy": "Unknown",
                "entry_price": entry_price,
                "initial_volume": float(pos.volume or 0),
                "initial_atr": None,
                "opened_at": int(getattr(pos, "time", now) or now),
                "mfe_distance": 0.0,
                "mae_distance": 0.0,
                "peak_profit": 0.0,
                "trough_profit": 0.0,
                "trail_updates": 0,
                "tp_levels": [],
                "events": [],
            })
            record.update({
                "last_seen": now,
                "open": True,
                "current_price": current_price,
                "current_profit": profit,
                "current_volume": float(pos.volume or 0),
                "mfe_distance": max(float(record.get("mfe_distance", 0)), distance),
                "mae_distance": min(float(record.get("mae_distance", 0)), distance),
                "peak_profit": max(float(record.get("peak_profit", 0)), profit),
                "trough_profit": min(float(record.get("trough_profit", 0)), profit),
            })
            atr = record.get("initial_atr")
            if isinstance(atr, (int, float)) and atr > 0:
                record["mfe_atr"] = record["mfe_distance"] / atr
                record["mae_atr"] = record["mae_distance"] / atr
            dirty = True

        closed = []
        for key, record in _RECORDS.items():
            ticket = int(record.get("ticket", 0) or 0)
            if record.get("open") and ticket and ticket not in open_tickets:
                record["open"] = False
                record["closed_at"] = now
                closed.append(ticket)
                dirty = True

        if dirty:
            _save(force=bool(closed))


def record_event(ticket, event, **details):
    """Attach an exit-management event to a tracked position."""
    if not ticket:
        return
    now = int(time.time())
    with _LOCK:
        record = _RECORDS.setdefault(str(int(ticket)), {
            "ticket": int(ticket),
            "opened_at": now,
            "events": [],
            "tp_levels": [],
            "trail_updates": 0,
        })
        item = {"time": now, "event": str(event), **details}
        record.setdefault("events", []).append(item)
        record["events"] = record["events"][-50:]
        record["last_event"] = str(event)
        if event == "trailing_update":
            record["trail_updates"] = int(record.get("trail_updates", 0)) + 1
        if event.startswith("tp") and event not in record.setdefault("tp_levels", []):
            record["tp_levels"].append(event)
        _save(force=True)


def load_trade_excursions():
    with _LOCK:
        return copy.deepcopy(_RECORDS)


def find_trade_excursion(position_id, records=None):
    records = records if records is not None else load_trade_excursions()
    return records.get(str(int(position_id))) if position_id else None
