import re
import time
from decimal import Decimal
from email.utils import formatdate
from unittest.mock import AsyncMock

import pytest

from bot.services.order_service import OrderService


@pytest.mark.asyncio
@pytest.mark.parametrize("coin,asset,spot,previous,expected", [
    ("BTC", "bitcoin", 3650837, "16666666.67", 3760943.90),
    ("LTC", "litecoin", 3457.41, "3813.83", 3463.99),
])
async def test_live_quote_ignores_old_deposit(db, crypto_api, mock_crypto_api, monkeypatch,
                                             coin, asset, spot, previous, expected):
    old_cost = AsyncMock(return_value=Decimal(previous))
    monkeypatch.setattr(db.wallet_fundings, "latest_unit_cost_rub", old_cost)
    endpoint = re.compile(re.escape(crypto_api.COINGECKO_API_URL) + r"\?.*include_last_updated_at=true")
    mock_crypto_api.get(endpoint, payload={asset: {"rub": spot, "last_updated_at": int(time.time())}})
    service = OrderService(db, crypto_api)
    try:
        assert round(await service.get_shop_rate(coin), 2) == expected
        for mode, value in [("rub", 10000), ("crypto", 0.001 if coin == "BTC" else 1)]:
            quote = await service.calculate_order(coin, mode, value)
            assert quote["rate"] == expected
        old_cost.assert_not_awaited()
        crypto_api._cache[coin]["timestamp"] -= 61
        mock_crypto_api.get(endpoint, payload={asset: {"rub": spot * 0.9, "last_updated_at": int(time.time())}})
        assert await service.get_shop_rate(coin) == pytest.approx(expected * 0.9, abs=0.01)
    finally:
        await crypto_api.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("age,currency,amount,expected", [
    (0, "RUB", "3453.26", 3453.26),
    (86400, "RUB", "6383.10", None),
    (0, "USD", "41.20", None),
    (0, "RUB", "NaN", None),
])
async def test_stale_primary_needs_valid_fallback(crypto_api, mock_crypto_api, age, currency, amount, expected):
    mock_crypto_api.get(re.compile(re.escape(crypto_api.COINGECKO_API_URL) + ".*"),
                        payload={"litecoin": {"rub": 6383.1, "last_updated_at": int(time.time()) - 86400}})
    mock_crypto_api.get("https://api.coinbase.com/v2/prices/LTC-RUB/spot",
                        payload={"data": {"base": "LTC", "currency": currency, "amount": amount}},
                        headers={"Date": formatdate(time.time() - age, usegmt=True)})
    try:
        assert await crypto_api.get_ltc_price_rub() == expected
    finally:
        await crypto_api.close()
