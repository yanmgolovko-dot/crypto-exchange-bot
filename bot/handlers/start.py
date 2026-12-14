# bot/handlers/start.py
"""Обработчик команды /start и регистрации пользователя."""

import logging
import re
from bot.utils.brand import send_screen
from aiogram import Router, F
from aiogram.types import Message, CallbackQuery
from aiogram.filters import CommandStart
from aiogram.fsm.context import FSMContext
from aiogram.utils.keyboard import InlineKeyboardBuilder

from bot.services.user_service import UserService
from bot.services.acquisition import SHOP_ROUTES, parse_campaign_link
from bot.services.coupon_service import coupon_service
from bot.keyboards import main_menu_keyboard, exchange_menu_keyboard, exchange_crypto_select_keyboard
from bot.services.db import db
from bot.utils.helpers import escape_html

logger = logging.getLogger(__name__)
router = Router()

_LEGACY_REF_RE = re.compile(r"^ref(\d+)$", re.IGNORECASE)

P2P_DISABLED_TEXT = (
    "⏸ <b>Обмен временно приостановлен</b>\n\n"
    "Приносим извинения за неудобства. Попробуйте позже.\n\n"
    "💡 Пока что можно пользоваться режимом 🛒 <b>Шоп</b> — быстрая покупка BTC/LTC на ваш кошелёк."
)


def get_mode_selection_keyboard():
    builder = InlineKeyboardBuilder()
    builder.button(text="Купить BTC или LTC", callback_data="mode_shop")
    builder.button(text="Купить или продать · P2P", callback_data="mode_exchange")
    builder.button(text="Личный кабинет", callback_data="user_back_profile")
    builder.button(text="Поддержка", url="https://t.me/GrandGaranti")
    builder.adjust(1, 1, 2)
    return builder.as_markup()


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
        value = await db.get_setting('exchange_enabled', '1')
        return value == '1'
    except Exception as e:
        logger.warning(f"Не удалось прочитать exchange_enabled: {e}")
        return True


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
            bot=message.bot
        )
        if is_new and not referred_by and source:
            await db.users.record_acquisition_source(user_id, source)

        await coupon_service.give_welcome_coupon(user_id)
    except Exception as e:
        logger.error(f"[{user_id}] Ошибка при регистрации пользователя: {e}", exc_info=True)

    if route and not referred_by:
        if route in SHOP_ROUTES:
            from .exchange import start_shop_purchase

            await message.answer("Покупка на кошелёк", reply_markup=main_menu_keyboard())
            await start_shop_purchase(message, state, services, SHOP_ROUTES[route])
            return
        from .p2p import show_p2p_direction

        action, coin = route.split("_", 1)
        if await show_p2p_direction(message, state, action, coin.upper()):
            return

    welcome_text = (
        f"🦊 <b>Grand715 · Обмен криптовалют</b>\n\n"
        f"Привет, {escape_html(first_name)}!\n\n"
        "<b>Покупка на кошелёк</b> · BTC, LTC\n"
        "<b>P2P-обмен</b> · покупка и продажа USDT, TRX, BTC и LTC"
    )

    await send_screen(message.bot, message.chat.id, "home", welcome_text, reply_markup=get_mode_selection_keyboard(), parse_mode="HTML")
    logger.info(f"[{user_id}] Отправлено приветственное сообщение с выбором режима")


@router.callback_query(F.data == "mode_shop")
async def select_shop_mode(callback: CallbackQuery):
    try:
        await callback.message.delete()
    except Exception:
        pass

    await callback.message.answer(
        "<b>Покупка на кошелёк</b>\nBTC и LTC",
        reply_markup=main_menu_keyboard(),
        parse_mode="HTML"
    )
    await callback.answer()


@router.callback_query(F.data == "mode_exchange")
async def select_exchange_mode(callback: CallbackQuery):
    try:
        await callback.message.delete()
    except Exception:
        pass

    p2p_enabled = await _is_p2p_enabled()
    if not p2p_enabled:
        await callback.message.answer(
            P2P_DISABLED_TEXT,
            reply_markup=InlineKeyboardBuilder()
                .button(text="🛒 Перейти в Шоп", callback_data="mode_shop")
                .as_markup(),
            parse_mode="HTML"
        )
        await callback.answer()
        return

    await callback.message.answer(
        "<b>P2P-обмен</b>\nПокупка и продажа USDT, TRX, BTC и LTC",
        reply_markup=exchange_menu_keyboard(),
        parse_mode="HTML"
    )
    await callback.answer()


@router.message(F.text == "🔄 Сменить режим")
async def change_mode_handler(message: Message):
    text = (
        "Выберите нужный режим:\n\n"
        "🛒 <b>Шоп</b> — покупка криптовалюты (BTC, LTC)\n"
        "🔄 <b>Обмен</b> — покупка/продажа на биржу (USDT, TRX, BTC, LTC)"
    )
    await message.answer(text, reply_markup=get_mode_selection_keyboard(), parse_mode="HTML")


@router.message(F.text == "🔴 Купить (Обмен)")
async def exchange_buy_start(message: Message):
    if not await _is_p2p_enabled():
        await message.answer(P2P_DISABLED_TEXT, parse_mode="HTML")
        return
    await message.answer(
        "Выберите валюту, которую хотите <b>купить</b>:",
        reply_markup=exchange_crypto_select_keyboard("buy"),
        parse_mode="HTML"
    )


@router.message(F.text == "🟢 Продать (Обмен)")
async def exchange_sell_start(message: Message):
    if not await _is_p2p_enabled():
        await message.answer(P2P_DISABLED_TEXT, parse_mode="HTML")
        return
    await message.answer(
        "Выберите валюту, которую хотите <b>продать</b>:",
        reply_markup=exchange_crypto_select_keyboard("sell"),
        parse_mode="HTML"
    )
