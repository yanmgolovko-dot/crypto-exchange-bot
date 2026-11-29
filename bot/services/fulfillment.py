"""Runtime settings for fulfillment of shop orders."""

from bot.services.wallet_funding import parse_units


_DEFAULTS = {
    "enabled": "0",
    "surcharge": "300",
    "standard_minutes": "25",
    "express_minutes": "5",
    "reserve_minutes": "15",
    "minimum_left": "0",
}

FIELDS = {
    "surcharge": ("Доплата за скорость, ₽", 0, 0, 1000000),
    "standard_minutes": ("Ориентир под закупку, мин", 0, 1, 1440),
    "express_minutes": ("Ориентир из резерва, мин", 0, 1, 1440),
    "reserve_minutes": ("Время на оплату и чек, мин", 0, 1, 120),
    "minimum_left": ("Минимальный остаток, монет", 8, 0, 10000000000),
}


def fulfillment_key(coin: str, field: str) -> str:
    if coin not in {"BTC", "LTC"} or field not in _DEFAULTS:
        raise ValueError("Неизвестная настройка исполнения")
    return f"fulfill_{coin.lower()}_{field}"


async def fulfillment_settings(settings, coin: str) -> dict[str, int]:
    return {
        field: int(await settings.get_setting(fulfillment_key(coin, field), default))
        for field, default in _DEFAULTS.items()
    }


def parse_fulfillment_value(field: str, text: str) -> int:
    _, places, minimum, maximum = FIELDS[field]
    cleaned = text.strip().replace(",", ".")
    if places:
        parsed = 0 if cleaned and set(cleaned) <= {"0", "."} and cleaned.count(".") <= 1 and "0" in cleaned else parse_units(cleaned, places)
    else:
        parsed = int(cleaned)
    if not minimum <= parsed <= maximum:
        raise ValueError("Значение вне допустимого диапазона.")
    return parsed
