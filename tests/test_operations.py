"""Stage 3 integration with SQLite, real Telegram routing and offline wallets."""

import asyncio
from unittest.mock import AsyncMock
from dataclasses import replace
import pytest
from bot.config.settings import config
from bot.services.admin_order_service import AdminOrderService
from bot.services.db.operations_repository import bank_reference
from bot.services.db.order_repository import ShopUnavailable
from bot.services.db.wallet_funding_repository import WalletFunding
from bot.services.order_service import OrderService
from bot.services.db import db as live
from test_desk import desk, chat_fixture, make_order, CLIENT  # noqa:F401

OWNER = 7711
OP = 7712
TERMS = (600000, 850000, 10000, 500, 1500)


async def employee(db, monkeypatch, uid=OP, owner=OWNER):
    monkeypatch.setattr(config, "ADMIN_IDS", [owner])
    await db.users.add_or_update_user(uid, "staff", "operator")
    assert await db.desk.change_role(owner, uid, "none", "operator", [owner])
    await db.ops.set_terms(owner, uid, 0, TERMS)
    await db.desk.shift(uid, True)


async def purchase(db, n=1, *, total=5000, express=True, funded=True):
    await db.users.add_or_update_user(CLIENT, "buyer", "customer")
    wallet = await db.wallets.add_wallet("BTC", f"test-wallet-{n}", "test-secret")
    await db.wallets.cache_confirmed_reserve(wallet, 1000000)
    await db.wallets.update_wallet_balance(wallet, 0.01, 0)
    oid = await db.orders.create_order(
        CLIENT,
        "buyer",
        "BTC",
        total,
        0.001,
        4_000_000,
        20,
        "offline-test",
        network_fee_crypto=0.000008,
        commission_rub=800,
        network_fee_rub=32,
        reserve_minutes=10 if express else 0,
    )
    await db.orders.update_order_status(oid, "paid", expected_status="pending")
    order = await db.get_order(oid)
    wallet = order.reserve_wallet_id or wallet
    if funded:
        f = WalletFunding(
            wallet, "BTC", 800000, 100000000, 200000, 200000, 200000, 200000, 200000, f"{n:064x}", True
        )
        assert await db.wallet_fundings.record(f, OWNER, order_id=oid)
    return order, wallet


async def checked(db, order, actor=OP, owner=OWNER):
    await db.ops.verify_payment(
        owner, order, round(order.amount_rub * 100), bank_reference(f"bank-{order.id}")
    )
    assert await db.desk.change(actor, "o", order.id, 0, "take")


@pytest.mark.asyncio
async def test_realized_profit_excludes_unknown_and_network_once(db, monkeypatch):
    await employee(db, monkeypatch)
    order, wallet = await purchase(db)
    await checked(db, order)
    await db.ops.operator_check(OP, order, claim=True)
    assert await db.orders.claim_payout_wallet(order.id, wallet, 100800)
    assert await db.ops.operator_check(OP, order, final=True) == wallet
    assert await db.orders.complete_with_finance(order, "a" * 64, OP, "test")
    await db.finance.add_financial_record("expense", "referral_payment", 68, order_id=order.id)
    await db.finance.add_financial_record("expense", "operational", 30)
    assert not await db.finance.mark_staff_payout(order.id, OWNER)
    other, _ = await purchase(db, 2, express=False, funded=False)
    await db.orders.update_order_status(other.id, "completed", admin_id=OWNER)
    await db.desk.shift(OP, False)
    r = await db.ops.report(1)
    assert (r["deals"], r["known"], r["turnover"], r["matched"]) == (2, 1, 1000000, 500000)
    assert (r["principal"], r["network"], r["other"], r["margin"]) == (400000, 3200, 6800, 90000)
    assert (r["fixed"], r["wages"], r["net"]) == (10000, 14000, 63000)
    await db.ops.pay_shift(OWNER, 1, 24000)
    with pytest.raises(ValueError):
        await db.ops.pay_shift(OWNER, 1, 24000)
    assert (await db.ops.report(1))["net"] == 63000
    assert any(oid == other.id for oid, _ in await db.ops.reconciliation())


@pytest.mark.asyncio
async def test_independent_bank_confirmation_and_address_binding(db, monkeypatch):
    await employee(db, monkeypatch)
    order, _ = await purchase(db)
    await db.desk.change(OP, "o", order.id, 0, "take")
    with pytest.raises(ValueError, match="независимая"):
        await db.ops.operator_check(OP, order)
    ref = bank_reference("BANK 12345")
    for actor, amt in ((OP, 500000), (OWNER, 100)):
        with pytest.raises(ValueError):
            await db.ops.verify_payment(actor, order, amt, ref)
    await db.ops.verify_payment(OWNER, order, 500000, ref)
    other, _ = await purchase(db, 2)
    with pytest.raises(ValueError, match="уже"):
        await db.ops.verify_payment(OWNER, other, 500000, bank_reference("bank12345"))
    with pytest.raises(ValueError):
        await db.ops.operator_check(OP, replace(order, crypto_address="other"), claim=True)
    async with db.ops.write() as c:
        await c.execute("UPDATE exchange_orders SET crypto_address='changed' WHERE id=?", (order.id,))
    with pytest.raises(ValueError):
        await db.ops.operator_check(OP, await db.get_order(order.id), claim=True)


@pytest.mark.asyncio
async def test_atomic_caps_even_after_reopening_shift(db, monkeypatch):
    await employee(db, monkeypatch)
    orders = [(await purchase(db, n))[0] for n in (1, 2)]
    for order in orders:
        await checked(db, order)
    results = await asyncio.gather(
        *(db.ops.operator_check(OP, o, claim=True) for o in orders), return_exceptions=True
    )
    assert sum(isinstance(x, ValueError) for x in results) == 1
    winner = orders[0] if isinstance(results[0], int) else orders[1]
    await db.orders.complete_with_finance(winner, "b" * 64, OP, "test")
    await db.desk.shift(OP, False)
    await db.desk.shift(OP, True)
    other = next(o for o in orders if o != winner)
    await db.desk.change(OP, "o", other.id, (await db.desk.case("o", other.id))[2], "take")
    with pytest.raises(ValueError, match="лимит"):
        await db.ops.operator_check(OP, other, claim=True)


@pytest.mark.asyncio
async def test_pause_limits_minimum_and_role_revocation(db, monkeypatch):
    await employee(db, monkeypatch)
    o, w = await purchase(db)
    await checked(db, o)
    await db.ops.configure(OWNER, "ops_min_profit", "0", "100000")
    with pytest.raises(ValueError, match="минимума"):
        await db.ops.operator_check(OP, o)
    await db.ops.configure(OWNER, "ops_min_profit", "100000", "0")
    await db.ops.configure(OWNER, "ops_stop", "0", "1")
    with pytest.raises(ValueError):
        await db.ops.operator_check(OP, o, claim=True)
    assert not await db.orders.update_order_status(o.id, "processing", expected_status="paid")
    await db.ops.configure(OWNER, "ops_stop", "1", "0")
    await db.ops.operator_check(OP, o, claim=True)
    await db.orders.claim_payout_wallet(o.id, w, 100800)
    await db.desk.change_role(OWNER, OP, "operator", "support", [OWNER])
    with pytest.raises(ValueError):
        await db.ops.operator_check(OP, o, final=True)
    assert (await db.ops.terms(OP))[0] == 0


@pytest.mark.asyncio
async def test_night_and_closed_mode_at_creation(db, monkeypatch):
    monkeypatch.setattr(config, "ADMIN_IDS", [OWNER])
    with pytest.raises(ValueError):
        await db.ops.configure(OP, "ops_stop", "0", "1")
    with pytest.raises(ValueError):
        await db.ops.configure(OWNER, "ops_mode", "normal", "night")
    await db.ops.configure(OWNER, "ops_night_max", "0", "520000")
    await db.ops.configure(OWNER, "ops_mode", "normal", "night")
    with pytest.raises(ShopUnavailable):
        await purchase(db, 1, express=False)
    with pytest.raises(ShopUnavailable):
        await purchase(db, 2, total=5500)
    o, _ = await purchase(db, 3)
    assert o.fulfillment_mode == "express"
    await db.ops.configure(OWNER, "ops_mode", "night", "closed")
    with pytest.raises(ShopUnavailable):
        await purchase(db, 4)
    assert len(await db.ops.reserves()) == 4
    assert (await db.get_order(o.id)).status == "paid"


@pytest.mark.asyncio
async def test_batch_cost_replaces_transfer_fees(db, monkeypatch):
    monkeypatch.setattr(config, "ADMIN_IDS", [OWNER])
    api = AsyncMock()
    api.get_spot_usdt.return_value = 43359.5
    service = OrderService(db, api)
    default = await service.get_shop_rate("BTC", 3650000)
    await db.ops.configure(OWNER, "ops_btc_batch", "0", "1000000,114590000,100000")
    rate = await service.get_shop_rate("BTC", 3650000)
    assert rate == pytest.approx(43359.5 * 11000 / 114.59 / 0.9982)
    api.get_spot_usdt.return_value = None
    assert await service.get_shop_rate("BTC", 3650000) is None
    await db.ops.configure(OWNER, "ops_btc_batch", "1000000,114590000,100000", "0")
    assert await service.get_shop_rate("BTC", 3650000) == default


@pytest.mark.asyncio
async def test_ambiguous_network_result_blocks_second_send(db, monkeypatch):
    await employee(db, monkeypatch)
    o, w = await purchase(db)
    await checked(db, o)
    manager = AsyncMock()
    manager.update_balance.return_value = {"success": True, "balance": 0.01}
    manager.send_transaction_real.return_value = {"success": False, "error": "unknown"}
    service = AdminOrderService(db, manager)
    for _ in range(2):
        result = await service.approve_order_auto(o.id, OP, AsyncMock(), as_operator=True)
        assert not result["success"]
    assert manager.send_transaction_real.await_count == 1
    assert manager.send_transaction_real.call_args.kwargs["to_address"] == o.crypto_address
    assert (await db.get_order(o.id)).status == "processing"


@pytest.mark.asyncio
async def test_owner_panel_one_message_and_cash(desk):
    await desk.send("/admin")
    await desk.click("ops:report:1")
    assert "Мои деньги" in desk.screen
    await desk.click("ops:checks")
    await desk.click("ops:report:1")
    await desk.click("ops:capital")
    await desk.click("ops:cash")
    await desk.send("31234,56")
    assert not await live.ops.rows("SELECT * FROM ops_cash")
    await desk.click("ops:commit_cash")
    assert "31 234,56" in desk.screen and desk.out == 1
    await desk.click("ops:report:1")
    await desk.click("ops:control")
    await desk.click("ops:choose:ops_stop")
    await desk.click("ops:commit_option")
    assert await live.get_setting("ops_stop") == "1"


@pytest.mark.asyncio
async def test_till_does_not_send_coins(desk):
    oid = await make_order("shop")
    await desk.send("/admin")
    await desk.click("ops:till")
    await desk.click(f"o:{oid}")
    await desk.click("ops:bank")
    await desk.send("1000.27 91234567")
    await desk.click("ops:commit_bank")
    assert (await live.get_order(oid)).status == "paid" and not desk.deliveries
    assert (await live.ops.rows("SELECT reference FROM ops_receipts"))[0][0] == bank_reference("91234567")


@pytest.mark.asyncio
async def test_dispute_needs_new_check_original_reference(db, monkeypatch):
    await employee(db, monkeypatch)
    order, _ = await purchase(db)
    await checked(db, order)
    assert await db.desk.change(OP, "o", order.id, 1, "hold", "check")
    assert await db.desk.change(OWNER, "o", order.id, 2, "resolve", "resolved", override=True)
    with pytest.raises(ValueError):
        await db.ops.operator_check(OP, order)
    with pytest.raises(ValueError):
        await db.ops.verify_payment(OWNER, order, 500000, bank_reference("other-78"))
    await db.ops.verify_payment(OWNER, order, 500000, bank_reference(f"bank-{order.id}"))
    assert await db.ops.operator_check(OP, order)


@pytest.mark.asyncio
async def test_desk_operator_dispatch(desk, monkeypatch):
    o, _ = await purchase(live)
    await employee(live, monkeypatch, desk.id)
    await checked(live, o, actor=desk.id)
    pay = AsyncMock(return_value={"success": False, "error": "test"})
    monkeypatch.setattr(desk.main.admin_order_service, "approve_order_auto", pay)
    await desk.send("/admin")
    assert "ops:report:1" not in (await desk.keys()).values()
    await desk.click(f"o:{o.id}")
    await desk.click("review:")
    assert not pay.called
    await desk.click("commit:")
    pay.assert_awaited_once_with(o.id, desk.id, desk.main.bot, as_operator=True)


@pytest.mark.asyncio
async def test_stop_during_balance_refresh(db, monkeypatch):
    await employee(db, monkeypatch)
    o, _ = await purchase(db)
    await checked(db, o)
    manager = AsyncMock()

    async def stop(*args, **kwargs):
        await db.ops.configure(OWNER, "ops_stop", "0", "1")
        return {"success": True, "balance": 0.01}

    manager.update_balance.side_effect = stop
    service = AdminOrderService(db, manager)
    result = await service.approve_order_auto(o.id, OP, AsyncMock(), as_operator=True)
    assert not result["success"] and not manager.send_transaction_real.called
    assert (await db.get_order(o.id)).status == "paid"
    assert not await db.ops.rows("SELECT * FROM ops_runs")
    assert await db.get_setting("ops_stop") == "1"


@pytest.mark.asyncio
async def test_owner_batch_confirm_and_revert(desk, monkeypatch):
    from bot.services.crypto_api import crypto_api

    monkeypatch.setattr(crypto_api, "get_spot_usdt", AsyncMock(return_value=43359.5))
    monkeypatch.setattr(crypto_api, "get_btc_price_rub", AsyncMock(return_value=3800000))
    await desk.send("/admin")
    await desk.click("ops:report:1")
    await desk.click("ops:pricing")
    await desk.click("ops:batch:BTC")
    await desk.send("10000 114,59 1000")
    assert await live.get_setting("ops_btc_batch", "0") == "0"
    await desk.click("ops:commit_option")
    assert await live.get_setting("ops_btc_batch") == "1000000,114590000,100000"
    await desk.click("ops:batch:BTC")
    await desk.send("0")
    await desk.click("ops:commit_option")
    assert await live.get_setting("ops_btc_batch") == "0"


@pytest.mark.asyncio
async def test_report_employee_and_quote_simulator(desk, monkeypatch):
    from bot.services.crypto_api import crypto_api

    monkeypatch.setattr(crypto_api, "get_btc_price_rub", AsyncMock(return_value=3850000))
    monkeypatch.setattr(crypto_api, "get_ltc_price_rub", AsyncMock(return_value=4600))
    await desk.send("/admin")
    await desk.click("ops:report:1")
    await desk.click("ops:team:1")
    assert "Кто завершал" in desk.screen
    await desk.click("ops:report:1")
    await desk.click("ops:pricing")
    await desk.click("ops:simulate")
    await desk.send("7200")
    assert desk.screen.count("Итого с округлением") == 2
    assert not await live.ops.rows("SELECT * FROM exchange_orders")
