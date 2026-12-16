from dataclasses import replace

import pytest

from bot.services.db.wallet_funding_repository import WalletFunding
from bot.services.wallet_funding import parse_units


@pytest.mark.asyncio
async def test_wallet_funding_cost_and_duplicate_transaction(db):
    wallet_id = await db.wallets.add_wallet("LTC", "test-wallet", "test-secret")
    funding = WalletFunding(
        wallet_id, "LTC", 800_000, 100_000_000, 100_000_000,
        100_000_000, 99_000_000, 99_000_000, 98_000_000, "A" * 64,
    )
    assert funding.credited_cost == 800_000
    assert replace(funding, kucoin_debit=49_500_000, wallet_credit=48_500_000).credited_cost == 400_000
    with pytest.raises(ValueError):
        await db.wallet_fundings.record(replace(funding, wallet_credit=100_000_000), 10)
    identifier = await db.wallet_fundings.record(funding, 10)
    assert identifier
    assert await db.wallet_fundings.record(replace(funding, tx_hash="a" * 64), 11) is None
    assert tuple((await db.wallet_fundings.totals())[0]) == ("LTC", 98_000_000, 800_000, 1_000_000, 1_000_000)
    stored = await db.wallet_fundings.get(identifier)
    assert stored["created_by"] == 10
    assert stored["tx_hash"] == "a" * 64
    assert (await db.wallets.get_wallet(wallet_id)).balance == 0


def test_input_precision():
    assert parse_units("8 000,05", 2) == 800_005
    assert parse_units("0,00000001", 8) == 1
    for value in ("NaN", "-1", "0", "1e2", "0,000000001"):
        with pytest.raises(ValueError):
            parse_units(value, 8)


@pytest.mark.asyncio
async def test_net_receipt_keeps_all_in_cost_and_prevents_replay(db):
    wallet = await db.wallets.add_wallet("LTC", "net-wallet", "test-secret")
    net = 98_000_000
    funding = WalletFunding(wallet, "LTC", 800_000, 100_000_000, net, net, net,
                            net, net, "b" * 64, net_only=True)
    identifier = await db.wallet_fundings.record(funding, 10)
    stored = await db.wallet_fundings.get(identifier)
    assert stored["net_only"] == 1
    assert stored["credited_cost_kopecks"] == 800_000
    assert await db.wallet_fundings.record(funding, 10) is None


@pytest.mark.asyncio
async def test_purchase_allocation_uses_only_order_volume_and_preserves_batch(db):
    await db.users.add_or_update_user(777, "tester", "Test", "Buyer")
    wallet = await db.wallets.add_wallet("LTC", "purchase-wallet-address", "test-private-key")
    order_values = dict(
        user_id=777, username="tester", crypto_type="LTC", amount_rub=5500,
        amount_crypto=0.49, rate=9000, fee_percent=10, crypto_address="test-buyer-address",
        network_fee_crypto=0.00002,
    )
    one = await db.orders.create_order(**order_values)
    two = await db.orders.create_order(**order_values)
    for order_id in (one, two):
        assert await db.orders.update_order_status(order_id, "paid", expected_status="pending")
    draft = WalletFunding(wallet, "LTC", 800_000, 100_000_000, 100_000_000,
                          100_000_000, 99_000_000, 99_000_000, 98_000_000, "a" * 64)
    funding = await db.wallet_fundings.record(draft, 10, order_id=one)

    assert funding
    assert tuple(await db.wallet_fundings.get_order_cost(one)) == (funding, 400_000, 16, 0)
    assert await db.wallet_fundings.available_for_order(two) == []
    with pytest.raises(ValueError, match="свободного объёма"):
        await db.wallet_fundings.allocate(funding, two, 10)
    with pytest.raises(ValueError, match="наличие привязки"):
        await db.wallet_fundings.record(replace(draft, tx_hash="b" * 64), 10, order_id=one)
    assert len(await db.wallet_fundings.list_recent()) == 1
    assert await db.wallet_fundings.get_order_cost(two) is None


@pytest.mark.asyncio
async def test_procurement_requires_current_operator_and_saves_with_funding(db):
    await db.users.add_or_update_user(777, "tester", "Test", "Buyer")
    wallet = await db.wallets.add_wallet("LTC", "procurement-wallet", "test-secret")
    order_id = await db.orders.create_order(
        user_id=777, username="tester", crypto_type="LTC", amount_rub=5500,
        amount_crypto=0.49, rate=9000, fee_percent=10, crypto_address="test-buyer",
        network_fee_crypto=0.00002,
    )
    await db.procurements.start(order_id, 10)
    assert await db.procurements.get(order_id) is None
    assert await db.orders.update_order_status(order_id, "paid", expected_status="pending")
    await db.procurements.start(order_id, 10)
    await db.procurements.start(order_id, 11)
    assert not await db.procurements.advance(order_id, 11, 0, {})
    assert await db.procurements.take(order_id, 11, 10, 0)
    assert not await db.procurements.take(order_id, 12, 10, 0)
    for stage in (0, 1, 2, 3, 4, 5, 7, 8, 10, 11, 12):
        assert await db.procurements.advance(order_id, 11, stage, {"wallet_id": wallet})
    draft = WalletFunding(wallet, "LTC", 800_000, 100_000_000, 100_000_000,
                          100_000_000, 99_000_000, 99_000_000, 98_000_000, "a" * 64)
    with pytest.raises(ValueError, match="Этап закупки изменился"):
        await db.wallet_fundings.record(draft, 10, order_id=order_id, expected_procurement_stage=13)
    assert not await db.wallet_fundings.list_recent()
    assert await db.wallet_fundings.get_order_cost(order_id) is None

    funding = await db.wallet_fundings.record(draft, 11, order_id=order_id, expected_procurement_stage=13)
    assert funding
    progress = await db.procurements.get(order_id)
    assert progress["stage"] == 14
    assert progress["draft"] == {"wallet_id": wallet}
    assert await db.wallet_fundings.record(draft, 11, order_id=order_id, expected_procurement_stage=13) is None
