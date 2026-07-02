import os
from typing import Any


SYMBOL_FIELDS = [
    "RISK", "ATR_MULT", "SPREAD",
    "MIN_SCORE", "MIN_LIQUIDITY", "MIN_ENTRY_DIST",
    "TRAIL_TRIGGER", "TRAIL_STEP",
    "AI_MAX_ENTRY_DIST_ATR",
    "AI_MAX_SL_ATR", "AI_MIN_TP1_ATR", "AI_MAX_TP1_ATR",
    "AI_MAX_TP2_ATR", "AI_MAX_TP3_ATR", "BE_AFTER_TP1",
    "BE_OFFSET_ATR",
]

TEXT_SYMBOL_FIELDS = set()

REQUIRED_SYMBOL_FIELDS = [
    "RISK", "ATR_MULT", "SPREAD",
    "MIN_ENTRY_DIST", "TRAIL_TRIGGER", "TRAIL_STEP",
]


def symbol_env_key(symbol: str, field: str) -> str:
    return f"SYM_{symbol}_{field}"


def legacy_symbol_env_key(symbol: str, field: str) -> str:
    return f"SYM_{symbol.replace('-', '_')}_{field}"


def symbol_env_keys(symbol: str, field: str) -> tuple[str, ...]:
    exact = symbol_env_key(symbol, field)
    legacy = legacy_symbol_env_key(symbol, field)
    return (exact,) if exact == legacy else (exact, legacy)


def split_symbol_env_key(key: str) -> tuple[str, str] | None:
    """Parse SYM_<symbol>_<field> while allowing underscores inside field names."""
    if not key.startswith("SYM_"):
        return None
    rest = key[4:]
    for field in sorted(SYMBOL_FIELDS, key=len, reverse=True):
        suffix = "_" + field
        if rest.endswith(suffix):
            symbol = rest[:-len(suffix)]
            if symbol:
                return symbol, field
    return None


def dedupe_symbol_names(symbols) -> list[str]:
    """Keep exact broker names while treating hyphen/underscore aliases as one symbol."""
    deduped = {}
    for raw in symbols:
        symbol = str(raw).strip().upper()
        if not symbol:
            continue
        identity = symbol.replace("-", "_")
        if identity not in deduped or ("-" in symbol and "-" not in deduped[identity]):
            deduped[identity] = symbol
    return list(deduped.values())


def resolve_broker_symbol_names(configured, available) -> list[str]:
    """Replace legacy hyphen/underscore aliases with an exact broker symbol name."""
    available_names = [str(name).strip() for name in available if str(name).strip()]
    exact = set(available_names)
    aliases = {}
    for name in available_names:
        aliases.setdefault(name.replace("-", "_").upper(), []).append(name)

    resolved = []
    for raw in configured:
        symbol = str(raw).strip()
        if not symbol:
            continue
        if symbol in exact:
            resolved.append(symbol)
            continue
        matches = aliases.get(symbol.replace("-", "_").upper(), [])
        resolved.append(matches[0] if len(matches) == 1 else symbol)
    return dedupe_symbol_names(resolved)


def load_symbol_overrides(config: dict, environ=os.environ) -> dict:
    overrides = {}
    symbols = list(config.get("SYMBOLS", []))

    for sym in symbols:
        row = {}
        for field in SYMBOL_FIELDS:
            raw = next(
                (environ[key] for key in symbol_env_keys(sym, field) if key in environ),
                None,
            )
            if raw is None:
                continue
            if field in TEXT_SYMBOL_FIELDS:
                row[field] = raw.strip()
            else:
                try:
                    row[field] = float(raw)
                except ValueError:
                    continue
        if row:
            overrides[sym] = row

    config["SYMBOL_OVERRIDES"] = overrides
    return overrides


def row(config: dict, symbol: str) -> dict:
    return config.setdefault("SYMBOL_OVERRIDES", {}).setdefault(symbol, {})


def get(config: dict, symbol: str, field: str, default: Any = None,
        required: bool = False, cast=None):
    value = row(config, symbol).get(field, default)
    if value is None and required:
        raise KeyError(f"{symbol} is missing Symbol Manager field {field}")
    if value is not None and cast is not None:
        value = cast(value)
    return value


def missing_required(config: dict, symbol: str) -> list[str]:
    sym_row = row(config, symbol)
    return [field for field in REQUIRED_SYMBOL_FIELDS if field not in sym_row]


def validate_symbol(config: dict, symbol: str):
    missing = missing_required(config, symbol)
    if missing:
        raise ValueError(
            f"{symbol} is missing Symbol Manager settings: {', '.join(missing)}"
        )


def trade_params(config: dict, symbol: str) -> dict:
    validate_symbol(config, symbol)
    atr_mult = get(config, symbol, "ATR_MULT", required=True, cast=float)
    return {
        "risk": get(config, symbol, "RISK", required=True, cast=float),
        "atr_mult": atr_mult,
        "spread": get(config, symbol, "SPREAD", required=True, cast=float),
        "min_score": get(config, symbol, "MIN_SCORE", 0.0, cast=float),
        "min_liquidity": get(config, symbol, "MIN_LIQUIDITY", 0.0, cast=float),
        "min_entry_dist": get(config, symbol, "MIN_ENTRY_DIST", required=True, cast=float),
        "trail_trigger": get(config, symbol, "TRAIL_TRIGGER", required=True, cast=float),
        "trail_step": get(config, symbol, "TRAIL_STEP", required=True, cast=float),
        "ai_max_entry_dist_atr": get(config, symbol, "AI_MAX_ENTRY_DIST_ATR", 0.35, cast=float),
        "ai_max_sl_atr": get(config, symbol, "AI_MAX_SL_ATR", 2.0, cast=float),
        "ai_min_tp1_atr": get(config, symbol, "AI_MIN_TP1_ATR", 0.6, cast=float),
        "ai_max_tp1_atr": get(config, symbol, "AI_MAX_TP1_ATR", 2.0, cast=float),
        "ai_max_tp2_atr": get(config, symbol, "AI_MAX_TP2_ATR", 3.5, cast=float),
        "ai_max_tp3_atr": get(config, symbol, "AI_MAX_TP3_ATR", 5.0, cast=float),
        "be_after_tp1": bool(int(get(config, symbol, "BE_AFTER_TP1", 1, cast=float))),
        "be_offset_atr": get(config, symbol, "BE_OFFSET_ATR", 0.0, cast=float),
    }
