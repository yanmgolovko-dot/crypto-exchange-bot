import pytest
from unittest.mock import AsyncMock, MagicMock
from bot.services.order_service import OrderService


@pytest.mark.asyncio
async def test_calculate_order_rub():
    """Тест расчёта заявки при вводе в рублях."""
    db_mock = MagicMock()
    db_mock.wallet_fundings.latest_unit_cost_rub = AsyncMock(return_value=None)
    crypto_api_mock = AsyncMock()
    crypto_api_mock.get_btc_price_rub.return_value = 5_000_000
    crypto_api_mock.get_ltc_price_rub.return_value = 10_000

    # Мокаем получение комиссии из БД
    db_mock.get_exchange_fee = AsyncMock(return_value=2.5)
    db_mock.get_setting = AsyncMock(return_value='800')
    crypto_api_mock.get_usdt_rub.return_value = 100

    service = OrderService(db_mock, crypto_api_mock)

    result = await service.calculate_order(
        crypto_type="BTC",
        input_type="rub",
        amount=10000,
        discount_percent=0
    )

    assert result is not None
    assert result['net_amount'] == 10000
    assert result['gross_amount'] == 11000
    assert result['amount_crypto'] == pytest.approx(0.00194145, abs=0.000000001)
    quote_with_displayed_market_rate = await service.calculate_order("BTC", "rub", 10_000, rate=5_000_000)
    assert quote_with_displayed_market_rate == result
    assert result['fee_percent'] == 10.0
    assert result['fee_amount'] == 1000


@pytest.mark.asyncio
async def test_calculate_order_crypto():
    """Тест расчёта заявки при вводе в крипте."""
    db_mock = MagicMock()
    db_mock.wallet_fundings.latest_unit_cost_rub = AsyncMock(return_value=None)
    crypto_api_mock = AsyncMock()
    crypto_api_mock.get_btc_price_rub.return_value = 5_000_000
    db_mock.get_exchange_fee = AsyncMock(return_value=2.5)
    db_mock.get_setting = AsyncMock(return_value='800')
    crypto_api_mock.get_usdt_rub.return_value = 100

    service = OrderService(db_mock, crypto_api_mock)

    result = await service.calculate_order(
        crypto_type="BTC",
        input_type="crypto",
        amount=0.1,
        discount_percent=0
    )

    assert result is not None
    assert result['net_amount'] == pytest.approx(515_079.68, abs=0.01)
    assert result['gross_amount'] == 528_000
    assert result['amount_crypto'] == 0.1
    assert result['fee_amount'] == pytest.approx(12_920.32, abs=0.01)

@pytest.mark.asyncio
async def test_latest_funding_sets_quote_floor():
    from decimal import Decimal

    db = MagicMock()
    db.wallet_fundings.latest_unit_cost_rub = AsyncMock(return_value=Decimal("5200343.12"))
    db.get_exchange_fee = AsyncMock(return_value=0)
    db.get_setting = AsyncMock(return_value="800")
    api = AsyncMock()
    api.get_btc_price_rub.return_value = 4_990_000
    api.get_usdt_rub.return_value = 100
    service = OrderService(db, api)

    quote = await service.calculate_order(
        "BTC", "crypto", 0.001, discount_percent=100, rate=4_990_000,
        coupon_data={"discount_on": "order", "discount_type": "fixed", "discount_value": 600},
    )
    assert quote["rate"] == 5_200_343.12
    assert quote["amount_crypto"] == 0.001
    assert quote["gross_amount"] == 6200
    assert quote["commission_rub"] == 900
    assert quote["gross_amount"] >= (quote["amount_crypto"] + quote["network_fee_crypto"]) * quote["rate"]

@pytest.mark.asyncio
@pytest.mark.parametrize("coin,market_rate,network_units", [("BTC", 5_000_000, 800), ("LTC", 3_500, 2000)])
@pytest.mark.parametrize("amount,percent,discount,expected", [
    (3_200, 10, 0, 900), (9_000, 10, 0, 900), (10_000, 10, 0, 1000),
    (6_000, 15, 0, 900), (10_000, 15, 0, 1500), (10_000, 10, 50, 900),
])
async def test_shop_markup_uses_ruble_minimum_and_existing_percentage(coin, market_rate, network_units, amount, percent, discount, expected):
    db = MagicMock()
    db.wallet_fundings.latest_unit_cost_rub = AsyncMock(return_value=None)
    db.get_exchange_fee = AsyncMock(return_value=percent)
    db.get_setting = AsyncMock(return_value=str(network_units))
    api = AsyncMock()
    api.get_usdt_rub.side_effect = AssertionError("Conversion is unnecessary for the RUB markup")
    service = OrderService(db, api)

    quote = await service.calculate_order(coin, "rub", amount, discount_percent=discount, rate=market_rate)

    assert quote["commission_rub"] == expected
    assert quote["network_fee_sat"] == network_units
    assert quote["gross_amount"] >= (quote["amount_crypto"] + quote["network_fee_crypto"]) * quote["rate"] + expected - 0.01
