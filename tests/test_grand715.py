"""Offline Telegram UI tests. No polling, payments or production credentials."""
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from aiogram import Bot
from aiogram.exceptions import TelegramBadRequest
from aiogram.types import Chat, FSInputFile, Message, PhotoSize, User

from bot.handlers import orders, profile, start
from bot.utils import cards


@pytest.fixture
def screen(monkeypatch):
    monkeypatch.delenv("GRAND715_ART", raising=False)
    monkeypatch.setattr(cards, "_files", {})
    bot = Bot(token="111111:offline")
    bot.session = AsyncMock()
    message = Message(
        message_id=1, date=1, chat=Chat(id=42, type="private"),
        from_user=User(id=bot.id, first_name="Grand", is_bot=True),
        photo=[PhotoSize(file_id="file", file_unique_id="unique", width=883, height=439)],
    ).as_(bot)
    bot.session.return_value = message
    return message


@pytest.mark.asyncio
async def test_home_and_reuse_file_id(screen, monkeypatch):
    monkeypatch.setattr(profile, "VIP_CHAT_ID", "-1001")
    await start.show_home(screen, "A&B")
    sent = screen.bot.session.await_args.args[1]
    assert isinstance(sent.photo, FSInputFile)
    assert sent.photo.path.name == "home.jpg"
    assert "A&amp;B" in sent.caption
    assert [b.callback_data for row in sent.reply_markup.inline_keyboard for b in row] == [
        "shop:BTC", "shop:LTC", "mode_exchange", "user_order_history", "user_back_profile", "user_bonus",
        "user_vip_chat", "grand_help", "nav:reviews", "nav:help"
    ]
    await start.show_home(screen, "Друг", edit=True)
    edited = screen.bot.session.await_args.args[1]
    assert edited.media.media == "file"
    assert "Друг" in edited.media.caption and "A&amp;B" not in edited.media.caption
    monkeypatch.setattr(profile, "VIP_CHAT_ID", "")
    assert "user_vip_chat" not in str(start.get_mode_selection_keyboard(private=True))
    assert "user_back_profile" not in str(start.get_mode_selection_keyboard(private=False))


@pytest.mark.asyncio
async def test_fallback_keeps_actions_and_text(screen, monkeypatch):
    keyboard = start.get_mode_selection_keyboard()
    session = screen.bot.session
    session.side_effect = [TelegramBadRequest(method=None, message="invalid file id"), screen]
    await cards.card(screen, "coin", "BTC / LTC", reply_markup=keyboard)
    assert session.await_args.args[1].text == "BTC / LTC"
    assert session.await_args.args[1].reply_markup == keyboard
    session.side_effect = None
    long_text = "🦊" * 513
    await cards.replace_card(screen, "bonus", long_text, reply_markup=keyboard)
    assert session.await_args.args[1].text == long_text
    monkeypatch.setenv("GRAND715_ART", "0")
    await cards.card(screen, "wallet", "Адрес")
    assert session.await_args.args[1].text == "Адрес"


@pytest.mark.asyncio
async def test_profile_return_uses_sender(screen, monkeypatch):
    show = AsyncMock()
    monkeypatch.setattr(profile, "_show_profile", show)
    actor = User(id=42, first_name="Ян", is_bot=False)
    await profile.user_back_profile(SimpleNamespace(message=screen, from_user=actor, answer=AsyncMock()))
    show.assert_awaited_once_with(screen, actor, edit=True)


@pytest.mark.asyncio
@pytest.mark.parametrize("kind,status,scene", [
    ("shop", "completed", "done"), ("p2p_sell", "completed", "orders"),
    ("p2p_buy", "paid", "wait"), ("shop", "pending", "orders"),
])
async def test_status_matches_direction(screen, monkeypatch, kind, status, scene):
    order = SimpleNamespace(
        user_id=42, id=1, public_order_number=715, order_type=kind, status=status,
        crypto_type="LTC", amount_rub=1000, amount_crypto=0.1, created_at=None,
        fulfillment_mode="express", reserve_until=None, tx_hash=None,
    )
    monkeypatch.setattr(orders, "db", SimpleNamespace(
        desk=SimpleNamespace(rows=AsyncMock(return_value=[])),
        get_order=AsyncMock(return_value=order),
        admin_queue=SimpleNamespace(positions=AsyncMock(return_value={})),
    ))
    callback = SimpleNamespace(message=screen, from_user=SimpleNamespace(id=42),
                               data="user_order_details_1", answer=AsyncMock())
    await orders.order_details(callback)
    edited = screen.bot.session.await_args.args[1]
    assert edited.media.media.path.name == scene + ".jpg"
    assert "#715" in edited.media.caption
    assert "начислен билет" not in edited.media.caption
    callback.from_user.id = 99
    await orders.order_details(callback)
    assert screen.bot.session.await_count == 1
    assert callback.answer.await_args.kwargs["show_alert"]


def test_artwork_set():
    scenes = "home coin p2p check profile bonus orders help wait vip done amount wallet pay reviews invite"
    for scene in scenes.split():
        path = cards.ART / (scene + ".jpg")
        assert path.stat().st_size < 500_000
        assert path.read_bytes().startswith(b"\xff\xd8")


@pytest.mark.asyncio
async def test_cancel_confirmation_is_reversible(screen):
    from bot.handlers.exchange import confirm_cancel_menu
    from bot.keyboards import receipt_keyboard, order_info_keyboard

    db = SimpleNamespace(get_order=AsyncMock(return_value=SimpleNamespace(user_id=42, status="pending")))
    callback = SimpleNamespace(message=screen, from_user=SimpleNamespace(id=42),
                               data="grand_cancel_receipt_7", answer=AsyncMock())
    await confirm_cancel_menu(callback, db)
    markup = screen.bot.session.await_args.args[1].reply_markup
    assert [row[0].callback_data for row in markup.inline_keyboard] == [
        "grand_keep_receipt_7", "grand_help", "cancel_order_7"
    ]
    callback.data = "grand_keep_receipt_7"
    await confirm_cancel_menu(callback, db)
    assert screen.bot.session.await_args.args[1].reply_markup == receipt_keyboard(7)
    assert "cancel" not in str(order_info_keyboard(7, pending=False))
    db.get_order.return_value.status = "paid"
    await confirm_cancel_menu(callback, db)
    assert screen.bot.session.await_count == 2


@pytest.mark.asyncio
async def test_support_uses_person_who_clicked(screen, monkeypatch):
    from bot.handlers import tickets

    service = SimpleNamespace(
        get_ticket=AsyncMock(return_value=SimpleNamespace(user_id=42, status="closed", subject="A & B")),
        get_messages=AsyncMock(return_value=[]),
    )
    monkeypatch.setattr(tickets, "ticket_service", service)
    callback = SimpleNamespace(message=screen, from_user=SimpleNamespace(id=42),
                               data="ticket_view_12", answer=AsyncMock())
    await tickets.ticket_view_callback(callback, AsyncMock())
    assert "A &amp; B" in screen.bot.session.await_args.args[1].media.caption
    callback.from_user.id = 99
    await tickets.ticket_view_callback(callback, AsyncMock())
    assert service.get_messages.await_count == 1
