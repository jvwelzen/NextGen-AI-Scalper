import MetaTrader5 as mt5
from logger import log


class MT5Client:
    def __init__(self, config):
        self.config = config

    def initialize(self):
        kwargs = {
            "login":    self.config["MT5_LOGIN"],
            "password": self.config["MT5_PASSWORD"],
            "server":   self.config["MT5_SERVER"],
        }

        path = self.config.get("MT5_PATH")
        if path:
            kwargs["path"] = path
            log(f"[MT5] Using terminal path: {path}")

        if not mt5.initialize(**kwargs):
            log(f"[MT5] Initialize failed: {mt5.last_error()}")
            raise RuntimeError("MT5 init failed")

        info = mt5.terminal_info()
        log(f"[MT5] Connected — {info.name} (build {info.build})")

    def tick(self, symbol):
        return mt5.symbol_info_tick(symbol)

    def candles(self, symbol, timeframe, count):
        return mt5.copy_rates_from_pos(symbol, timeframe, 0, count)
