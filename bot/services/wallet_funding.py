"""Проверка и распределение себестоимости закупки."""

import re
from decimal import Decimal, ROUND_HALF_UP

_MAX_UNITS = 10**16


def parse_units(value: str, decimals: int, *, allow_zero: bool = False) -> int:
    clean = re.sub(r"[ \u00a0\u202f]", "", value.strip()).replace(",", ".")
    if not re.fullmatch(rf"[0-9]{{1,16}}(?:\.[0-9]{{1,{decimals}}})?", clean):
        raise ValueError("Введите положительное число без лишних знаков.")
    units = int(Decimal(clean) * 10**decimals)
    if not (0 if allow_zero else 1) <= units <= _MAX_UNITS:
        raise ValueError("Сумма вне допустимого диапазона.")
    return units


def parse_net_funding(text: str) -> dict:
    """Store only the net receipt. Transfer fees are already in the unit cost."""
    parts = text.split()
    if len(parts) != 3:
        raise ValueError("Введите рубли, потраченные USDT и поступившие монеты через пробел.")
    credit = parse_units(parts[2], 8)
    return dict(rub_kopecks=parse_units(parts[0], 2), usdt_units=parse_units(parts[1], 6),
                bought_units=credit, bybit_debit=credit, kucoin_credit=credit,
                kucoin_debit=credit, wallet_credit=credit, net_only=True)


def received_cost_kopecks(
    cost_kopecks: int, bought: int, bybit_debit: int, kucoin_credit: int,
    kucoin_debit: int, wallet_credit: int,
) -> int:
    if not (0 < wallet_credit <= kucoin_debit <= kucoin_credit <= bybit_debit <= bought):
        raise ValueError("Списания и зачисления не сходятся. Проверьте суммы обоих переводов.")
    cost = Decimal(cost_kopecks) * bybit_debit / bought * kucoin_debit / kucoin_credit
    return int(cost.quantize(Decimal("1"), rounding=ROUND_HALF_UP))
