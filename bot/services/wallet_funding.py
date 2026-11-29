"""Проверка и распределение себестоимости закупки."""

import re
from decimal import Decimal, ROUND_HALF_UP

_MAX_UNITS = 10**16


def parse_units(value: str, decimals: int) -> int:
    clean = re.sub(r"[ \u00a0\u202f]", "", value.strip()).replace(",", ".")
    if not re.fullmatch(rf"[0-9]{{1,16}}(?:\.[0-9]{{1,{decimals}}})?", clean):
        raise ValueError("Введите положительное число без лишних знаков.")
    units = int(Decimal(clean) * 10**decimals)
    if not 0 < units <= _MAX_UNITS:
        raise ValueError("Сумма вне допустимого диапазона.")
    return units


def received_cost_kopecks(
    cost_kopecks: int, bought: int, bybit_debit: int, kucoin_credit: int,
    kucoin_debit: int, wallet_credit: int,
) -> int:
    if not (0 < wallet_credit <= kucoin_debit <= kucoin_credit <= bybit_debit <= bought):
        raise ValueError("Списания и зачисления не сходятся. Проверьте суммы обоих переводов.")
    cost = Decimal(cost_kopecks) * bybit_debit / bought * kucoin_debit / kucoin_credit
    return int(cost.quantize(Decimal("1"), rounding=ROUND_HALF_UP))

# Typical credited batch sizes and transfer fees observed in the supplied funding history.
# Values are units of 1e-8 coin, independently of the outbound fee to a customer.
_RESTOCK = {
    "BTC": (213_354, 5_700, 339),
    "LTC": (216_607_853, 10_000, 11_301),
}
_TRADE_FEE = Decimal("0.0018")


def estimate_restock_rate(coin: str, market_rate_rub: float) -> Decimal:
    credited, bybit_fee, kucoin_fee = _RESTOCK[coin]
    gross = Decimal(credited + bybit_fee + kucoin_fee)
    return Decimal(str(market_rate_rub)) * gross / Decimal(credited) / (1 - _TRADE_FEE)
