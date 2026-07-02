import numpy as np


def ema(values, period):
    alpha = 2 / (period + 1)
    ema_values = [values[0]]
    for val in values[1:]:
        ema_values.append(alpha * val + (1 - alpha) * ema_values[-1])
    return np.array(ema_values)


def atr(high, low, close, period=14):
    # tr has shape (len(close)-1,): tr[k] is the true range of candle k+1.
    # atr_values is aligned to close: index 0..period-1 are warm-up zeros,
    # atr_values[period] is seeded with mean(tr[0:period]) (candles 1..period),
    # then for i > period: atr_values[i] uses tr[i-1] (the TR of candle i).
    tr = np.maximum(
        high[1:] - low[1:],
        np.maximum(
            abs(high[1:] - close[:-1]),
            abs(low[1:] - close[:-1])
        )
    )
    atr_values = np.zeros(len(close))
    if len(tr) < period:
        return atr_values
    atr_values[period] = np.mean(tr[:period])
    for i in range(period + 1, len(close)):
        atr_values[i] = ((atr_values[i - 1] * (period - 1)) + tr[i - 1]) / period
    return atr_values


def rsi(close, period=14):
    deltas = np.diff(close)
    gains = np.where(deltas > 0, deltas, 0.0)
    losses = np.where(deltas < 0, -deltas, 0.0)
    avg_gain = np.zeros(len(close))
    avg_loss = np.zeros(len(close))
    if len(gains) < period:
        return np.full(len(close), 50.0)
    avg_gain[period] = np.mean(gains[:period])
    avg_loss[period] = np.mean(losses[:period])
    for i in range(period + 1, len(close)):
        avg_gain[i] = (avg_gain[i - 1] * (period - 1) + gains[i - 1]) / period
        avg_loss[i] = (avg_loss[i - 1] * (period - 1) + losses[i - 1]) / period
    with np.errstate(divide="ignore", invalid="ignore"):
        rs = np.where(avg_loss == 0, 100.0, avg_gain / avg_loss)
    rsi_values = 100 - (100 / (1 + rs))
    rsi_values[:period] = 50.0
    return rsi_values


def bollinger_bands(close, period=20, std_dev=2.0):
    upper = np.zeros(len(close))
    middle = np.zeros(len(close))
    lower = np.zeros(len(close))
    for i in range(period - 1, len(close)):
        window = close[i - period + 1:i + 1]
        mid = np.mean(window)
        std = np.std(window)
        middle[i] = mid
        upper[i] = mid + std_dev * std
        lower[i] = mid - std_dev * std
    return upper, middle, lower


def vwap(high, low, close, volume):
    """Cumulative VWAP over the entire candle array (legacy, no session reset)."""
    typical_price = (high + low + close) / 3
    cumulative_tp_vol = np.cumsum(typical_price * volume)
    cumulative_vol = np.cumsum(volume)
    with np.errstate(divide='ignore', invalid='ignore'):
        vwap_values = np.where(
            cumulative_vol > 0,
            cumulative_tp_vol / cumulative_vol,
            typical_price
        )
    return vwap_values


def vwap_session(high, low, close, volume, timestamps):
    """
    Session-reset VWAP.  Resets the cumulative sum at the start of each UTC
    calendar day so that the VWAP always reflects only the current session.
    This prevents drift on instruments traded across multiple sessions
    (e.g. XAUUSD, indices) where a purely cumulative VWAP becomes
    increasingly stale as the buffer grows.

    Parameters
    ----------
    high, low, close, volume : np.ndarray  — same length
    timestamps               : np.ndarray  — UNIX epoch seconds (int or float),
                                             as returned by MT5 rates["time"]

    Returns
    -------
    np.ndarray of VWAP values, same length as input arrays.
    """
    typical_price = (high + low + close) / 3
    vwap_values   = np.zeros(len(close))

    cum_tpv = 0.0
    cum_vol = 0.0
    prev_day = None

    for i in range(len(close)):
        # Determine the UTC calendar day for this candle
        day = int(timestamps[i]) // 86400   # seconds → whole days since epoch

        if day != prev_day:
            # New session — reset accumulators
            cum_tpv = 0.0
            cum_vol = 0.0
            prev_day = day

        cum_tpv += typical_price[i] * volume[i]
        cum_vol += volume[i]
        vwap_values[i] = cum_tpv / cum_vol if cum_vol > 0 else typical_price[i]

    return vwap_values


def momentum(close, period=10):
    mom = np.zeros(len(close))
    for i in range(period, len(close)):
        mom[i] = close[i] - close[i - period]
    return mom


def stdev_ratio(close, fast=5, slow=20):
    """Bollinger squeeze: ratio of fast std to slow std, <1 = squeeze."""
    ratios = np.zeros(len(close))
    for i in range(slow - 1, len(close)):
        fast_std = np.std(close[i - fast + 1:i + 1])
        slow_std = np.std(close[i - slow + 1:i + 1])
        ratios[i] = fast_std / slow_std if slow_std > 0 else 1.0
    return ratios
