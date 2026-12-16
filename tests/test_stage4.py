"""Stage 4 acceptance with mocked Telegram and a disposable SQLite database."""

# Pytest discovers the shared fixtures by their imported names.
# ruff: noqa: F811
import asyncio
from unittest.mock import AsyncMock
import pytest
from bot.services.db import db as live
from bot.services.coupon_service import coupon_service, thresholds
from bot.admin.broadcast import recipients
from bot.services.db.order_repository import DiscountUnavailable
from bot.services.admin_order_service import AdminOrderService
from test_client_alpha import chat  # noqa:F401
from test_desk import desk, chat_fixture, CLIENT, make_order  # noqa:F401
from test_operations import employee, purchase, checked, OP

pytestmark = pytest.mark.asyncio
RULE = {
    "orders": 2,
    "discount_type": "percent",
    "discount_value": 5,
    "discount_on": "commission",
    "valid_days": 10,
}


async def order(db, uid, status):
    await db.users.add_or_update_user(uid, "buyer", "buyer")
    oid = await db.orders.create_order(uid, "buyer", "BTC", 2500, 0.0001, 2300000, 20, "offline")
    if status != "pending":
        assert await db.orders.update_order_status(oid, status, expected_status="pending")
    return await db.get_order(oid)


def caption(chat):
    return next(
        m.media.caption for m in reversed(chat.calls) if hasattr(getattr(m, "media", None), "caption")
    )


async def test_progress_and_retry(db):
    await db.settings.set_json_setting("activity_coupon_config", dict(enabled=True, thresholds=[RULE, RULE]))
    await db.set_setting("spin_threshold", "2")
    for status in ("cancelled", "pending", "paid", "completed"):
        o = await order(db, CLIENT, status)
        await coupon_service.completed(db, o)
    assert not await db.coupons.get_user_coupons(CLIENT)
    assert (await db.get_user(CLIENT)).total_exchanges == 1
    o = await order(db, CLIENT, "completed")
    await asyncio.gather(*(coupon_service.completed(db, o) for _ in range(4)))
    user = await db.get_user(CLIENT)
    assert (user.total_exchanges, user.available_spins) == (2, 1)
    coupons = await db.coupons.get_user_coupons(CLIENT)
    assert len(coupons) == 1 and coupons[0].max_uses_per_user == 1
    assert len(await db.desk.rows("SELECT * FROM activity_awards")) == 1
    assert not await db.coupons.get_user_coupons(CLIENT + 10)


async def test_operator_completion_includes_ticket(db, monkeypatch):
    await employee(db, monkeypatch)
    o, w = await purchase(db)
    await checked(db, o)
    await db.set_setting("spin_threshold", "1")
    manager = AsyncMock()
    manager.update_balance.return_value = {"success": True, "balance": 0.01}
    manager.send_transaction_real.return_value = {"success": True, "tx_hash": "d" * 64}
    service = AdminOrderService(db, manager)
    monkeypatch.setattr(service, "_notify_user_about_completion", AsyncMock())
    result = await service.approve_order_auto(o.id, OP, AsyncMock(), as_operator=True)
    assert result["success"]
    assert await db.get_available_spins(o.user_id) == 1
    await coupon_service.completed(db, o)
    assert await db.get_available_spins(o.user_id) == 1


async def test_award_rollback(db):
    o = await order(db, CLIENT, "completed")
    await db.settings.set_json_setting(
        "activity_coupon_config", dict(enabled=True, thresholds=[dict(RULE, orders=1)])
    )
    async with db.desk.write() as c:
        await c.execute("""CREATE TRIGGER broken_award BEFORE INSERT ON activity_awards BEGIN
            SELECT RAISE(ABORT,'rollback'); END""")
    await coupon_service.completed(db, o)
    assert not await db.coupons.get_user_coupons(CLIENT)
    assert (await db.get_user(CLIENT)).total_exchanges == 1
    async with db.desk.write() as c:
        await c.execute("DROP TRIGGER broken_award")
    await coupon_service.completed(db, o)
    assert len(await db.coupons.get_user_coupons(CLIENT)) == 1
    assert (await db.get_user(CLIENT)).total_exchanges == 1


async def test_coupon_dates_and_limits(db):
    await order(db, CLIENT, "pending")
    cid = await db.coupons.create_coupon("TWO", "percent", 5, max_uses_per_user=2)

    async def claim(request_id=None):
        return await db.orders.create_order(
            CLIENT, "buyer", "BTC", 2500, 0.0001, 2300000, 20, "test", coupon_id=cid, request_id=request_id
        )

    async with db.desk.write() as c:
        await c.execute("UPDATE coupons SET valid_from=datetime('now','+1 day')")
    assert not (await db.coupons.validate_coupon("TWO", CLIENT, 2500))[0]
    assert not await db.coupons.get_user_coupons(CLIENT)
    with pytest.raises(DiscountUnavailable):
        await claim()
    async with db.desk.write() as c:
        await c.execute("UPDATE coupons SET valid_from=datetime('now','-1 day')")
    await claim("new-order")
    assert len(await db.coupons.get_user_coupons(CLIENT)) == 1
    await claim()
    assert not await db.coupons.get_user_coupons(CLIENT)
    with pytest.raises(DiscountUnavailable):
        await claim()


async def test_welcome_and_progress(chat):
    assert not thresholds(dict(enabled=True, thresholds=[{}, dict(RULE, discount_value=101)]))
    await live.settings.set_json_setting("welcome_coupon_config", dict(RULE, enabled=True))
    await live.settings.set_json_setting("activity_coupon_config", dict(enabled=True, thresholds=[RULE]))
    assert sum(await asyncio.gather(*(coupon_service.give_welcome_coupon(chat.id) for _ in range(3)))) == 1
    await chat.click("user_bonus")
    assert "После 2" in caption(chat) and "Доступно купонов · 1" in caption(chat)
    for i in range(4):
        await live.coupons.create_coupon(f"PUBLIC{i}", "percent", 10)
    await chat.click("user_my_coupons")
    await chat.click("coupons:1")
    assert "PUBLIC" in caption(chat) and chat.out == 2


async def test_assistant_order_and_cancel(chat):
    o = await order(live, chat.id, "paid")
    stranger = await order(live, CLIENT, "processing")
    await chat.click("nav:help")
    await chat.click("fox:menu")
    assert f"fox:order:{stranger.id}" not in (await chat.keys()).values()
    await chat.click(f"fox:order:{o.id}")
    assert "проверку" in caption(chat)
    await chat.click("fox:ticket:")
    assert not await live.desk.rows("SELECT * FROM tickets")
    await chat.click("fox:order:")
    await chat.click("user_order_details_")
    assert f"fox:order:{o.id}" in (await chat.keys()).values()
    await chat.click(token=f"fox:ticket:{stranger.id}")
    assert not await live.desk.rows("SELECT * FROM tickets")
    assert chat.out == 2


async def test_assistant_expired(chat):
    o = await order(live, chat.id, "pending")
    async with live.desk.write() as c:
        await c.execute(
            "UPDATE exchange_orders SET created_at=datetime('now','-30 days'),manual_payment_details='private'"
        )
    await chat.click("grand_help")
    await chat.click("fox:menu")
    await chat.click(f"fox:order:{o.id}")
    assert "Срок оплаты истёк" in caption(chat) and "private" not in caption(chat)
    assert (await live.get_order(o.id)).status == "pending"


async def test_consents(chat):
    await chat.click("user_back_profile")
    await chat.click("user_settings")
    assert not await recipients("all")
    await chat.click("news:on")
    assert await recipients("all") == [chat.id]
    await chat.click("news:off")
    assert not await recipients("all")
    assert (await live.get_user(chat.id)).notifications_enabled
    await chat.click(token="news:on")
    assert not await recipients("all")


async def subscribe(*ids):
    async with live.desk.write() as c:
        await c.executemany("INSERT INTO marketing_opt_in(uid) VALUES(?)", [(uid,) for uid in ids])


async def test_segments_and_suppression(desk):
    for uid in range(CLIENT, CLIENT + 5):
        await order(live, uid, "completed" if uid != CLIENT else "cancelled")
    await order(live, CLIENT + 2, "completed")
    await subscribe(*range(CLIENT, CLIENT + 5))
    async with live.desk.write() as c:
        await c.execute("UPDATE users SET is_banned=1 WHERE user_id=?", (CLIENT + 3,))
        await c.execute("UPDATE users SET notifications_enabled=0 WHERE user_id=?", (CLIENT + 4,))
        await c.execute(
            "UPDATE exchange_orders SET completed_at=datetime('now','-31 days') WHERE user_id=?",
            (CLIENT + 2,),
        )
    assert await recipients("all") == [CLIENT, CLIENT + 1, CLIENT + 2]
    assert await recipients("new") == [CLIENT]
    assert await recipients("once") == [CLIENT + 1]
    assert await recipients("inactive") == await recipients("repeat") == [CLIENT + 2]


async def test_campaign_frozen_and_stale(desk):
    for uid in (CLIENT + 1, CLIENT + 2):
        await order(live, uid, "completed")
    await subscribe(CLIENT, CLIENT + 1)
    await desk.send("/admin")
    await desk.click("market:home")
    await desk.click("market:audience")
    await desk.click("market:compose:all")
    await desk.send("<b>offline</b>")
    assert not desk.deliveries
    tok = await desk.key("market:send")
    await subscribe(CLIENT + 2)
    await live.set_user_notifications(CLIENT, False)
    await desk.click(token=tok)
    await desk.click(token=tok)
    assert [m.chat_id for m in desk.deliveries] == [CLIENT + 1]
    assert tuple((await live.desk.rows("SELECT total,sent,failed,skipped FROM campaigns"))[0]) == (2, 1, 0, 1)
    await desk.click("market:home")
    await desk.click("market:history")
    assert "2 / 1 / 0 / 1" in desk.screen


async def test_campaign_cancel_timeout(desk):
    await subscribe(CLIENT)
    await desk.send("/admin")
    for action in ("market:home", "market:audience", "market:compose:all"):
        await desk.click(action)
    await desk.send("offline")
    token = await desk.key("market:send")
    await desk.click("market:home")
    await desk.click(token=token)
    await desk.click("market:audience")
    await desk.click("market:compose:all")
    await desk.send("again")
    async with live.desk.write() as c:
        await c.execute("UPDATE desk_panels SET updated_at=datetime('now','-10 minutes')")
    await desk.click("market:send")
    assert not desk.deliveries
    assert not await live.desk.rows("SELECT * FROM campaigns")


async def test_monitor(desk, monkeypatch):
    oid = await make_order("shop")
    async with live.desk.write() as c:
        await c.execute("UPDATE exchange_orders SET paid_at=datetime('now','-16 minutes')")
    await desk.send("/admin")
    assert "Ожидание от 15 минут · 1" in desk.screen
    await desk.click("monitor:status")
    monkeypatch.setattr(desk.main.order_service, "get_shop_rate", AsyncMock(side_effect=[4500000, None]))
    await desk.click("monitor:check")
    assert "SQLite · в порядке" in desk.screen and "нет расчёта" in desk.screen
    await desk.click("monitor:waiting")
    await desk.click(f"o:{oid}")
    assert desk.out == 1 and not desk.deliveries


async def test_operator_no_marketing_or_monitor(desk, monkeypatch):
    await employee(live, monkeypatch, desk.id)
    await desk.send("/admin")
    assert not any(v.startswith(("market:", "monitor:")) for v in (await desk.keys()).values())
    await desk.click(token="admin_broadcast")
    assert not desk.deliveries and not await live.desk.rows("SELECT * FROM campaigns")


async def test_profile_completed_only(db):
    for status in ("pending", "completed", "cancelled", "completed"):
        o = await order(db, CLIENT, status)
    async with db.desk.write() as c:
        await c.execute(
            """INSERT INTO financial_records(record_type,category,amount,currency,order_id)
            VALUES('expense','staff_payout',1000,'RUB',?)""",
            (o.id,),
        )
    stats = await db.get_user_stats(CLIENT)
    assert stats["total_orders"] == await db.users.count_vip_exchanges(CLIENT) == 1
    assert stats["total_volume"] == 2500


async def test_edit_threshold_and_reject_stale_deletion(desk):
    await live.settings.set_json_setting("activity_coupon_config", dict(enabled=True, thresholds=[RULE]))
    await desk.send("/admin")
    await desk.click("market:home")
    await desk.click(token="admin_edit_activity_coupon")
    await desk.click(token="admin_activity_edit_threshold")
    key = desk.message.reply_markup.inline_keyboard[0][0].callback_data
    assert key.startswith("threshold:")
    await desk.click(token=key)
    await desk.click(token="activity_threshold_type_percent")
    await desk.send("7")
    await desk.click(token="activity_threshold_on_commission")
    await desk.send("15")
    assert desk.out == 1
    expected = [dict(RULE, discount_value=7, valid_days=15)]
    assert (await live.settings.get_json_setting("activity_coupon_config"))["thresholds"] == expected
    await desk.click(token="admin_activity_remove_threshold")
    old = desk.message.reply_markup.inline_keyboard[0][0].callback_data
    await live.settings.set_json_setting("activity_coupon_config", dict(enabled=True, thresholds=[RULE]))
    await desk.click(token=old)
    assert (await live.settings.get_json_setting("activity_coupon_config"))["thresholds"] == [RULE]


async def test_support_handoff_only_after_text(chat, monkeypatch):
    from bot.handlers import tickets

    notify = AsyncMock()
    monkeypatch.setattr(tickets, "notify_admins", notify)
    o = await order(live, chat.id, "paid")
    await chat.click("nav:help")
    await chat.click("fox:menu")
    await chat.click("fox:order:")
    await chat.click("fox:ticket:")
    assert not notify.called
    await chat.send("Прошу проверить статус")
    rows = await live.desk.rows("SELECT user_id,subject FROM tickets")
    assert tuple(rows[0]) == (chat.id, f"Заявка №{o.public_order_number or o.id}")
    assert notify.await_count == 1 and chat.out == 2


async def test_subscription_before_first_campaign(desk):
    await desk.send("/admin")
    await desk.click("market:home")
    await desk.click("market:audience")
    assert "Получателей пока нет" in desk.screen
    assert not any(v.startswith("market:compose") for v in (await desk.keys()).values())


async def test_welcome_default_is_disabled_and_uses_preview(desk):
    assert not await coupon_service.give_welcome_coupon(CLIENT)
    await desk.send("/admin")
    await desk.click("market:home")
    await desk.click(token="admin_edit_welcome_coupon")
    await desk.click(token="admin_welcome_toggle_enabled")
    assert await coupon_service.give_welcome_coupon(CLIENT)
    c = (await live.coupons.get_user_coupons(CLIENT))[0]
    assert (c.discount_type, c.discount_on, c.discount_value, c.max_uses_total) == (
        "percent",
        "commission",
        5,
        1,
    )


async def test_live_order_and_ticket_badge(chat):
    await live.set_setting("spin_threshold", "1")
    o = await order(live, chat.id, "completed")
    await coupon_service.completed(live, o)
    await chat.click("user_order_history")
    await chat.click(f"user_order_details_{o.id}")
    assert "начислен билет" in caption(chat)
    await chat.click("user_bonus")
    assert "Билетов · 1" in caption(chat) and chat.out == 2


async def test_backup_exclusive_and_recoverable(db, tmp_path):
    import sqlite3
    from contextlib import closing
    from pathlib import Path
    from scripts.check_stage4 import backup, state

    o = await order(db, CLIENT, "completed")
    old = Path(db._connection.db_path).absolute()
    first = tmp_path / "before.db"
    restored = tmp_path / "restored.db"
    backup(old, first)
    with pytest.raises(FileExistsError):
        backup(old, first)
    backup(first, restored)
    with closing(sqlite3.connect(first)) as a, closing(sqlite3.connect(restored)) as b:
        assert state(a) == state(b)
        assert b.execute("select id from exchange_orders").fetchone() == (o.id,)
    assert first.stat().st_mode & 0o077 == 0
