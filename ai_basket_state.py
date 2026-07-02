import json
import os
import threading
import time


_FILE = "data/ai_baskets.json"
_LOCK = threading.RLock()


def load_ai_baskets() -> dict:
    try:
        with open(_FILE, "r", encoding="utf-8") as handle:
            payload = json.load(handle)
        baskets = payload.get("baskets", {}) if isinstance(payload, dict) else {}
        return baskets if isinstance(baskets, dict) else {}
    except (FileNotFoundError, ValueError, OSError):
        return {}


def save_ai_baskets(baskets: dict) -> None:
    with _LOCK:
        os.makedirs(os.path.dirname(_FILE), exist_ok=True)
        tmp = _FILE + ".tmp"
        with open(tmp, "w", encoding="utf-8") as handle:
            json.dump({"version": 1, "baskets": baskets}, handle, separators=(",", ":"))
        os.replace(tmp, _FILE)


def upsert_ai_basket(basket_id: str, basket: dict) -> None:
    with _LOCK:
        baskets = load_ai_baskets()
        baskets[str(basket_id)] = {
            **baskets.get(str(basket_id), {}),
            **basket,
            "updated_at": int(time.time()),
        }
        save_ai_baskets(baskets)
