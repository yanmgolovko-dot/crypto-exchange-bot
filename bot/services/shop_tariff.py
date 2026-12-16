"""Defaults and supported fields for a shop tariff."""

from decimal import Decimal

SHOP_TARIFF_DEFAULTS = {
    "BTC": {"minimum": "900", "outbound": "800", "bybit": "5700", "kucoin": "339", "batch": "0.00213354", "trade": "0.18"},
    "LTC": {"minimum": "900", "outbound": "2000", "bybit": "10000", "kucoin": "11301", "batch": "2.16607853", "trade": "0.18"},
}


def shop_tariff_key(coin: str, field: str) -> str:
    if coin not in SHOP_TARIFF_DEFAULTS or field not in {*SHOP_TARIFF_DEFAULTS[coin], "percent"}:
        raise ValueError("Неизвестная настройка тарифа.")
    if field == "outbound":
        return f"network_fee_{coin.lower()}_sat"
    return f"shop_{coin.lower()}_{field}"


def estimate_restock_rate(market_rate_rub: float, tariff: dict[str, str]) -> Decimal:
    batch = Decimal(tariff["batch"])
    fees = Decimal(int(tariff["bybit"]) + int(tariff["kucoin"])).scaleb(-8)
    trade_rate = Decimal(tariff["trade"]) / 100
    return Decimal(str(market_rate_rub)) * (batch + fees) / batch / (1 - trade_rate)


def batch_rate(spot_usdt: float, batch: str, tariff: dict[str, str]) -> Decimal:
    """Fixed batch costs replace the two default intermediate withdrawal fees."""
    rub, usdt, expense = map(Decimal, batch.split(","))
    price = Decimal(str(spot_usdt)) * (rub + expense) * 10000 / usdt
    return price / (1 - Decimal(tariff["trade"]) / 100)
