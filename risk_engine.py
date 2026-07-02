import MetaTrader5 as mt5
from logger import log
from symbol_manager import trade_params


class RiskEngine:
    """
    Lot sizing from Symbol Manager settings.

    RISK controls the account-equity percentage per trade.
    ATR_MULT controls the stop distance used for sizing and execution.
    """

    MIN_LOT = 0.01
    MAX_LOT = 10.0

    def __init__(self, config):
        self.config = config

    def lot_size(self, symbol: str, atr_value: float) -> float:
        try:
            account = mt5.account_info()
            if account is None:
                log("[RiskEngine] account_info() returned None - using min lot")
                return self.MIN_LOT

            params = trade_params(self.config, symbol)
            risk_pct = params["risk"] / 100.0
            atr_multiplier = params["atr_mult"]

            info = mt5.symbol_info(symbol)
            if info is None:
                log(f"[RiskEngine] symbol_info({symbol}) returned None - using min lot")
                return self.MIN_LOT

            contract_size = info.trade_contract_size
            point = info.point

            if atr_value <= 0 or point <= 0 or contract_size <= 0:
                return self.MIN_LOT

            sl_points = (atr_value * atr_multiplier) / point
            value_per_lot_per_point = contract_size * point

            if value_per_lot_per_point <= 0 or sl_points <= 0:
                return self.MIN_LOT

            risk_amount = account.equity * risk_pct
            raw_lots = risk_amount / (sl_points * value_per_lot_per_point)

            lots = round(raw_lots, 2)
            lots = max(self.MIN_LOT, min(self.MAX_LOT, lots))

            lot_step = info.volume_step if info.volume_step > 0 else 0.01
            vol_min = info.volume_min if info.volume_min > 0 else lot_step
            vol_max = info.volume_max if info.volume_max > 0 else self.MAX_LOT
            steps = round((lots - vol_min) / lot_step)
            lots = round(vol_min + max(0, steps) * lot_step, 10)
            lots = round(max(vol_min, min(vol_max, lots)), 2)

            log(
                f"[RiskEngine] {symbol} equity={account.equity:.2f} "
                f"risk={risk_pct * 100:.2f}% atr={atr_value:.6f} "
                f"atr_mult={atr_multiplier:.2f} lots={lots}"
            )
            return lots

        except Exception as e:
            log(f"[RiskEngine] error calculating lot size: {e} - using min lot")
            return self.MIN_LOT
