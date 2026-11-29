"""Regression coverage for discount audiences and the editable procurement card."""

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from bot.admin import promocodes
from bot.services.procurement import publish_procurement_progress


@pytest.mark.asyncio
async def test_personal_discounts_are_bound_to_resolved_telegram_id(db, monkeypatch):
    monkeypatch.setattr(promocodes, "db", db)
    await db.users.add_or_update_user(101, "grand_customer", "Test")
    await db.users.add_or_update_user(202, "other_customer", "Other")

    assert (await promocodes.resolve_discount_recipient("@GRAND_customer")).user_id == 101
    assert (await promocodes.resolve_discount_recipient("101")).user_id == 101
    assert await promocodes.resolve_discount_recipient("9223372036854775808") is None

    coupon_id = await db.coupons.create_coupon("PERSONAL", "fixed", 100, owner_id=101)
    await db.coupons.create_coupon("PUBLIC", "fixed", 100)
    promo_id = await db.promo.create_promo_code("PRIVATEPROMO", 10, owner_id=101)
    await db.promo.create_promo_code("PUBLICPROMO", 10)
    assert {coupon.code for coupon in await db.coupons.get_user_coupons(101)} == {"PERSONAL", "PUBLIC"}
    assert {coupon.code for coupon in await db.coupons.get_user_coupons(202)} == {"PUBLIC"}
    assert (await db.coupons.validate_coupon("PERSONAL", 101, 1000))[0]
    assert not (await db.coupons.validate_coupon("PERSONAL", 202, 1000))[0]
    assert (await db.promo.validate_promo_code("PRIVATEPROMO", 101))[0]
    assert not (await db.promo.validate_promo_code("PRIVATEPROMO", 202))[0]
    assert (await db.promo.validate_promo_code("PUBLICPROMO", 202))[0]
    assert not await db.coupons.use_coupon(coupon_id, 202, 1)
    assert not await db.promo.use_promo_code(promo_id, 202, 1)


@pytest.mark.asyncio
async def test_procurement_edits_same_card_through_completion(db):
    await db.users.add_or_update_user(101, "buyer", "Test")
    order_id = await db.orders.create_order(
        user_id=101, username="buyer", crypto_type="BTC", amount_rub=5500,
        amount_crypto=0.0009, rate=5_000_000, fee_percent=10, crypto_address="test-buyer",
    )
    assert await db.orders.update_order_status(order_id, "paid", expected_status="pending")
    await db.procurements.start(order_id, 20)
    bot = SimpleNamespace(
        send_message=AsyncMock(return_value=SimpleNamespace(message_id=99)),
        edit_message_text=AsyncMock(),
    )
    assert await publish_procurement_progress(db, bot, order_id)
    for stage in range(2):
        assert await db.procurements.advance(order_id, 20, stage, {})
        assert await publish_procurement_progress(db, bot, order_id)
    tx_hash = "a" * 64
    assert await db.orders.update_order_status(order_id, "processing", expected_status="paid")
    order = await db.get_order(order_id)
    assert await db.orders.complete_with_finance(order, tx_hash, 20, "Test payout")
    assert await publish_procurement_progress(db, bot, order_id)
    assert bot.send_message.await_count == 1
    assert bot.edit_message_text.await_count == 3
    assert all(call.kwargs["message_id"] == 99 for call in bot.edit_message_text.await_args_list)
    assert tx_hash in bot.edit_message_text.await_args.args[0]
