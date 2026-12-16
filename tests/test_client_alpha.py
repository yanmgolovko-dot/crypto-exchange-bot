"""Private-chat integration checks with real aiogram routing, SQLite and no Telegram transport."""

import asyncio
import itertools
from unittest.mock import AsyncMock

import pytest
import pytest_asyncio
from aiogram.exceptions import TelegramBadRequest
from aiogram.methods import (
    EditMessageMedia,
    EditMessageText,
    SendMessage,
    SendPhoto,
    GetMe,
    AnswerCallbackQuery,
    DeleteMessage,
    EditMessageReplyMarkup,
    SendDocument,
)
from aiogram.types import Message, Chat, User, CallbackQuery, Update, PhotoSize
from bitcoinlib.encoding import pubkeyhash_to_addr_base58
from bot.services.db import db
from bot.services.db.client_repository import _cipher
from bot.services.db.order_repository import AlreadySubmitted
from bot.services.validator import valid_destination
from bot.handlers import exchange, orders, profile
from bot.config.settings import config

BTC = "1A1zP1eP5QGefi2DMPTfTL5SLmv7DivfNa"
LTC = pubkeyhash_to_addr_base58(b"X" * 20, prefix=b"\x30")
TRON = pubkeyhash_to_addr_base58(b"Z" * 20, prefix=b"\x41")
users = itertools.count(80001)


class ChatTest:
    def __init__(self, main):
        self.main = main
        self.id = next(users)
        self.user = User(id=self.id, first_name="A & B", is_bot=False)
        self.actor = User(id=main.bot.id, first_name="Test", is_bot=True, username="offline_bot")
        self.chat = Chat(id=self.id, type="private")
        self.n = 0
        self.out = 0
        self.message = None
        self.deleted = []
        self.calls = []
        self.missing = False

    async def transport(self, bot, method, **kw):
        self.calls.append(method)
        if isinstance(method, GetMe):
            return self.actor
        if isinstance(method, DeleteMessage):
            self.deleted.append(method.message_id)
            return True
        if isinstance(method, (AnswerCallbackQuery, SendDocument)):
            return True
        if isinstance(method, (EditMessageMedia, EditMessageText, EditMessageReplyMarkup)):
            assert method.message_id == self.message.message_id
            if self.missing:
                self.missing = False
                raise TelegramBadRequest(method, "message to edit not found")
        else:
            assert isinstance(method, (SendMessage, SendPhoto)), type(method)
            self.out += 1
        assert method.chat_id == self.id
        photo = [PhotoSize(file_id="file", file_unique_id="unique", width=883, height=439)]
        self.message = Message(
            message_id=1000 + self.out,
            date=1,
            chat=self.chat,
            from_user=self.actor,
            photo=photo if isinstance(method, (SendPhoto, EditMessageMedia)) else None,
            reply_markup=method.reply_markup
            if getattr(method.reply_markup, "inline_keyboard", None)
            else None,
        ).as_(bot)
        return self.message

    async def send(self, text):
        self.n += 1
        await self.main.dp.feed_update(
            self.main.bot,
            Update(
                update_id=self.n,
                message=Message(message_id=self.n, date=1, chat=self.chat, from_user=self.user, text=text),
            ),
        )

    async def keys(self):
        return (await db.clients.load(self.actor.id, self.id))["actions"]

    async def key(self, name):
        keys = await self.keys()
        return next((k for k, v in keys.items() if v.startswith(name)), None) or pytest.fail(
            f"{name} missing: {keys}"
        )

    async def click(self, name=None, token=None):
        self.n += 1
        await self.main.dp.feed_update(
            self.main.bot,
            Update(
                update_id=self.n,
                callback_query=CallbackQuery(
                    id=str(self.n),
                    data=token or await self.key(name),
                    message=self.message,
                    from_user=self.user,
                    chat_instance="test",
                ),
            ),
        )

    def restart(self):
        self.main.dp.storage.storage.clear()
        exchange.user_managers.clear()


@pytest_asyncio.fixture
async def chat(monkeypatch):
    monkeypatch.setattr(config, "BOT_TOKEN", "111111:offline")
    monkeypatch.setattr(config, "ENCRYPTION_KEY", "only-for-tests")
    monkeypatch.setenv("ENCRYPTION_SALT", "test-salt")
    monkeypatch.setattr(config, "ADMIN_IDS", [])
    monkeypatch.setattr(profile, "VIP_CHAT_ID", "-1001")
    _cipher.cache_clear()
    from bot import main

    monkeypatch.setattr(db._connection, "db_path", config.DB_PATH)
    monkeypatch.setattr(db._connection, "_lock", asyncio.Lock())
    await db.connect()
    app = ChatTest(main)
    monkeypatch.setattr(main.bot, "session", AsyncMock(side_effect=app.transport))
    monkeypatch.setattr(main.dp.errors, "handlers", [])
    monkeypatch.setattr(main.order_service, "get_shop_market_rate", AsyncMock(return_value=100000.0))
    monkeypatch.setattr(
        main.payment_service,
        "get_bank_details_for_order",
        AsyncMock(return_value={"success": True, "auto": False}),
    )
    try:
        await app.send("/start")
        yield app
    finally:
        await asyncio.sleep(0.03)
        app.restart()
        await db.close()
        _cipher.cache_clear()


@pytest.mark.asyncio
async def test_single_panel(chat):
    assert chat.out == 2 and 1001 not in chat.deleted
    menu = next(call for call in chat.calls if isinstance(call, SendMessage)).reply_markup
    assert menu.is_persistent and menu.resize_keyboard and not menu.one_time_keyboard
    assert [[b.text for b in row] for row in menu.keyboard] == [["🏠 Главное меню"]]
    old = await chat.key("shop:BTC")
    for action in (
        "user_back_profile",
        "user_bonus",
        "user_referral",
        "grand_qr",
        "user_back_profile",
        "user_vip_chat",
        "user_back_main",
        "grand_help",
        "support_entry",
        "ticket_list",
        "user_back_main",
        "nav:help",
        "help_security",
        "user_back_main",
        "nav:reviews",
        "reviews_back_main",
    ):
        await chat.click(action)
    await chat.click(token=old)
    assert chat.id not in exchange.user_managers
    assert chat.out == 2
    chat.missing = True
    await chat.click("user_order_history")
    assert chat.out == 3
    assert all(len(k.encode()) <= 64 for k in await chat.keys())


@pytest.mark.asyncio
@pytest.mark.parametrize("coin,addr", [("BTC", BTC), ("LTC", LTC)])
async def test_shop_restart_and_double_click(chat, coin, addr):
    await chat.click("shop:" + coin)
    await chat.click("currency_rub")
    await chat.click("custom_amount")
    for digit in "10000":
        await chat.click("keypad:" + digit)
    chat.restart()
    await chat.click("keypad:ok")
    await chat.click("skip_promo")
    await chat.send(addr)
    assert await chat.key("shop_buy_standard")
    chat.restart()
    await chat.click("shop_buy_standard")
    assert not await db.get_user_orders(chat.id)
    key = await chat.key("shop_buy_standard")
    await asyncio.gather(chat.click(token=key), chat.click(token=key))
    result = await db.get_user_orders(chat.id)
    assert len(result) == 1 and result[0].crypto_address == addr
    assert chat.out == 2
    await orders.refresh_order(chat.main.bot, chat.id, result[0].id)
    assert await chat.key("user_order_details")
    await chat.click("user_back_main")
    calls = len(chat.calls)
    await orders.refresh_order(chat.main.bot, chat.id, result[0].id)
    assert len(chat.calls) == calls
    assert await chat.key("user_order_details")


@pytest.mark.asyncio
@pytest.mark.parametrize("action", ["buy", "sell"])
@pytest.mark.parametrize("coin,addr", [("BTC", BTC), ("LTC", LTC), ("USDT", TRON), ("TRX", TRON)])
async def test_p2p(chat, coin, addr, action):
    await db.set_setting(f"rate_{coin.lower()}_{action}", "100")
    await chat.click("mode_exchange")
    await chat.click("side:" + action)
    await chat.click(f"exch_{action}_{coin}")
    await chat.click(f"exch_input_{action}_{coin}_rub")
    await chat.send("5000")
    chat.restart()
    await chat.send(addr if action == "buy" else "test bank details")
    assert not await db.get_user_orders(chat.id)
    key = await chat.key("p2p_submit")
    await chat.click(token=key)
    await chat.click(token=key)
    rows = await db.get_user_orders(chat.id)
    assert len(rows) == 1 and rows[0].order_type == "p2p_" + action
    assert rows[0].amount_crypto == 50 and rows[0].amount_rub == 5000
    assert chat.out == 2


@pytest.mark.asyncio
async def test_book_and_favorites(chat):
    for action in ["user_back_profile", "book:list", "book:add:BTC"]:
        await chat.click(action)
    await chat.send(BTC)
    saved = await db.clients.addresses(chat.id)
    assert list(saved.values()) == [("BTC", BTC)]
    assert not await db.clients.addresses(chat.id + 1)
    await db.clients.forget(chat.id + 1, next(iter(saved)))
    assert saved == await db.clients.addresses(chat.id)
    await chat.click("book:list")
    await chat.click("book:view")
    await chat.click("book:delete")
    assert not await db.clients.addresses(chat.id)
    for action in ("user_back_profile", "nav:favorites", "fav:LTC"):
        await chat.click(action)
    assert list((await chat.keys()).values())[0] == "shop:LTC"


@pytest.mark.asyncio
async def test_submission_idempotence_and_pagination(chat):
    kwargs = dict(
        user_id=chat.id,
        username="test",
        crypto_type="BTC",
        amount_rub=1000,
        amount_crypto=0.001,
        rate=1000000,
        fee_percent=1,
        crypto_address=BTC,
    )
    oid = await db.orders.create_order(**kwargs, request_id="once")
    with pytest.raises(AlreadySubmitted):
        await db.orders.create_order(**kwargs, request_id="once")
    for _ in range(6):
        await db.orders.create_order(**kwargs)
    await chat.click("user_order_history")
    assert sum(x.startswith("user_order_details_") for x in (await chat.keys()).values()) == 5
    await chat.click("list:all:1")
    await chat.click(f"user_order_details_{oid}")
    await chat.click("list:return")
    assert sum(x.startswith("user_order_details_") for x in (await chat.keys()).values()) == 2
    assert not await db.orders.accept_customer_hash(chat.id, oid, "a" * 64)


def test_customer_checksum():
    assert valid_destination(BTC, "BTC") and valid_destination(LTC, "LTC")
    assert not valid_destination(BTC, "LTC")
    assert not valid_destination(BTC[:-1] + "c", "BTC")
    assert valid_destination(TRON, "USDT") and not valid_destination(TRON, "BTC")


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["coupon", "promo"])
async def test_last_discount_claim_is_atomic(chat, kind):
    from bot.services.db.order_repository import DiscountUnavailable

    if kind == "coupon":
        cid = await db.coupons.create_coupon("ONE", "percent", 5, max_uses_total=1)
        discount = dict(coupon_id=cid)
    else:
        await db.promo.create_promo_code("ONE", 5, max_uses=1)
        discount = dict(promo_code="one", discount_percent=5)

    async def create(uid):
        return await chat.main.order_service.create_order(
            user_id=uid,
            username="test",
            crypto_type="BTC",
            amount_rub=1000,
            amount_crypto=0.001,
            rate=1000000,
            fee_percent=1,
            crypto_address=BTC,
            request_id="one",
            **discount,
        )

    await chat.main.user_service.register_or_update(chat.id + 1, "second", None, None)
    results = await asyncio.gather(create(chat.id), create(chat.id + 1), return_exceptions=True)
    assert sum(isinstance(x, int) for x in results) == 1, results
    assert sum(isinstance(x, DiscountUnavailable) for x in results) == 1, results
    winner = chat.id + next(i for i, x in enumerate(results) if isinstance(x, int))
    with pytest.raises(AlreadySubmitted):
        await create(winner)
    assert len(await db.get_user_orders(chat.id)) + len(await db.get_user_orders(chat.id + 1)) == 1
    row = await (db.get_coupon("ONE") if kind == "coupon" else db.promo.get_promo_code("ONE"))
    assert row.used_count == 1


@pytest.mark.asyncio
async def test_expired_input_cannot_submit(chat):
    await chat.click("shop:BTC")
    data = await db.clients.load(chat.actor.id, chat.id)
    data["expires"] = 0
    await db.clients.save(chat.actor.id, chat.id, data)
    await chat.click("currency_rub")
    assert await chat.key("user_order_history")
    assert chat.id not in exchange.user_managers
    assert not await db.get_user_orders(chat.id)


@pytest.mark.asyncio
async def test_p2p_reprice(chat):
    await db.set_setting("rate_usdt_buy", "100")
    for action in ("mode_exchange", "side:buy", "exch_buy_USDT", "exch_input_buy_USDT_rub"):
        await chat.click(action)
    await chat.send("5000.25")
    await chat.send(TRON)
    await db.set_setting("rate_usdt_buy", "101")
    await chat.click("p2p_submit")
    assert not await db.get_user_orders(chat.id)
    assert await chat.key("exch_buy_USDT")


@pytest.mark.asyncio
async def test_long_support_thread(chat):
    for action in ("grand_help", "support_entry", "ticket_new"):
        await chat.click(action)
    await chat.send("Помощь < & >")
    await chat.send("Описание & 🦊 " * 120)
    await chat.click("ticket_exit_dialog")
    await chat.click("ticket_view")
    await chat.click("page:1")
    assert await chat.key("page:0")
    await chat.click("ticket_list")
    assert "form" not in await db.clients.load(chat.actor.id, chat.id)
    assert chat.out == 2


@pytest.mark.asyncio
async def test_cancel_keep_and_receipt(chat, monkeypatch, tmp_path):
    from aiogram.types import Document, File

    oid = await db.orders.create_order(
        user_id=chat.id,
        username="test",
        crypto_type="BTC",
        amount_rub=1000.25,
        amount_crypto=0.001,
        rate=1000000,
        fee_percent=1,
        crypto_address=BTC,
    )
    await db.set_order_manual_payment_details(oid, "Test")
    for action in ("user_order_history", "user_order_details", "grand_cancel_info"):
        await chat.click(action)
    calls = len(chat.calls)
    await orders.refresh_order(chat.main.bot, chat.id, oid)
    assert len(chat.calls) == calls
    await chat.click("grand_keep_info")
    assert (await db.clients.load(chat.actor.id, chat.id))["watch"] == oid
    await chat.click("upload_receipt")
    chat.restart()
    monkeypatch.setattr(exchange, "_RECEIPTS_DIR", str(tmp_path))
    monkeypatch.setattr(
        chat.main.bot,
        "get_file",
        AsyncMock(return_value=File(file_id="file", file_unique_id="id", file_path="fake.pdf")),
    )
    for content, expected in [(b"test", "pending"), (b"%PDF-1.6\n%%EOF", "paid")]:

        async def download(source, destination):
            with open(destination, "wb") as file:
                file.write(content)

        monkeypatch.setattr(chat.main.bot, "download_file", download)
        chat.n += 1
        await chat.main.dp.feed_update(
            chat.main.bot,
            Update(
                update_id=chat.n,
                message=Message(
                    message_id=chat.n,
                    chat=chat.chat,
                    date=1,
                    from_user=chat.user,
                    document=Document(file_id="file", file_unique_id="id", mime_type="application/pdf"),
                ),
            ),
        )
        assert (await db.get_order(oid)).status == expected
    assert len(list(tmp_path.glob("*.pdf"))) == 1
    assert chat.out == 2


@pytest.mark.asyncio
async def test_quick_keypresses_and_unwrapped_buttons(chat):
    await chat.click(token="mode_exchange")
    assert await chat.key("shop:BTC")
    await chat.click("shop:BTC")
    await chat.click("currency_rub")
    await chat.click("custom_amount")
    one = await chat.key("keypad:1")
    zero = await chat.key("keypad:0")
    for key in [one, zero, zero, zero]:
        await chat.click(token=key)
    assert (await db.clients.load(chat.actor.id, chat.id))["digits"] == "1000"
    await chat.click("keypad:ok")
    await chat.click(token=zero)
    assert await chat.key("skip_promo")
    assert chat.out == 2


@pytest.mark.asyncio
async def test_personal_qr_does_not_replace_shared_art(chat):
    from bot.utils import cards

    await chat.click("user_back_profile")
    await chat.click("user_referral")
    cards._files[chat.actor.id, "invite"] = "shared-banner"
    await chat.click("grand_qr")
    assert cards._files[chat.actor.id, "invite"] == "shared-banner"
    assert chat.out == 2


def last_caption(chat):
    return next(call.media.caption for call in reversed(chat.calls) if isinstance(call, EditMessageMedia))


@pytest.mark.asyncio
@pytest.mark.parametrize("coin", ["BTC", "LTC"])
async def test_back_after_coupon_threshold_and_phone_input(chat, coin):
    await db.coupons.create_coupon("LIMIT", "percent", 5, min_order_amount=5000, owner_id=chat.id)
    for action in (f"shop:{coin}", "currency_rub", "custom_amount"):
        await chat.click(action)
    for digit in "2000":
        await chat.click("keypad:" + digit)
    await chat.click("keypad:ok")
    assert not any(v.startswith("apply_coupon_") for v in (await chat.keys()).values())
    await chat.click("back_to_amount")
    await chat.click("custom_amount")
    await chat.click("keypad:8")
    await chat.send("5 000,25")
    assert await chat.key("apply_coupon_LIMIT")
    assert await chat.key("back_to_amount")
    assert "5 000,25 ₽" in last_caption(chat) and "Заявка не создана" in last_caption(chat)
    assert exchange.user_managers[chat.id].data.amount == 5000.25
    assert not (await db.clients.load(chat.actor.id, chat.id)).get("digits")
    stale = await chat.key("apply_coupon_LIMIT")
    chat.restart()
    await chat.click("back_to_amount")
    await chat.click(token=stale)
    await chat.send("3000")
    assert "3 000 ₽" in last_caption(chat)
    assert not any(v.startswith("apply_coupon_") for v in (await chat.keys()).values())
    assert (await db.get_coupon("LIMIT")).used_count == 0
    assert not await db.get_user_orders(chat.id)
    assert chat.out == 2


@pytest.mark.asyncio
async def test_crypto_amount_coupon_and_manual_code_return(chat):
    await db.coupons.create_coupon("DEMO", "percent", 5, owner_id=chat.id)
    await chat.click("shop:BTC")
    await chat.click("currency_crypto")
    await chat.send("0.05123456")
    assert "0,05123456 BTC" in last_caption(chat)
    await chat.click("promo_manual")
    await chat.click("back_to_amount")
    await chat.send("0.03")
    await chat.click("apply_coupon_DEMO")
    await chat.click("back_to_promo")
    await chat.click("back_to_amount")
    assert not exchange.user_managers[chat.id].data.coupon_id
    assert await chat.key("keypad:1")
    assert not await db.get_user_orders(chat.id)


@pytest.mark.asyncio
async def test_p2p_coupon_back_and_invalid_amount(chat):
    await db.coupons.create_coupon("DEMO", "percent", 5, min_order_amount=5000, owner_id=chat.id)
    await db.set_setting("rate_usdt_buy", "100")
    for action in ("mode_exchange", "side:buy", "exch_buy_USDT", "exch_input_buy_USDT_rub"):
        await chat.click(action)
    await chat.send("5000")
    await chat.click("exch_input_buy_USDT_rub")
    await chat.send("abc")
    assert await chat.key("keypad:1")
    await chat.send("6000")
    await chat.click("promo_manual")
    await chat.click("exch_input_buy_USDT_rub")
    await chat.send("2000")
    assert "2 000 ₽" in last_caption(chat)
    assert await chat.key("exch_input_buy_USDT_rub")
    assert not await db.get_user_orders(chat.id)


@pytest.mark.asyncio
async def test_back_from_coin_returns_home(chat, monkeypatch):
    monkeypatch.setattr(
        chat.main.crypto_api, "get_all_prices", AsyncMock(return_value={"BTC": 100000, "LTC": 10000})
    )
    await chat.click("shop:LTC")
    await chat.click("back_to_crypto")
    await chat.click("back_to_main")
    assert await chat.key("shop:BTC")
    assert chat.id not in exchange.user_managers


@pytest.mark.asyncio
async def test_bad_coupon_keeps_editing_available_until_explicit_skip(chat):
    await db.coupons.create_coupon("REAL", "percent", 5, owner_id=chat.id)
    await db.set_setting("rate_usdt_buy", "100")
    for action in ("mode_exchange", "side:buy", "exch_buy_USDT", "exch_input_buy_USDT_rub"):
        await chat.click(action)
    await chat.send("5000")
    await chat.click("promo_manual")
    await chat.send("UNKNOWN")
    assert await chat.key("exch_input_buy_USDT_rub")
    assert "Код недоступен" in last_caption(chat)
    await chat.click("p2p_skip_promo")
    await chat.send("bad-wallet")
    await chat.click("exch_input_buy_USDT_rub")
    assert await chat.key("keypad:0")
    assert not await db.get_user_orders(chat.id)
    assert (await db.get_coupon("REAL")).used_count == 0


@pytest.mark.asyncio
async def test_reply_home_moves_to_latest_without_touching_orders(chat):
    await chat.click("shop:BTC")
    old_token = await chat.key("currency_")
    previous = chat.message.message_id
    oid = await db.orders.create_order(chat.id, "buyer", "BTC", 2500, 0.0001, 2300000, 20, BTC)
    chat.restart()
    chat.calls.clear()
    await chat.send("🏠 Главное меню")
    assert chat.message.message_id != previous
    assert isinstance(chat.calls[0], SendPhoto)
    assert previous in chat.deleted and chat.n in chat.deleted
    assert not any(isinstance(c, (EditMessageMedia, EditMessageText)) for c in chat.calls)
    saved = await db.clients.load(chat.actor.id, chat.id)
    assert saved["scene"] == "home" and not saved.get("shop") and not saved.get("form")
    assert f"user_order_details_{oid}" in saved["actions"].values()
    assert "user_admin_panel" not in saved["actions"].values()
    assert (await db.get_order(oid)).status == "pending"
    await chat.click(token=old_token)
    assert isinstance(chat.calls[-1], AnswerCallbackQuery)
    assert chat.id not in exchange.user_managers
    before = chat.out
    await chat.click("user_bonus")
    assert chat.out == before


@pytest.mark.asyncio
async def test_repeat_start_replaces_both_old_messages(chat):
    chat.calls.clear()
    await chat.send("/start")
    assert isinstance(chat.calls[0], SendMessage) and chat.calls[0].reply_markup.is_persistent
    assert isinstance(chat.calls[1], SendPhoto)
    assert {1001, 1002}.issubset(chat.deleted)
    assert not {1003, 1004}.intersection(chat.deleted)
    data = await db.clients.load(chat.actor.id, chat.id)
    assert data["home_keyboard"] == 1003 and data["message"] == 1004


@pytest.mark.asyncio
async def test_home_in_admin_prompt_is_not_customer_message(chat, monkeypatch):
    monkeypatch.setattr(config, "ADMIN_IDS", [chat.id])
    await chat.send("/admin")
    desk_mid, keys, *_ = await db.desk.panel(chat.actor.id, chat.id)
    await chat.click(token=next(k for k, v in keys.items() if v == "find"))
    await chat.send("🏠 Главное меню")
    assert "user_admin_panel" in (await chat.keys()).values()
    assert desk_mid not in chat.deleted
    await chat.click("user_admin_panel")
    current_mid, *_ = await db.desk.panel(chat.actor.id, chat.id)
    assert current_mid != desk_mid and desk_mid in chat.deleted


@pytest.mark.asyncio
async def test_old_panel_migrates_on_inline_home(chat):
    await chat.click("user_bonus")
    data = await db.clients.load(chat.actor.id, chat.id)
    data.pop("home_keyboard")
    data["keyboard_removed"] = True
    await db.clients.save(chat.actor.id, chat.id, data)
    await chat.click("user_back_main")
    data = await db.clients.load(chat.actor.id, chat.id)
    assert data["home_keyboard"] == 1003 and data["message"] == 1004
    await chat.click("user_bonus")
    await chat.click("user_back_main")
    assert chat.out == 4


@pytest.mark.asyncio
async def test_old_home_cannot_be_deleted(chat, monkeypatch):
    prior = chat.message.message_id
    transport = chat.transport

    async def keep_old(bot, method, **kwargs):
        if isinstance(method, DeleteMessage) and method.message_id == prior:
            raise TelegramBadRequest(method, "message can't be deleted")
        if isinstance(method, EditMessageReplyMarkup):
            assert method.message_id == prior and not method.reply_markup
            chat.calls.append(method)
            return True
        return await transport(bot, method, **kwargs)

    monkeypatch.setattr(chat.main.bot, "session", AsyncMock(side_effect=keep_old))
    await chat.send("🏠 Главное меню")
    assert any(isinstance(c, EditMessageReplyMarkup) for c in chat.calls)
    assert chat.message.message_id != prior
    assert (await db.clients.load(chat.actor.id, chat.id))["message"] == chat.message.message_id


@pytest.mark.asyncio
async def test_button_exits_ticket_without_reply(chat):
    await chat.click("grand_help")
    await chat.click("support_entry")
    await chat.click("ticket_new")
    await chat.send("🏠 Главное меню")
    assert not await db.desk.rows("SELECT * FROM tickets")
    assert await chat.key("shop:BTC")
