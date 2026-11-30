from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from bot.services.admin_queue import deliver_admin_queue


async def make_order(db):
    return await db.orders.create_order(
        user_id=101, username="buyer", crypto_type="BTC", amount_rub=3000,
        amount_crypto=0.0005, rate=5_000_000, fee_percent=10, crypto_address="test-address",
    )


@pytest.mark.asyncio
async def test_queue_delivers_only_one_paid_order_and_never_repeats_alerts(db, monkeypatch):
    from bot.services import admin_queue

    monkeypatch.setattr(admin_queue, "config", SimpleNamespace(ADMIN_IDS=[88]))
    await db.users.add_or_update_user(101, "buyer", "Buyer")
    order_ids = [await make_order(db) for _ in range(3)]
    for order_id in order_ids:
        assert await db.orders.update_order_status(order_id, "paid", expected_status="pending")
    bot = SimpleNamespace(send_message=AsyncMock(), send_document=AsyncMock())
    await deliver_admin_queue(bot, db, {})
    await deliver_admin_queue(bot, db, {})
    assert bot.send_message.await_count == 1
    first_job = await db.admin_queue.current()
    assert (first_job[1], first_job[4]) == (order_ids[0], 3)
    assert not await db.admin_queue.can_work(order_ids[1], "review")

    assert await db.orders.update_order_status(order_ids[0], "processing", expected_status="paid")
    await deliver_admin_queue(bot, db, {})
    assert bot.send_message.await_count == 1
    assert await db.orders.update_order_status(order_ids[0], "completed", expected_status="processing")
    await deliver_admin_queue(bot, db, {})
    assert bot.send_message.await_count == 2
    assert (await db.admin_queue.current())[1] == order_ids[1]


@pytest.mark.asyncio
async def test_manual_details_release_the_queue_until_receipt(db):
    await db.users.add_or_update_user(101, "buyer", "Buyer")
    first = await make_order(db)
    second = await make_order(db)
    await db.admin_queue.enqueue_details(first)
    await db.admin_queue.enqueue_details(first)
    assert await db.orders.update_order_status(second, "paid", expected_status="pending")
    head = await db.admin_queue.current()
    assert (head[1], head[2], head[4]) == (first, "details", 2)
    await db.admin_queue.close_details(first)
    assert (await db.admin_queue.current())[1] == second
    assert await db.orders.accept_bank_receipt(first, "receipt.pdf")
    assert (await db.admin_queue.current())[1] == second
    assert await db.orders.update_order_status(second, "cancelled", expected_status="paid")
    head = await db.admin_queue.current()
    assert (head[1], head[2], head[4]) == (first, "review", 1)


@pytest.mark.asyncio
async def test_customer_sees_only_their_own_orders_with_global_positions(db):
    from bot.services.customer_queue import customer_queue_note

    await db.users.add_or_update_user(101, "buyer", "Buyer")
    await db.users.add_or_update_user(202, "another", "Another")
    first = await make_order(db)
    second = await db.orders.create_order(
        user_id=202, username="another", crypto_type="BTC", amount_rub=4000,
        amount_crypto=0.0006, rate=5_000_000, fee_percent=10, crypto_address="test-address",
    )
    assert await db.orders.accept_bank_receipt(first, "first.pdf")
    assert await db.orders.accept_bank_receipt(second, "second.pdf")
    assert await db.admin_queue.positions(202) == {second: 2}
    assert "№2" in await customer_queue_note(db, 202, second)
    assert not await customer_queue_note(db, 202, first)

    assert await db.orders.update_order_status(first, "cancelled", expected_status="paid")
    assert await db.admin_queue.positions(202) == {second: 1}
    assert "№1" in await customer_queue_note(db, 202, second)
    assert await db.orders.update_order_status(second, "cancelled", expected_status="paid")
    assert await db.admin_queue.positions(202) == {}
