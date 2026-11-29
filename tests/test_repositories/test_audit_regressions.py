from dataclasses import replace

import pytest
from aiogram.fsm.storage.base import StorageKey

from bot.services.db.order_prompt_storage import OrderPromptStorage


@pytest.mark.asyncio
async def test_referral_chain_uses_the_first_committed_invitation(db):
    for user_id in (10, 20, 30, 40):
        await db.users.add_or_update_user(user_id, f"user{user_id}", "Test")
    assert await db.users.set_referrer(20, 10)
    assert await db.users.set_referrer(30, 20)
    assert not await db.users.set_referrer(30, 40)
    assert not await db.users.set_referrer(10, 30)
    assert not await db.users.set_referrer(40, 99)
    await db.partners.add_referral_link(40, 30, 1)
    assert await db.partners.get_referrers_chain(30, 3) == [(20, 1), (10, 2)]
    assert await db.partners.get_downline_count(10, level=2) == 1
    assert await db.partners.get_downline_count(40) == 0


@pytest.mark.asyncio
async def test_order_prompt_restores_only_allowlisted_ids(db):
    first = OrderPromptStorage(db._connection)
    key = StorageKey(bot_id=1, chat_id=20, user_id=20)
    await first.set_data(key, {"order_id": 53, "unrelated": "discard"})
    await first.set_state(key, "ExchangeStates:uploading_receipt")
    other = replace(key, chat_id=21, user_id=21)
    await first.set_data(other, {"wallet_key": "discard"})
    await first.set_state(other, "AdminStates:wallet_setup")

    second = OrderPromptStorage(db._connection)
    assert await second.get_state(key) == "ExchangeStates:uploading_receipt"
    assert await second.get_data(key) == {"order_id": 53}
    assert await second.get_state(other) is None
    await second.set_state(key, None)
    assert await OrderPromptStorage(db._connection).get_state(key) is None


@pytest.mark.asyncio
async def test_acquisition_counts_distinct_new_customers(db):
    await db.users.add_or_update_user(20, "buyer", "Buyer")
    await db.users.record_acquisition_source(20, "card")
    await db.users.record_acquisition_source(20, "site")
    assert [tuple(row) for row in await db.users.acquisition_stats()] == [("card", 1, 0)]
    for _ in range(2):
        order_id = await db.orders.create_order(
            user_id=20, username="buyer", crypto_type="BTC", amount_rub=5500,
            amount_crypto=0.001, rate=5_000_000, fee_percent=10, crypto_address="test-address",
        )
        await db.orders.update_order_status(order_id, "completed")
    assert [tuple(row) for row in await db.users.acquisition_stats()] == [("card", 1, 1)]


@pytest.mark.asyncio
async def test_referral_reward_uses_recorded_commission(db, monkeypatch):
    from bot.services import partner_service

    monkeypatch.setattr(partner_service, "db", db)
    await db.partners.update_settings({
        "enabled": 1, "commission_source": "fee",
        "level_rewards": '[{"level":1,"type":"percent","value":10}]',
    })
    await db.users.add_or_update_user(10, "referrer", "Test")
    await db.users.add_or_update_user(20, "buyer", "Test")
    await db.users.set_referrer(20, 10)
    order_id = await db.orders.create_order(
        user_id=20, username="buyer", crypto_type="BTC", amount_rub=5500,
        amount_crypto=0.001, rate=5_000_000, fee_percent=10, crypto_address="test-address",
        commission_rub=900,
    )
    await partner_service.partner_service.process_order_reward(await db.get_order(order_id))
    earnings = await db.users.get_referral_earnings(10)
    assert len(earnings) == 1
    assert earnings[0]["amount"] == 90
