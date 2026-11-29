"""Telegram start links for acquisition campaigns."""

import re

SHOP_ROUTES = {"btc": "BTC", "ltc": "LTC"}
_CAMPAIGN_LINK = re.compile(r"go_(btc|ltc|buy_(?:btc|ltc|usdt|trx)|sell_(?:btc|ltc|usdt|trx))_([a-z0-9_-]{1,48})")


def parse_campaign_link(payload: str) -> tuple[str | None, str | None]:
    match = _CAMPAIGN_LINK.fullmatch(payload)
    if match:
        return match[1], match[2]
    if re.fullmatch(r"src_[a-z0-9_-]{1,48}", payload):
        return None, payload[4:]
    return None, None
