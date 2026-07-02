import json
import os
import threading
import time


_JOURNAL_FILE = "data/trade_snapshots.json"
_MAX_RECORDS = 5000
_LOCK = threading.Lock()


def _json_value(value):
    if isinstance(value, dict):
        return {str(key): _json_value(item) for key, item in value.items()}
    if isinstance(value, (list, tuple, set)):
        return [_json_value(item) for item in value]
    if isinstance(value, bool) or value is None or isinstance(value, (str, int, float)):
        return value
    try:
        return float(value)
    except (TypeError, ValueError):
        return str(value)


def load_trade_snapshots() -> list[dict]:
    try:
        with open(_JOURNAL_FILE, "r", encoding="utf-8") as handle:
            payload = json.load(handle)
        records = payload.get("records", []) if isinstance(payload, dict) else payload
        return records if isinstance(records, list) else []
    except (FileNotFoundError, ValueError, OSError):
        return []


def record_trade_snapshot(result, snapshot: dict):
    """Persist the exact signal and settings used by a successful entry."""
    identifiers = {
        int(value)
        for value in (
            getattr(result, "order", 0),
            getattr(result, "deal", 0),
        )
        if value
    }
    try:
        deal_id = getattr(result, "deal", 0)
        if deal_id:
            import MetaTrader5 as mt5
            deals = mt5.history_deals_get(ticket=deal_id) or []
            identifiers.update(
                int(value)
                for deal in deals
                for value in (
                    getattr(deal, "ticket", 0),
                    getattr(deal, "order", 0),
                    getattr(deal, "position_id", 0),
                )
                if value
            )
    except Exception:
        pass

    record = {
        "recorded_at": int(time.time()),
        "identifiers": sorted(identifiers),
        **_json_value(snapshot),
    }
    with _LOCK:
        records = load_trade_snapshots()
        records.append(record)
        records = records[-_MAX_RECORDS:]
        os.makedirs(os.path.dirname(_JOURNAL_FILE), exist_ok=True)
        temp_path = _JOURNAL_FILE + ".tmp"
        with open(temp_path, "w", encoding="utf-8") as handle:
            json.dump({"version": 1, "records": records}, handle, separators=(",", ":"))
        os.replace(temp_path, _JOURNAL_FILE)


def find_trade_snapshot(position_id, entry_deal=None, records=None):
    records = records if records is not None else load_trade_snapshots()
    wanted = {int(position_id)} if position_id else set()
    if entry_deal is not None:
        wanted.update(
            int(value)
            for value in (
                getattr(entry_deal, "ticket", 0),
                getattr(entry_deal, "order", 0),
                getattr(entry_deal, "position_id", 0),
            )
            if value
        )
    for record in reversed(records):
        if wanted.intersection(record.get("identifiers", [])):
            return record
    return None
