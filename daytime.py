from __future__ import annotations

import datetime as dt
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError


DEFAULT_TIMEZONE = "Europe/Amsterdam"
DEFAULT_RESET_TIME = "23:00"


def local_timezone(config: dict | None = None) -> ZoneInfo:
    name = (config or {}).get("LOCAL_TIMEZONE", DEFAULT_TIMEZONE) or DEFAULT_TIMEZONE
    try:
        return ZoneInfo(str(name))
    except ZoneInfoNotFoundError:
        return ZoneInfo(DEFAULT_TIMEZONE)


def parse_reset_time(config: dict | None = None) -> tuple[int, int]:
    value = str((config or {}).get("TRADING_DAY_RESET_TIME", DEFAULT_RESET_TIME) or DEFAULT_RESET_TIME)
    try:
        hour_raw, minute_raw = value.split(":", 1)
        hour = max(0, min(23, int(hour_raw)))
        minute = max(0, min(59, int(minute_raw)))
        return hour, minute
    except Exception:
        legacy_hour = int((config or {}).get("DAILY_RESET_HOUR", 0) or 0)
        return max(0, min(23, legacy_hour)), 0


def utc_now() -> dt.datetime:
    return dt.datetime.now(dt.timezone.utc)


def broker_utc_offset_hours(config: dict | None = None) -> float:
    try:
        return float((config or {}).get("BROKER_UTC_OFFSET_HOURS", 0) or 0)
    except (TypeError, ValueError):
        return 0.0


def broker_timestamp_as_utc(timestamp: int | float, config: dict | None = None) -> dt.datetime:
    adjusted = float(timestamp) - broker_utc_offset_hours(config) * 3600
    return dt.datetime.fromtimestamp(adjusted, tz=dt.timezone.utc)


def local_now(config: dict | None = None, now: dt.datetime | None = None) -> dt.datetime:
    current = now or utc_now()
    if current.tzinfo is None:
        current = current.replace(tzinfo=dt.timezone.utc)
    return current.astimezone(local_timezone(config))


def trading_day_bounds(config: dict | None = None, now: dt.datetime | None = None) -> tuple[dt.datetime, dt.datetime, str]:
    """Return current trading-day start/end in UTC plus its display date label."""
    local = local_now(config, now)
    hour, minute = parse_reset_time(config)
    reset_today = local.replace(hour=hour, minute=minute, second=0, microsecond=0)
    start_local = reset_today if local >= reset_today else reset_today - dt.timedelta(days=1)
    end_local = start_local + dt.timedelta(days=1)
    return (
        start_local.astimezone(dt.timezone.utc),
        end_local.astimezone(dt.timezone.utc),
        (end_local.date() if (hour, minute) != (0, 0) else start_local.date()).isoformat(),
    )


def trading_day_label(config: dict | None = None, now: dt.datetime | None = None) -> str:
    return trading_day_bounds(config, now)[2]


def trading_day_label_for_timestamp(timestamp: int | float, config: dict | None = None) -> str:
    value = broker_timestamp_as_utc(timestamp, config)
    return trading_day_bounds(config, value)[2]


def trading_day_labels(config: dict | None = None, now: dt.datetime | None = None, count: int = 7) -> list[str]:
    _, _, label = trading_day_bounds(config, now)
    label_date = dt.date.fromisoformat(label)
    return [
        (label_date - dt.timedelta(days=i)).isoformat()
        for i in range(max(0, int(count)) - 1, -1, -1)
    ]


def _mt5_naive_utc(value: dt.datetime) -> dt.datetime:
    if value.tzinfo is None:
        return value
    return value.astimezone(dt.timezone.utc).replace(tzinfo=None)


def history_query_window(
    config: dict | None = None,
    now: dt.datetime | None = None,
    pad_hours: int = 36,
    forward_hours: int = 24,
) -> tuple[dt.datetime, dt.datetime]:
    """Return a broad naive-UTC MT5 query window around the trading day.

    MT5 history calls can be sensitive to timezone-aware datetimes and broker
    server offsets. We query wide, then filter by exact UTC deal timestamps.
    """
    start, end, _ = trading_day_bounds(config, now)
    current = now or utc_now()
    if current.tzinfo is None:
        current = current.replace(tzinfo=dt.timezone.utc)
    date_from = min(start - dt.timedelta(hours=pad_hours), current - dt.timedelta(days=2))
    date_to = max(end + dt.timedelta(hours=4), current + dt.timedelta(hours=forward_hours))
    return _mt5_naive_utc(date_from), _mt5_naive_utc(date_to)


def timestamp_in_trading_day(timestamp: int | float, config: dict | None = None, now: dt.datetime | None = None) -> bool:
    start, end, _ = trading_day_bounds(config, now)
    value = broker_timestamp_as_utc(timestamp, config)
    return start <= value < end


def local_datetime_from_timestamp(timestamp: int | float, config: dict | None = None) -> dt.datetime:
    return broker_timestamp_as_utc(timestamp, config).astimezone(local_timezone(config))


def format_local_timestamp(timestamp: int | float, config: dict | None = None, fmt: str = "%Y-%m-%d %H:%M") -> str:
    return local_datetime_from_timestamp(timestamp, config).strftime(fmt)


def system_local_datetime_from_timestamp(timestamp: int | float, config: dict | None = None) -> dt.datetime:
    return dt.datetime.fromtimestamp(timestamp, tz=dt.timezone.utc).astimezone(local_timezone(config))


def format_system_local_timestamp(timestamp: int | float, config: dict | None = None, fmt: str = "%Y-%m-%d %H:%M") -> str:
    return system_local_datetime_from_timestamp(timestamp, config).strftime(fmt)


def session_now(config: dict | None = None, now: dt.datetime | None = None) -> dt.datetime:
    mode = str((config or {}).get("SESSION_TIME_MODE", "local") or "local").lower()
    current = now or utc_now()
    if current.tzinfo is None:
        current = current.replace(tzinfo=dt.timezone.utc)
    return current.astimezone(dt.timezone.utc if mode == "utc" else local_timezone(config))


def session_hour_from_timestamp(timestamp: int | float, config: dict | None = None) -> int:
    mode = str((config or {}).get("SESSION_TIME_MODE", "local") or "local").lower()
    zone = dt.timezone.utc if mode == "utc" else local_timezone(config)
    return broker_timestamp_as_utc(timestamp, config).astimezone(zone).hour


def hour_in_range(hour: int, start: int, end: int) -> bool:
    start = int(start) % 24
    end = int(end) % 24
    if start == end:
        return True
    return start <= hour < end if start < end else hour >= start or hour < end
