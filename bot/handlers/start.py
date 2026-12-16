# bot/handlers/start.py
"""Обработчик команды /start и регистрации пользователя."""

import logging
import re
from aiogram import Router, F
from aiogram.types import Message, CallbackQuery
from aiogram.filters import CommandStart
from aiogram.fsm.context import FSMContext

from bot.utils.panel import current, keyboard, button
from bot.utils.cards import card, replace_card
from bot.services.user_service import UserService
from bot.services.acquisition import SHOP_ROUTES, parse_campaign_link
from bot.services.coupon_service import coupon_service
from bot.keyboards import exchange_crypto_select_keyboard
from bot.keyboards.reply import HOME_BUTTON
from bot.services.db import db
from bot.utils.helpers import escape_html

logger = logging.getLogger(__name__)
router = Router()

_LEGACY_REF_RE = re.compile(r"^ref(\d+)$", re.IGNORECASE)

P2P_DISABLED_TEXT = (
    "⏸ <b>Обмен временно приостановлен</b>\n\n"
    "Приносим извинения за неудобства. Попробуй позже.\n\n"
    "Ты можешь купить BTC или LTC на кошелёк."
)


def get_mode_selection_keyboard(*, private=False):
    from .profile import VIP_CHAT_ID

    if not private:
        return keyboard([("Открыть в личном чате", "private_only")])
    entries = [
        ("🟠 Купить BTC", "shop:BTC"),
        ("🔵 Купить LTC", "shop:LTC"),
        ("🔄 P2P обмен", "mode_exchange"),
        ("📋 Мои заявки", "user_order_history"),
    ]
    panel = current.get()
    favorite = panel.data.get("favorite") if panel else None
    if favorite in ("BTC", "LTC", "P2P"):
        entries.insert(0, entries.pop(["BTC", "LTC", "P2P"].index(favorite)))
    support = [("🎧 Поддержка", "grand_help")]
    if VIP_CHAT_ID:
        support.insert(0, ("💎 Grand Chat", "user_vip_chat"))
    return keyboard(
        entries[:2],
        entries[2:],
        [("👤 Мой кабинет", "user_back_profile"), ("🎁 Бонусы", "user_bonus")],
        support,
        [("⭐ Отзывы", "nav:reviews"), ("❓ Помощь", "nav:help")],
    )


async def show_home(message: Message, first_name: str, *, edit=False):
    text = f"<b>{escape_html(first_name)}, привет! На связи Лис 🦊</b>\n\nЧто будем делать сегодня?"
    markup = get_mode_selection_keyboard(private=message.chat.type == "private")
    panel = current.get()
    if panel:
        from bot.admin.main import is_admin
        if await is_admin(panel.uid):
            markup.inline_keyboard.append([button("👑 Админ-панель", "user_admin_panel")])
        orders = await db.get_user_orders(panel.uid, limit=1, scope="active")
        if orders:
            order = orders[0]
            number = order.public_order_number or order.id
            markup.inline_keyboard.insert(
                0, [button(f"Продолжить заявку №{number}", f"user_order_details_{order.id}")]
            )
    await (replace_card if edit else card)(message, "home", text, reply_markup=markup)


async def _resolve_referrer(payload: str):
    """
    Возвращает user_id реферера по полезной нагрузке /start.
    Сначала пробует найти пользователя по реферальному коду (vanity),
    затем — legacy-формат ref{user_id}.
    """
    if not payload:
        return None

    # 1) Vanity code (REF12345 или ILYA или любой кастомный)
    referrer = await db.get_user_by_referral_code(payload)
    if referrer:
        return referrer.user_id

    # 2) Legacy ref{user_id}
    m = _LEGACY_REF_RE.match(payload)
    if m:
        return int(m.group(1))

    return None


async def _is_p2p_enabled() -> bool:
    """Проверяет, включён ли режим P2P Обмена."""
    try:
        value = await db.get_setting("exchange_enabled", "1")
        return value == "1"
    except Exception as e:
        logger.warning(f"Не удалось прочитать exchange_enabled: {e}")
        return False


@router.message(F.text == HOME_BUTTON)
async def return_home(message: Message):
    await show_home(message, message.from_user.first_name)


@router.message(CommandStart())
async def cmd_start(message: Message, state: FSMContext, user_service: UserService, **services):
    user_id = message.from_user.id
    first_name = message.from_user.first_name
    username = message.from_user.username

    logger.info(f"[{user_id}] Пользователь запустил бота командой /start")

    await state.clear()

    from .exchange import user_managers

    user_managers.pop(user_id, None)
    args = message.text.split()
    payload = args[1] if len(args) > 1 else ""
    route, source = parse_campaign_link(payload)
    referred_by = None
    if payload and not source:
        try:
            referred_by = await _resolve_referrer(args[1])
        except Exception as e:
            logger.warning(f"[{user_id}] Ошибка парсинга реф. параметра: {e}")

    try:
        is_new = await user_service.register_or_update(
            user_id=user_id,
            username=username,
            first_name=first_name,
            last_name=message.from_user.last_name,
            referred_by=referred_by,
            bot=message.bot,
        )
        if is_new and not referred_by and source:
            await db.users.record_acquisition_source(user_id, source)

        await coupon_service.give_welcome_coupon(user_id)
    except Exception as e:
        logger.error(f"[{user_id}] Ошибка при регистрации пользователя: {e}", exc_info=True)

    if route and not referred_by:
        if route in SHOP_ROUTES:
            from .exchange import start_shop_purchase

            await start_shop_purchase(message, state, services, SHOP_ROUTES[route])
            return
        from .p2p import show_p2p_direction

        action, coin = route.split("_", 1)
        if await show_p2p_direction(message, state, action, coin.upper()):
            return

    await show_home(message, first_name)
    logger.info(f"[{user_id}] Отправлено приветственное сообщение с выбором режима")


@router.callback_query(F.data == "private_only")
async def private_only(callback: CallbackQuery):
    await callback.answer("Открой личный чат с ботом и отправь /start.", show_alert=True)


@router.callback_query(F.data == "mode_shop")
async def select_shop_mode(callback: CallbackQuery):
    await callback.answer()
    await card(
        callback.message,
        "coin",
        "<b>Выбери монету</b>",
        reply_markup=keyboard([("BTC", "shop:BTC"), ("LTC", "shop:LTC")]),
    )


@router.callback_query(F.data == "mode_exchange")
async def select_exchange_mode(callback: CallbackQuery):
    await callback.answer()
    if not await _is_p2p_enabled():
        return await card(
            callback.message,
            "p2p",
            P2P_DISABLED_TEXT,
            reply_markup=keyboard([("Купить BTC или LTC", "mode_shop")]),
        )
    await card(
        callback.message,
        "p2p",
        "<b>P2P · выбери направление</b>\n\nUSDT, TRX, BTC или LTC",
        reply_markup=keyboard([("Купить", "side:buy"), ("Продать", "side:sell")]),
    )


@router.message(F.text == "🔄 Сменить режим")
async def change_mode_handler(message: Message):
    await show_home(message, message.from_user.first_name)


@router.message(F.text == "🔴 Купить (Обмен)")
async def exchange_buy_start(message: Message):
    if not await _is_p2p_enabled():
        await card(message, "p2p", P2P_DISABLED_TEXT, parse_mode="HTML")
        return
    await card(
        message,
        "p2p",
        "Какую монету хочешь <b>купить</b>?",
        reply_markup=exchange_crypto_select_keyboard("buy"),
        parse_mode="HTML",
    )


@router.message(F.text == "🟢 Продать (Обмен)")
async def exchange_sell_start(message: Message):
    if not await _is_p2p_enabled():
        await card(message, "p2p", P2P_DISABLED_TEXT, parse_mode="HTML")
        return
    await card(
        message,
        "p2p",
        "Какую монету хочешь <b>продать</b>?",
        reply_markup=exchange_crypto_select_keyboard("sell"),
        parse_mode="HTML",
    )
