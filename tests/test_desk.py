"""Grand715 admin flows through the real Dispatcher. Network transport is mocked."""

import asyncio
from unittest.mock import AsyncMock
import pytest
import pytest_asyncio
from aiogram.methods import AnswerCallbackQuery, DeleteMessage, EditMessageText, SendMessage
from aiogram.types import Message
from bot.config.settings import config
from bot.services.db import db
from bot.services.admin_queue import deliver_admin_queue
from test_client_alpha import chat as chat_fixture  # noqa: F401

CLIENT = 780001


@pytest_asyncio.fixture
async def desk(chat_fixture, monkeypatch):
    chat = chat_fixture
    monkeypatch.setattr(config, "ADMIN_IDS", [chat.id])
    await db.users.add_or_update_user(CLIENT, "buyer", "A & B")
    chat.out = 0
    chat.calls.clear()
    chat.deliveries = []
    chat.screen = ""

    async def transport(bot, method, **kwargs):
        chat.calls.append(method)
        if isinstance(method, (AnswerCallbackQuery, DeleteMessage)):
            return True
        assert isinstance(method, (SendMessage, EditMessageText)), type(method)
        if method.chat_id != chat.id:
            chat.deliveries.append(method)
            return chat.message
        if isinstance(method, SendMessage):
            chat.out += 1
        else:
            assert method.message_id == chat.message.message_id
        if method.reply_markup:
            assert all(
                len(b.callback_data.encode()) <= 64
                for row in method.reply_markup.inline_keyboard
                for b in row
                if b.callback_data
            )
        chat.screen = method.text
        chat.message = Message(
            message_id=3000 + chat.out,
            date=1,
            chat=chat.chat,
            from_user=chat.actor,
            text=method.text,
            reply_markup=method.reply_markup,
        ).as_(bot)
        return chat.message

    monkeypatch.setattr(chat.main.bot, "session", AsyncMock(side_effect=transport))

    async def keys():
        return (await db.desk.panel(chat.actor.id, chat.id))[1]

    chat.keys = keys
    return chat


async def make_order(kind="p2p_buy", status="paid"):
    oid = await db.orders.create_order(
        user_id=CLIENT,
        username="buyer",
        crypto_type="BTC",
        amount_rub=1000.27,
        amount_crypto=0.001,
        rate=1000000,
        fee_percent=1,
        crypto_address="test",
        order_type=kind,
    )
    if status != "pending":
        await db.orders.update_order_status(oid, status, expected_status="pending")
    return oid


@pytest.mark.asyncio
async def test_desk_one_message_and_search(desk):
    oid = await make_order()
    await desk.send("/admin")
    assert "Владелец" in desk.screen
    old = await desk.key("shift")
    for action in ("queue:all", f"o:{oid}", "take:", f"u:{CLIENT}", "find"):
        await desk.click(action)
    await desk.send("@BUYER")
    await desk.click(f"u:{CLIENT}")
    assert "A &amp; B" in desk.screen
    await desk.click(token=old)
    assert isinstance(desk.calls[-1], AnswerCallbackQuery)
    assert "A &amp; B" in desk.screen
    assert desk.out == 1
    old_mid = desk.message.message_id
    await desk.send("/admin")
    assert desk.out == 2 and desk.message.message_id != old_mid
    assert any(isinstance(c, DeleteMessage) and c.message_id==old_mid for c in desk.calls)
    assert (await db.clients.load(desk.actor.id, desk.id))["scene"] == "home"
    assert (await db.desk.case("o", oid))[0] == desk.id


@pytest.mark.asyncio
async def test_desk_hold_resume_and_legacy(desk):
    first = await make_order()
    second = await make_order()
    await desk.send("/admin")
    await desk.click(f"o:{first}")
    await desk.click("hold:")
    await desk.send("Требуется сверка <платежа>")
    assert "Спор открыт" in desk.screen
    assert (await db.get_order(first)).status == "paid"
    assert (await db.admin_queue.current(activate=True))[1] == second
    assert not await db.admin_queue.can_work(first, "review")
    await desk.click(token=f"admin_reject_{first}")
    assert (await db.get_order(first)).status == "paid"
    assert not any(v.startswith("review:") for v in (await desk.keys()).values())
    await desk.click("log:o:")
    assert "&lt;платежа&gt;" in desk.screen
    await desk.click(f"o:{first}")
    await desk.click("resolve:")
    await desk.send("Проверено")
    assert not (await db.desk.case("o", first))[1]
    assert (await db.admin_queue.current())[1] == second
    await db.orders.update_order_status(second, "completed")
    assert await db.admin_queue.can_work(first, "review")
    assert not desk.deliveries


@pytest.mark.asyncio
async def test_desk_decision_requires_confirmation_and_cannot_replay(desk, monkeypatch):
    oid = await make_order()
    await db.set_payment_mode("auto", desk.id)
    pay = AsyncMock(return_value={"success": False, "error": "test"})
    monkeypatch.setattr(desk.main.admin_order_service, "approve_order_auto", pay)
    await desk.send("/admin")
    await desk.click(token=f"admin_approve_{oid}")
    assert not pay.called
    await desk.click("review:")
    assert "отправку криптовалюты" in desk.screen and not pay.called
    key = await desk.key("commit:")
    await asyncio.gather(desk.click(token=key), desk.click(token=key))
    assert pay.await_count == 1 and not desk.deliveries


@pytest.mark.asyncio
async def test_desk_reject_and_setting_race(desk):
    oid = await make_order()
    await desk.send("/admin")
    await desk.click(f"o:{oid}")
    key = next(k for k, v in (await desk.keys()).items() if v.endswith(":reject"))
    await desk.click(token=key)
    assert (await db.get_order(oid)).status == "paid"
    stale = await desk.key("commit:")
    await db.desk.change(123, "o", oid, 0, "hold", "test")
    await desk.click(token=stale)
    assert (await db.get_order(oid)).status == "paid" and not desk.deliveries
    await desk.send("/admin")
    await desk.click("settings")
    await desk.click("toggle:exchange_enabled")
    await db.set_setting("exchange_enabled", "0")
    await desk.click("apply:")
    assert await db.get_setting("exchange_enabled") == "0"
    assert "уже изменился" in desk.screen


@pytest.mark.asyncio
async def test_desk_no_leaked_access_after_demotion(desk, monkeypatch):
    monkeypatch.setattr(config, "ADMIN_IDS", [99])
    await db.admins.add_admin(desk.id, 99)
    oid = await make_order()
    await desk.send("/admin")
    await desk.click(f"o:{oid}")
    key = await desk.key("review:")
    assert await db.desk.change_role(99, desk.id, "admin", "support", [99])
    await desk.click(token=key)
    await desk.click(token="admin_finance_menu")
    assert isinstance(desk.calls[-1], AnswerCallbackQuery) and desk.calls[-1].show_alert
    await desk.send("/admin")
    assert "Поддержка" in desk.screen
    assert "settings" not in (await desk.keys()).values()
    await desk.click(token=f"admin_order_manage_{oid}")
    assert "test" not in desk.screen
    await desk.click(token="admin_manage_admins")
    assert "Команда и права" not in desk.screen
    assert not desk.deliveries


@pytest.mark.asyncio
async def test_desk_support_closed_ticket_and_double_send(desk, monkeypatch):
    monkeypatch.setattr(config, "ADMIN_IDS", [99])
    assert await db.desk.change_role(99, desk.id, "none", "support", [99])
    tid = await db.tickets.create_ticket(CLIENT, "Возврат")
    await db.tickets.add_message(tid, CLIENT, False, "Текст <html>")
    await desk.send("/admin")
    await desk.click("queue:tickets")
    await desk.click(f"t:{tid}")
    assert "&lt;html&gt;" in desk.screen
    await desk.click("reply:")
    await desk.send("Ответ <тест>")
    assert len(desk.deliveries) == 1 and desk.deliveries[0].chat_id == CLIENT
    await desk.click("closing:")
    assert (await db.tickets.get_ticket(tid)).status == "open"
    key = await desk.key("close:")
    await desk.click(token=key)
    await desk.click(token=key)
    assert (await db.tickets.get_ticket(tid)).status == "closed"
    assert len(desk.deliveries) == 2
    assert not await db.tickets.add_message(tid, desk.id, True, "late")
    assert len(await db.tickets.get_messages(tid)) == 2


@pytest.mark.asyncio
async def test_desk_staff_grant_and_revoke(desk):
    await desk.send("/admin")
    await desk.click("find")
    await desk.send(str(CLIENT))
    await desk.click(f"u:{CLIENT}")
    await desk.click(f"staff:{CLIENT}")
    await desk.click(f"role:{CLIENT}:none:operator")
    assert not await db.admins.is_admin(CLIENT)
    await desk.click("grant:")
    assert (await db.desk.staff(CLIENT, config.ADMIN_IDS))[0] == "operator"
    await desk.click("team:")
    await desk.click(f"staff:{CLIENT}")
    await desk.click(f"role:{CLIENT}:operator:remove")
    await desk.click("grant:")
    assert not await db.admins.is_admin(CLIENT)
    assert not await db.desk.change_role(CLIENT, desk.id, "owner", "remove", [desk.id])
    assert not await db.desk.change_role(desk.id, desk.id, "owner", "remove", [desk.id])


@pytest.mark.asyncio
async def test_desk_exclusive_claim_and_shift_release(desk):
    oid = await make_order()
    outcomes = await asyncio.gather(*(db.desk.change(uid, "o", oid, 0, "take") for uid in (desk.id, CLIENT)))
    assert sum(outcomes) == 1
    winner = (await db.desk.case("o", oid))[0]
    await db.desk.shift(winner, False)
    assert (await db.desk.case("o", oid))[0] is None
    await db.desk.shift(desk.id, False)
    bot = AsyncMock()
    await deliver_admin_queue(bot, db, {})
    assert not bot.send_message.called
    await desk.send("/admin")
    await desk.click("shift")
    await desk.click("duty:on")
    await deliver_admin_queue(bot, db, {})
    assert bot.send_message.await_count == 1
    assert not bot.send_document.called


@pytest.mark.asyncio
async def test_desk_new_ticket_reply_cancels_close(desk):
    tid = await db.tickets.create_ticket(CLIENT, "Помощь")
    await db.tickets.add_message(tid, CLIENT, False, "Вопрос")
    await desk.send("/admin")
    await desk.click(token=f"admin_ticket_close_{tid}")
    await desk.click("closing:")
    await db.tickets.add_message(tid, CLIENT, False, "Уточнение")
    await desk.click("close:")
    assert "Уточнение" in desk.screen and not desk.deliveries
    assert (await db.tickets.get_ticket(tid)).status == "open"


@pytest.mark.asyncio
async def test_desk_expired_confirmation(desk):
    oid = await make_order()
    await desk.send("/admin")
    await desk.click(f"o:{oid}")
    await desk.click("review:")
    token = await desk.key("commit:")
    async with db.desk.write() as c:
        await c.execute("UPDATE desk_panels SET updated_at=datetime('now','-6 minutes')")
    await desk.click(token=token)
    assert (await db.get_order(oid)).status == "paid" and not desk.deliveries
    assert "устарело" in desk.calls[-1].text


@pytest.mark.asyncio
async def test_desk_details_back(desk):
    oid = await make_order(status="pending")
    await db.admin_queue.enqueue_details(oid)
    await desk.send("/admin")
    await desk.click(f"o:{oid}")
    await desk.click(token=f"admin_enter_payment_details_{oid}")
    assert "Введите платёжные" in desk.screen
    await desk.click(token=f"admin_order_manage_{oid}")
    assert "Ждём оплаты" in desk.screen and desk.out == 1 and not desk.deliveries


@pytest.mark.asyncio
async def test_desk_details_recovery_uses_saved_only_once(desk):
    oid = await make_order(status="pending")
    await db.admin_queue.enqueue_details(oid)
    assert await db.orders.claim_manual_details(oid, "A & B")
    assert not await db.orders.claim_manual_details(oid, "C")
    await desk.send("/admin")
    await desk.click(f"o:{oid}")
    key = await desk.key("retry:")
    await desk.click(token=key)
    await desk.click(token=key)
    assert len(desk.deliveries) == 1 and "A &amp; B" in desk.deliveries[0].text
    assert not await db.admin_queue.current()


@pytest.mark.asyncio
async def test_desk_old_clear_button_cannot_delete_active_order(desk, monkeypatch):
    oid = await make_order()
    monkeypatch.setattr(db, "_backup_db", AsyncMock())
    await desk.send("/admin")
    await desk.click(token="admin_orders_clear_execute")
    assert (await db.get_order(oid)).status == "paid"
    await desk.click("purge_confirm:")
    assert "отменено" in desk.screen and (await db.get_order(oid)).status == "paid"


async def start_procurement(desk, coin="BTC"):
    wallet_id = await db.wallets.add_wallet(coin, "test-wallet", "test-secret")
    oid = await db.orders.create_order(
        user_id=CLIENT, username="buyer", crypto_type=coin, amount_rub=5500,
        amount_crypto=0.001 if coin == "BTC" else 1.0, rate=4000000 if coin == "BTC" else 4000,
        fee_percent=20, crypto_address="test", order_type="shop", network_fee_crypto=0.000008,
    )
    await db.orders.update_order_status(oid, "paid", expected_status="pending")
    await desk.send("/admin")
    await desk.click(f"o:{oid}")
    await desk.click(token=f"procure_open_{oid}")
    await desk.click(token=f"procure_step_{oid}_0")
    assert "Готовый откуп" in desk.screen
    return oid, wallet_id


@pytest.mark.asyncio
@pytest.mark.parametrize("coin,amount,units", [("BTC", "0,00258", 258000), ("LTC", "2.75", 275000000)])
async def test_procurement_short_form(desk, coin, amount, units):
    oid, wallet = await start_procurement(desk, coin)
    await desk.send("10000 114,59 0.0003")
    assert "нужно хотя бы" in desk.screen
    assert (await db.procurements.get(oid))["stage"] == 1
    await desk.send(f"10000 114,59 {amount}")
    assert "Выберите кошелёк" in desk.screen
    await desk.click(token=f"procure_back_{oid}_11")
    assert "Готовый откуп" in desk.screen
    await desk.send(f"10000 114,59 {amount}")
    await desk.click(token=f"procure_wallet_{oid}_{wallet}")
    desk.restart()
    await desk.send("a" * 64)
    assert "Потрачено" in desk.screen and "Комиссия Bybit" not in desk.screen
    assert not await db.wallet_fundings.list_recent()
    await desk.click(token=f"procure_step_{oid}_13")
    await desk.click(token=f"procure_step_{oid}_13")
    assert (await db.procurements.get(oid))["stage"] == 14
    assert len(await db.wallet_fundings.list_recent()) == 1
    cost = await db.wallet_fundings.get_order_cost(oid)
    f = await db.wallet_fundings.get(cost[0])
    assert (f["wallet_credit"], f["usdt_units"], f["net_only"]) == (units, 114590000, 1)
    assert f["credited_cost_kopecks"] == 1000000
    assert (await db.get_order(oid)).status == "paid"
    assert desk.out == 1


@pytest.mark.asyncio
async def test_procurement_go_back_skips_fee_steps(desk):
    oid, wallet = await start_procurement(desk)
    await desk.send("10000 114,59 0.00258")
    await desk.click(token=f"procure_back_{oid}_11")
    for value, expected in [("10000", 2), ("120", 3), ("90", 4), ("0.002", 5),
                            ("0.002", 7), ("0.0021", 7), ("0.001943", 8), ("0.001943", 10)]:
        await desk.send(value)
        assert (await db.procurements.get(oid))["stage"] == expected
        assert "комисси" not in desk.screen.lower()
    for stage, expected in [(10, 8), (8, 7), (7, 5)]:
        await desk.click(token=f"procure_back_{oid}_{stage}")
        assert (await db.procurements.get(oid))["stage"] == expected


@pytest.mark.asyncio
async def test_procurement_auto_fees_partial_usdt(desk):
    oid, wallet = await start_procurement(desk)
    for value in ["10000", "120", "90", "0.002"]:
        await desk.send(value)
    for value in ["0.002", "0.001943", "0.001943", "0.001943"]:
        await desk.send(value)
    await desk.click(token=f"procure_wallet_{oid}_{wallet}")
    await desk.send("b" * 64)
    assert "Комиссия Bybit: 0.000057 BTC" in desk.screen
    assert "Комиссия KuCoin: 0 BTC" in desk.screen
    await desk.click(token=f"procure_step_{oid}_13")
    cost = await db.wallet_fundings.get_order_cost(oid)
    record = await db.wallet_fundings.get(cost[0])
    assert record["net_only"] == 0 and record["credited_cost_kopecks"] == 750000
    assert record["bybit_debit"] - record["kucoin_credit"] == 5700
    assert desk.out == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("stage", [6, 9])
async def test_procurement_resume_old_fee_prompt(desk, stage):
    oid, _ = await start_procurement(desk)
    async with db.desk.write() as conn:
        await conn.execute("UPDATE order_procurements SET stage=? WHERE order_id=?", (stage, oid))
    await desk.click(token=f"procure_open_{oid}")
    assert (await db.procurements.get(oid))["stage"] == stage + 1
    assert "поступило" in desk.screen and "комисси" not in desk.screen.lower()


@pytest.mark.asyncio
async def test_notification_opens_order_at_bottom(desk):
    oid = await make_order("shop")
    await desk.send("/admin")
    prior = desk.message.message_id
    notice = prior + 100
    desk.message = desk.message.model_copy(update={"message_id": notice}).as_(desk.main.bot)
    await desk.click(token=f"admin_order_manage_{oid}")
    assert desk.out == 2 and f"№{oid}" in desk.screen
    deleted = [c.message_id for c in desk.calls if isinstance(c, DeleteMessage)]
    assert prior in deleted and notice not in deleted
    assert (await db.get_order(oid)).status == "paid"
