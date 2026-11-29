import asyncio

import pytest

from bot.services.db.order_repository import ReserveUnavailable
from bot.services.expire_service import ExpireService


@pytest.mark.asyncio
async def test_express_booking_is_exclusive_and_protected_until_confirmation(db):
    await db.users.add_or_update_user(1001, "buyer", "Test", "Buyer")
    wallet = await db.wallets.add_wallet("BTC", "test-wallet-address", "test-private-key")
    await db.wallets.update_wallet_balance(wallet, 0.002, 0.0)
    await db.wallets.cache_confirmed_reserve(wallet, 200_000)
    data = dict(
        user_id=1001, username="buyer", crypto_type="BTC", amount_rub=6000,
        amount_crypto=0.001, rate=5_000_000, fee_percent=20,
        crypto_address="test-buyer-wallet", network_fee_crypto=0.000008,
    )
    first, second = await asyncio.gather(
        db.orders.create_order(**data, reserve_minutes=15, minimum_reserve_units=100),
        db.orders.create_order(**data, reserve_minutes=15, minimum_reserve_units=100),
        return_exceptions=True,
    )
    assert sum(isinstance(result, int) for result in (first, second)) == 1
    assert sum(isinstance(result, ReserveUnavailable) for result in (first, second)) == 1
    express_id = first if isinstance(first, int) else second
    order = await db.orders.get_order(express_id)
    assert order.fulfillment_mode == "express"
    assert order.reserve_wallet_id == wallet
    assert order.reserve_units == 100_800
    assert order.reserve_until
    assert not await db.wallets.deactivate_wallet(wallet)

    standard = await db.orders.create_order(**data)
    assert await db.orders.update_order_status(standard, "processing", expected_status="pending")
    assert not await db.orders.claim_payout_wallet(standard, wallet, 100_800)
    assert await db.orders.accept_bank_receipt(express_id, "receipt.pdf")
    await db.orders.conn.execute(
        "UPDATE exchange_orders SET reserve_until = DATETIME('now', '-1 minute') WHERE id = ?",
        (express_id,),
    )
    await db.orders.conn.commit()
    assert express_id not in await ExpireService(db).find_stale_order_ids(24)
    assert not await db.orders.has_express_reserve("BTC", 100_800, 0)
    assert await db.orders.update_order_status(express_id, "processing", expected_status="paid")
    assert await db.orders.claim_payout_wallet(express_id, wallet, 100_800)
    assert (await db.orders.get_order(express_id)).payout_wallet_id == wallet
    assert await db.orders.complete_with_finance(order, "a" * 64, 99, "test")
    assert (await db.wallets.get_wallet(wallet_id=wallet)).balance == pytest.approx(0.000992)
    assert not await db.orders.has_express_reserve("BTC", 100_800, 0)


@pytest.mark.asyncio
async def test_expired_unpaid_reservation_releases_wallet(db):
    await db.users.add_or_update_user(1001, "buyer", "Test", "Buyer")
    wallet = await db.wallets.add_wallet("LTC", "test-ltc-wallet", "test-private-key")
    await db.wallets.cache_confirmed_reserve(wallet, 200_000_000)
    identifier = await db.orders.create_order(
        user_id=1001, username="buyer", crypto_type="LTC", amount_rub=5000,
        amount_crypto=1, rate=4000, fee_percent=25, crypto_address="test-buyer",
        network_fee_crypto=0.00002, reserve_minutes=15,
    )
    await db.orders.conn.execute(
        "UPDATE exchange_orders SET reserve_until = DATETIME('now', '-1 minute') WHERE id = ?", (identifier,),
    )
    await db.orders.conn.commit()

    expire = ExpireService(db)
    assert not await db.orders.accept_bank_receipt(identifier, "late.pdf")
    assert identifier in await expire.find_stale_order_ids(24)
    assert await expire.expire_order(identifier)
    assert await db.orders.has_express_reserve("LTC", 100_002_000, 0)
