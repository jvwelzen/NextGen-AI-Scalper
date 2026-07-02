import MetaTrader5 as mt5
import pandas as pd
from logger import log


class MarketCache:
    def __init__(self, mt5_client):
        self.mt5 = mt5_client
        self._cache = {}

    def _fetch_tf(self, symbol, timeframe, count):
        rates = self.mt5.candles(symbol, timeframe, count)
        if rates is None or len(rates) == 0:
            return None
        df = pd.DataFrame(rates)
        df.columns = [c.lower() for c in df.columns]
        for col in ["open", "high", "low", "close", "tick_volume"]:
            if col not in df.columns:
                df[col] = 0.0
        return df

    def update(self):
        # Base symbols from config + any extras added via Symbol Manager
        _overrides = self.mt5.config.get("SYMBOL_OVERRIDES", {})
        _extra = [s for s in _overrides if s not in self.mt5.config["SYMBOLS"]]
        _all_symbols = list(self.mt5.config["SYMBOLS"]) + _extra
        for symbol in _all_symbols:
            try:
                # Check if broker knows this symbol at all
                info = mt5.symbol_info(symbol)
                if info is None:
                    if symbol in _extra:
                        log(f"[Cache] '{symbol}' unknown to broker — check exact symbol name in MT5 Market Watch. Skipping.")
                    else:
                        log(f"[Cache] No symbol_info for {symbol}, skipping")
                    self._cache.pop(symbol, None)
                    continue

                # Ensure symbol is selected in Market Watch (required for data)
                if not info.visible:
                    mt5.symbol_select(symbol, True)

                tick  = self.mt5.tick(symbol)
                m1    = self._fetch_tf(symbol, mt5.TIMEFRAME_M1,  100)
                m15   = self._fetch_tf(symbol, mt5.TIMEFRAME_M15, 300)
                h1    = self._fetch_tf(symbol, mt5.TIMEFRAME_H1,  100)

                if m15 is None:
                    if symbol in _extra:
                        log(f"[Cache] No M15 data for '{symbol}' — symbol exists on broker but has no history yet. Try opening a chart for it in MT5 first.")
                    else:
                        log(f"[Cache] No M15 candles for {symbol}, skipping")
                    continue

                self._cache[symbol] = {
                    "tick": tick,
                    "m1":   m1,
                    "m15":  m15,
                    "h1":   h1,
                }

            except Exception as e:
                log(f"[Cache] Error updating {symbol}: {e}")

    def snapshot(self):
        return dict(self._cache)
