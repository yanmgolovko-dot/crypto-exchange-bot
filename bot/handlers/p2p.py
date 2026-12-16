# bot/handlers/p2p.py
"""
P2P-обмен: покупка и продажа USDT, TRX, BTC, LTC по ручным курсам.
"""

import logging
import math
import secrets
from time import time
from bot.services.db.order_repository import AlreadySubmitted, DiscountUnavailable
from bot.utils.tx_validator import validate_tx_hash
from bot.utils.panel import current, keyboard
from bot.keyboards.digits import number_pad, valid_number
from typing import Optional
from aiogram import Router, F, Bot
from aiogram.types import Message, CallbackQuery
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup

from bot.utils.cards import card, replace_card
from bot.services.customer_queue import customer_queue_note
from bot.services.db import db, Database
from bot.services.payment_service import PaymentService
from bot.services.user_service import UserService
from bot.services.coupon_service import coupon_service
from bot.keyboards import (
    exchange_input_currency_keyboard,
    order_info_keyboard,
    receipt_keyboard,
)
from bot.keyboards.inline import coupons_selection_keyboard
from bot.utils.helpers import escape_html

logger = logging.getLogger(__name__)
router = Router()

COIN_NETWORKS = {"USDT": "TRC20", "TRX": "TRC20", "BTC": "BTC", "LTC": "LTC"}
COIN_NAMES = {"USDT": "💵 USDT", "TRX": "⚡ TRX", "BTC": "₿ BTC", "LTC": "Ł LTC"}

P2P_DISABLED_TEXT = (
    "⏸ <b>Обмен временно приостановлен</b>\n\n"
    "Приносим извинения за неудобства. Попробуй позже.\n\n"
    "Ты можешь купить BTC или LTC на кошелёк."
)


class P2PStates(StatesGroup):
    entering_amount = State()
    entering_promo = State()
    entering_promo_text = State()
    entering_wallet = State()
    entering_payment_details = State()
    entering_client_tx_hash = State()
    reviewing = State()


def _fmt_rub(val) -> str:
    try:
        return f"{float(val):,.2f}".rstrip("0").rstrip(".").replace(",", " ")
    except (ValueError, TypeError):
        return str(val)


def _fmt_crypto(val) -> str:
    try:
        return f"{float(val):,.8f}".replace(",", " ")
    except (ValueError, TypeError):
        return str(val)


def _validate_address(address: str, coin: str) -> bool:
    from bot.services.validator import valid_destination

    return valid_destination(address, coin)


async def _get_rate(coin: str, action: str) -> float:
    key = f"rate_{coin.lower()}_{action}"
    val = await db.get_setting(key, "0")
    try:
        return float(val)
    except (ValueError, TypeError):
        return 0.0


async def _is_p2p_enabled() -> bool:
    """Проверяет, включён ли режим P2P Обмена (exchange_enabled в system_settings)."""
    try:
        value = await db.get_setting("exchange_enabled", "1")
        return value == "1"
    except Exception:
        logger.warning("Не удалось прочитать exchange_enabled")
        return False


async def _block_if_disabled(target) -> bool:
    """Возвращает True если P2P выключен (и уже отправил сообщение). False — работать дальше."""
    enabled = await _is_p2p_enabled()
    if enabled:
        return False
    if isinstance(target, CallbackQuery):
        await target.answer("⏸ Обмен временно приостановлен", show_alert=True)
        try:
            await card(target.message, "p2p", P2P_DISABLED_TEXT, parse_mode="HTML")
        except Exception:
            pass
    else:
        await card(target, "p2p", P2P_DISABLED_TEXT, parse_mode="HTML")
    return True


@router.callback_query(F.data.regexp(r"^exch_(buy|sell)_(USDT|TRX|BTC|LTC)$"))
async def p2p_coin_selected(callback: CallbackQuery, state: FSMContext):
    _, action, coin = callback.data.split("_")
    await show_p2p_direction(callback, state, action, coin)


async def show_p2p_direction(target, state: FSMContext, action: str, coin: str) -> bool:
    if await _block_if_disabled(target):
        return False
    is_callback = isinstance(target, CallbackQuery)
    rate = await _get_rate(coin, action)
    if not math.isfinite(rate) or rate <= 0:
        warning = f"Курс для {COIN_NAMES[coin]} временно недоступен. Выбери другое направление."
        if is_callback:
            await target.answer(warning, show_alert=True)
        else:
            await card(target, "p2p", warning)
        return False
    await state.clear()
    await state.update_data(p2p_action=action, p2p_coin=coin, p2p_rate=rate)
    verb = "купить" if action == "buy" else "продать"
    text = f"{COIN_NAMES[coin]} — <b>{verb}</b>\n\nТекущий курс: <b>{_fmt_rub(rate)} ₽</b> за 1 {coin}\nСеть: <b>{COIN_NETWORKS[coin]}</b>\n\nВ чём хочешь указать сумму?"
    keyboard = exchange_input_currency_keyboard(action, coin)
    if is_callback:
        await replace_card(target.message, "p2p", text, reply_markup=keyboard, parse_mode="HTML")
        await target.answer()
    else:
        await card(target, "p2p", text, reply_markup=keyboard, parse_mode="HTML")
    await db.users.record_acquisition_step(target.from_user.id, "direction")
    return True


@router.callback_query(F.data.regexp(r"^exch_input_(buy|sell)_(USDT|TRX|BTC|LTC)_(rub|crypto)$"))
async def p2p_input_type_selected(callback: CallbackQuery, state: FSMContext):
    if await _block_if_disabled(callback):
        return
    parts = callback.data.split("_")
    action, coin, input_type = parts[2], parts[3], parts[4]
    rate = await _get_rate(coin, action)
    if not math.isfinite(rate) or rate <= 0:
        await callback.answer("⚠️ Курс не настроен", show_alert=True)
        return
    await state.clear()
    if current.get():
        current.get().data["digits"] = ""
    await state.update_data(
        p2p_action=action,
        p2p_coin=coin,
        p2p_rate=rate,
        p2p_input_type=input_type,
        p2p_request=secrets.token_hex(16),
        p2p_time=time(),
    )
    await state.set_state(P2PStates.entering_amount)
    if input_type == "rub":
        prompt = "💰 Введи сумму в <b>рублях</b> (например, 1000 или 5000.50):"
    else:
        prompt = f"🪙 Введи количество <b>{coin}</b> (например, 10 или 0.001):"
    await replace_card(
        callback.message,
        "p2p",
        f"{COIN_NAMES[coin]} — {'покупка' if action == 'buy' else 'продажа'}\nКурс: {_fmt_rub(rate)} ₽\n\n{prompt}",
        reply_markup=number_pad(f"exch_{action}_{coin}"),
        parse_mode="HTML",
    )
    await callback.answer()


def _amount_action(data):
    return f"exch_input_{data['p2p_action']}_{data['p2p_coin']}_{data['p2p_input_type']}"


def _coupon_buttons(data, coupons=()):
    return coupons_selection_keyboard(coupons, skip_cb="p2p_skip_promo", back_cb=_amount_action(data))


def _edit_amount_buttons(data):
    return keyboard([("‹ Назад к сумме", _amount_action(data))], [("Отмена", "p2p_cancel")])


@router.message(P2PStates.entering_amount)
async def p2p_amount_received(message: Message, state: FSMContext):
    if await _block_if_disabled(message):
        await state.clear()
        return
    data = await state.get_data()
    action = data.get("p2p_action")
    coin = data.get("p2p_coin")
    rate = data.get("p2p_rate")
    input_type = data.get("p2p_input_type")
    if not all([action, coin, rate, input_type]):
        await card(message, "p2p", "❌ Данные потеряны. Начни заново через меню.")
        await state.clear()
        return
    if current.get():
        current.get().data.pop("digits", None)
    pad = number_pad(f"exch_{action}_{coin}")
    raw = (message.text or "").replace(",", ".").replace(" ", "")
    if not valid_number(raw, 2 if input_type == "rub" else 8) or float(raw) <= 0:
        await card(message, "p2p", "Введи положительное число кнопками или сообщением.", reply_markup=pad)
        return
    amount = float(raw)
    if input_type == "rub":
        amount_rub = amount
        amount_crypto = amount_rub / rate
    else:
        amount_crypto = amount
        amount_rub = amount_crypto * rate
    if min(round(amount_rub, 2), round(amount_crypto, 8)) <= 0:
        return await card(message, "p2p", "Сумма слишком мала. Введи другую сумму.", reply_markup=pad)
    await state.update_data(
        p2p_amount_rub=round(amount_rub, 2),
        p2p_amount_crypto=round(amount_crypto, 8),
        original_rub=round(amount_rub, 2),
    )

    coupons = await coupon_service.get_user_coupons(message.from_user.id)
    valid = []
    for c in coupons:
        if c.discount_on == "order":
            ok, _, _ = await db.validate_coupon(c.code, message.from_user.id, amount_rub)
            if ok:
                valid.append(c)

    if valid:
        await state.set_state(P2PStates.entering_promo)
        kb = _coupon_buttons(data, valid)
        await card(
            message,
            "bonus",
            f"<b>P2P · Предварительный расчёт</b>\n\n"
            f"{_fmt_rub(amount_rub)} ₽ = {_fmt_crypto(amount_crypto)} {coin}\n"
            "Заявка не создана. Выбери купон или нажми «Пропустить».",
            reply_markup=kb,
        )
    else:
        await _p2p_ask_for_details_or_wallet(message, state)


async def _p2p_ask_for_details_or_wallet(target, state: FSMContext):
    data = await state.get_data()
    action = data.get("p2p_action")
    coin = data.get("p2p_coin")
    rate = data.get("p2p_rate")
    amount_rub = data.get("p2p_amount_rub")
    amount_crypto = data.get("p2p_amount_crypto")

    discount = data.get("p2p_discount_percent", 0)
    if discount > 0:
        if action == "buy":
            amount_rub = amount_rub * (1 - discount / 100)
            amount_crypto = amount_rub / rate
        else:
            amount_rub = amount_rub * (1 + discount / 100)
        await state.update_data(
            p2p_amount_rub=round(amount_rub, 2), p2p_amount_crypto=round(amount_crypto, 8)
        )

    network = COIN_NETWORKS.get(coin, "")
    if action == "buy":
        prompt = (
            f"📋 <b>Заявка на покупку {coin}</b>\n\n"
            f"Сумма к оплате: <b>{_fmt_rub(amount_rub)} ₽</b>\n"
            f"Получишь: <b>{_fmt_crypto(amount_crypto)} {coin}</b>\n"
            f"Курс: {_fmt_rub(rate)} ₽\nСеть: <b>{network}</b>\n\n"
            f"Введи адрес <b>{coin}</b>-кошелька:"
        )
        await state.set_state(P2PStates.entering_wallet)
    else:
        prompt = (
            f"📋 <b>Заявка на продажу {coin}</b>\n\n"
            f"Отправишь: <b>{_fmt_crypto(amount_crypto)} {coin}</b>\n"
            f"Получишь: <b>{_fmt_rub(amount_rub)} ₽</b>\n"
            f"Курс: {_fmt_rub(rate)} ₽\nСеть: <b>{network}</b>\n\n"
            f"Введи реквизиты для получения рублей:\n<i>(номер карты / телефон / банк — например: 2200 1234 5678 9012, Сбер)</i>"
        )
        await state.set_state(P2PStates.entering_payment_details)

    message = target.message if isinstance(target, CallbackQuery) else target
    await card(
        message, "wallet" if action == "buy" else "p2p", prompt, reply_markup=_edit_amount_buttons(data)
    )

    await db.users.record_acquisition_step(target.from_user.id, "quote")


@router.callback_query(P2PStates.entering_promo, F.data.startswith("apply_coupon_"))
async def p2p_apply_coupon(callback: CallbackQuery, state: FSMContext, db: Database):
    if await _block_if_disabled(callback):
        await state.clear()
        return
    code = callback.data.split("_", 2)[2]
    data = await state.get_data()
    amount_rub = data.get("p2p_amount_rub")
    is_valid, msg, coupon = await db.validate_coupon(code, callback.from_user.id, amount_rub)
    if is_valid and coupon.discount_on == "order":
        if coupon.discount_type == "percent":
            discount = coupon.discount_value
        else:
            discount = (coupon.discount_value / amount_rub) * 100
        await state.update_data(p2p_discount_percent=discount, p2p_coupon_code=code)
        await callback.answer()
        await _p2p_ask_for_details_or_wallet(callback, state)
    else:
        await callback.answer(f"❌ {msg}", show_alert=True)


@router.callback_query(P2PStates.entering_promo_text, F.data == "p2p_skip_promo")
@router.callback_query(P2PStates.entering_promo, F.data == "p2p_skip_promo")
async def p2p_skip_promo(callback: CallbackQuery, state: FSMContext):
    if await _block_if_disabled(callback):
        await state.clear()
        return
    await callback.answer()
    await state.update_data(p2p_discount_percent=0, p2p_coupon_code=None)
    await _p2p_ask_for_details_or_wallet(callback, state)


@router.callback_query(P2PStates.entering_promo, F.data == "promo_manual")
async def p2p_promo_manual(callback: CallbackQuery, state: FSMContext):
    if await _block_if_disabled(callback):
        await state.clear()
        return
    await state.set_state(P2PStates.entering_promo_text)
    await card(
        callback.message,
        "bonus",
        "Пришли код или нажми «Пропустить».",
        reply_markup=_coupon_buttons(await state.get_data()),
    )
    await callback.answer()


@router.message(P2PStates.entering_promo_text)
async def p2p_promo_text(message: Message, state: FSMContext, db: Database):
    if await _block_if_disabled(message):
        await state.clear()
        return
    code = (message.text or "").strip()
    data = await state.get_data()
    amount_rub = data.get("p2p_amount_rub")
    is_valid, msg, coupon = await db.validate_coupon(code, message.from_user.id, amount_rub)
    if is_valid and coupon.discount_on == "order":
        if coupon.discount_type == "percent":
            discount = coupon.discount_value
        else:
            discount = (coupon.discount_value / amount_rub) * 100
        await state.update_data(p2p_discount_percent=discount, p2p_coupon_code=code)
        await _p2p_ask_for_details_or_wallet(message, state)
    else:
        await card(message, "bonus", "Код недоступен. Попробуй снова.", reply_markup=_coupon_buttons(data))


@router.message(P2PStates.entering_wallet)
async def p2p_wallet_received(
    message: Message, state: FSMContext, bot: Bot, payment_service: PaymentService, user_service: UserService
):
    if await _block_if_disabled(message):
        await state.clear()
        return
    address = (message.text or "").strip()
    data = await state.get_data()
    coin = data.get("p2p_coin")
    network = COIN_NETWORKS.get(coin, "")
    if not _validate_address(address, coin):
        await card(
            message,
            "p2p",
            f"Проверь адрес {coin} и сеть {network}. Попробуй ещё раз.",
            reply_markup=_edit_amount_buttons(data),
        )
        return
    await user_service.register_or_update(
        user_id=message.from_user.id,
        username=message.from_user.username,
        first_name=message.from_user.first_name,
        last_name=message.from_user.last_name,
    )
    await review_p2p(message, state, address)


@router.message(P2PStates.entering_payment_details)
async def p2p_details_received(
    message: Message, state: FSMContext, bot: Bot, payment_service: PaymentService, user_service: UserService
):
    if await _block_if_disabled(message):
        await state.clear()
        return
    details = (message.text or "").strip()
    if not 5 <= len(details) <= 200:
        await card(
            message,
            "p2p",
            "❌ Введи реквизиты от 5 до 200 символов. Не отправляй CVC, PIN и коды из СМС.",
            reply_markup=_edit_amount_buttons(await state.get_data()),
        )
        return
    await user_service.register_or_update(
        user_id=message.from_user.id,
        username=message.from_user.username,
        first_name=message.from_user.first_name,
        last_name=message.from_user.last_name,
    )
    await review_p2p(message, state, details)


async def review_p2p(message, state, destination):
    data = await state.get_data()
    coin, action = data["p2p_coin"], data["p2p_action"]
    await state.update_data(p2p_destination=destination)
    await state.set_state(P2PStates.reviewing)
    rub = f"{_fmt_rub(data['p2p_amount_rub'])} ₽"
    crypto = f"{_fmt_crypto(data['p2p_amount_crypto'])} {coin}"
    debit, credit = (rub, crypto) if action == "buy" else (crypto, rub)
    await card(
        message,
        "check",
        f"<b>P2P · проверь условия</b>\nКурс · {_fmt_rub(data['p2p_rate'])} ₽ за 1 {coin}\n\nОтдашь · {debit}\nПолучишь · {credit}\n"
        f"Сеть · {COIN_NETWORKS[coin]}\nРеквизиты получения\n<code>{escape_html(destination)}</code>\n\n"
        "Если курс изменится, понадобится новый расчёт.",
        reply_markup=keyboard(
            [("Создать заявку", "p2p_submit")],
            [("Изменить реквизиты", "p2p_edit")],
            [("‹ Изменить сумму", _amount_action(data))],
        ),
    )


@router.callback_query(P2PStates.reviewing, F.data.in_({"p2p_submit", "p2p_edit"}))
async def submit_p2p(callback: CallbackQuery, state: FSMContext, bot: Bot, payment_service: PaymentService):
    from .navigation import as_customer

    data = await state.get_data()
    buy = data["p2p_action"] == "buy"
    if callback.data == "p2p_edit":
        await state.set_state(P2PStates.entering_wallet if buy else P2PStates.entering_payment_details)
        await callback.answer()
        return await card(
            callback.message,
            "wallet",
            "Введи другой адрес кошелька." if buy else "Введи другие реквизиты.",
            reply_markup=_edit_amount_buttons(data),
        )
    coin = data["p2p_coin"]
    if time() - data["p2p_time"] > 300 or await _get_rate(coin, data["p2p_action"]) != data["p2p_rate"]:
        await state.clear()
        await callback.answer("Расчёт устарел. Проверь новый курс.", show_alert=True)
        return await card(
            callback.message,
            "p2p",
            "Обнови расчёт перед созданием заявки.",
            reply_markup=keyboard([("Обновить", f"exch_{data['p2p_action']}_{coin}")]),
        )
    if data.get("p2p_coupon_code"):
        ok, _, coupon = await db.validate_coupon(
            data["p2p_coupon_code"], callback.from_user.id, data["original_rub"]
        )
        if not ok or coupon.discount_on != "order":
            return await callback.answer("Купон недоступен. Пересчитай сумму.", show_alert=True)
    await callback.answer()
    dest = data["p2p_destination"]
    await _create_p2p_order(
        as_customer(callback), state, bot, payment_service, dest if buy else "N/A", None if buy else dest
    )


async def _create_p2p_order(
    message: Message,
    state: FSMContext,
    bot: Bot,
    payment_service: PaymentService,
    crypto_address: str,
    user_payment_details,
):
    # Финальная защита от гонки: если админ выключил P2P, пока клиент вводил данные
    if await _block_if_disabled(message):
        await state.clear()
        return
    data = await state.get_data()
    action = data.get("p2p_action")
    coin = data.get("p2p_coin")
    rate = data.get("p2p_rate")
    amount_rub = data.get("p2p_amount_rub")
    amount_crypto = data.get("p2p_amount_crypto")
    network = COIN_NETWORKS.get(coin, "")
    discount_percent = data.get("p2p_discount_percent", 0)
    coupon_code = data.get("p2p_coupon_code")

    if not all([action, coin, rate, amount_rub, amount_crypto]) or min(amount_rub, amount_crypto) <= 0:
        await card(message, "p2p", "❌ Ошибка: данные потеряны. Начни заново через меню.")
        await state.clear()
        return

    order_type = "p2p_buy" if action == "buy" else "p2p_sell"
    username = message.from_user.username
    coupon_id = None
    if coupon_code:
        coupon = await db.get_coupon(coupon_code)
        if not coupon:
            raise DiscountUnavailable()
        coupon_id = coupon.id

    try:
        order_id = await db.create_order(
            request_id=data["p2p_request"],
            user_id=message.from_user.id,
            username=username,
            crypto_type=coin,
            amount_rub=amount_rub,
            amount_crypto=amount_crypto,
            rate=rate,
            fee_percent=0,
            crypto_address=crypto_address,
            promo_code=coupon_code,
            discount_percent=discount_percent,
            coupon_id=coupon_id,
            order_type=order_type,
            network=network,
            user_payment_details=user_payment_details,
        )
    except (AlreadySubmitted, DiscountUnavailable):
        raise
    except Exception:
        logger.exception("Ошибка создания P2P-заявки")
        await card(message, "p2p", "❌ Не удалось создать заявку. Попробуй позже.")
        await state.clear()
        return

    order = await db.get_order(order_id)
    if current.get():
        current.get().watch = order_id
    public_number = order.public_order_number if order and order.public_order_number else order_id

    if action == "buy":
        payment_mode = await db.get_payment_mode()
        payment_source = await db.get_manual_payment_source()
        payment_info = await payment_service.get_bank_details_for_order(payment_mode, payment_source)
        if payment_info.get("success") and payment_info.get("auto"):
            await db.set_order_manual_payment_details(
                order_id, "\n".join(payment_info[k] for k in ("bank_name", "card_number", "holder_name"))
            )
            text = (
                f"✅ <b>Заявка #{public_number} создана!</b>\n\n"
                f"💳 <b>Реквизиты для оплаты:</b>\nБанк: {escape_html(payment_info['bank_name'])}\n"
                f"Карта: <code>{escape_html(payment_info['card_number'])}</code>\nПолучатель: {escape_html(payment_info['holder_name'])}\n\n"
                f"💰 <b>Сумма к переводу:</b> {_fmt_rub(amount_rub)} ₽\n"
                f"💵 <b>Получишь:</b> {_fmt_crypto(amount_crypto)} {coin}\n"
                f"📬 На адрес: <code>{escape_html(crypto_address)}</code>\n\n"
                f"⚠️ После оплаты нажми «Прикрепить чек» и отправь PDF."
            )
            await card(message, "pay", text, reply_markup=receipt_keyboard(order_id), parse_mode="HTML")
        else:
            text = (
                f"✅ <b>Заявка #{public_number} создана!</b>\n\nДождись реквизитов в этом чате.\n\n"
                f"💰 Сумма: {_fmt_rub(amount_rub)} ₽\n💵 Получишь · {_fmt_crypto(amount_crypto)} {coin}\n"
            )
            await db.admin_queue.enqueue_details(order_id)
            text += await customer_queue_note(db, message.from_user.id, order_id)
            await card(message, "orders", text, reply_markup=order_info_keyboard(order_id), parse_mode="HTML")
    else:
        text = (
            f"✅ <b>Заявка #{public_number} создана!</b>\n\n"
            f"Продаёшь: <b>{_fmt_crypto(amount_crypto)} {coin}</b>\n"
            f"Получишь: <b>{_fmt_rub(amount_rub)} ₽</b> на реквизиты:\n"
            f"<code>{escape_html(user_payment_details)}</code>\n\n"
            f"⏳ Дождись сообщения от администратора с адресом сети <b>{network}</b> для отправки криптовалюты."
        )
        await db.admin_queue.enqueue_details(order_id)
        text += await customer_queue_note(db, message.from_user.id, order_id)
        await card(message, "orders", text, reply_markup=order_info_keyboard(order_id), parse_mode="HTML")

    await state.clear()


@router.callback_query(F.data.startswith("p2p_client_confirm_tx_"))
async def p2p_client_confirm_tx_start(callback: CallbackQuery, state: FSMContext):
    order_id = int(callback.data.split("_")[4])
    order = await db.get_order(order_id)
    if not order or order.user_id != callback.from_user.id:
        await callback.answer("❌ Заявка не найдена", show_alert=True)
        return
    if order.status != "pending" or order.order_type != "p2p_sell":
        await callback.answer("❌ Эта заявка уже обрабатывается или закрыта.", show_alert=True)
        return
    await state.update_data(p2p_tx_order_id=order_id)
    await state.set_state(P2PStates.entering_client_tx_hash)
    await card(
        callback.message,
        "pay",
        "✏️ Введи <b>хеш транзакции</b> (TX Hash), подтверждающий отправку криптовалюты.\nДля отмены введи /cancel.",
        parse_mode="HTML",
    )
    await callback.answer()


@router.message(P2PStates.entering_client_tx_hash)
async def p2p_client_tx_hash_received(message: Message, state: FSMContext, bot: Bot):
    if message.text == "/cancel":
        await state.clear()
        await card(message, "p2p", "❌ Ввод хеша отменён.")
        return
    tx_hash = (message.text or "").strip()
    order_id = (await state.get_data()).get("p2p_tx_order_id")
    order = await db.get_order(order_id)
    if not order or order.user_id != message.from_user.id or order.order_type != "p2p_sell":
        await state.clear()
        return await card(message, "orders", "Заявка недоступна.")
    if not validate_tx_hash(order.crypto_type, tx_hash)[0]:
        return await card(message, "pay", "Нужен хеш из 64 шестнадцатеричных символов.")
    if not await db.orders.accept_customer_hash(message.from_user.id, order_id, tx_hash):
        return await card(message, "orders", "Этот хеш уже указан или статус заявки изменился.")
    if current.get():
        current.get().watch = order_id
    queue_note = await customer_queue_note(db, message.from_user.id, order_id)
    await card(
        message,
        "p2p",
        f"✅ Хеш транзакции принят! Заявка #{order.public_order_number or order_id} на проверке.{queue_note}",
        reply_markup=order_info_keyboard(order_id, pending=False),
    )
    await state.clear()


@router.callback_query(F.data == "p2p_cancel")
async def p2p_cancel(callback: CallbackQuery, state: FSMContext):
    await state.clear()
    from .start import show_home

    await show_home(callback.message, callback.from_user.first_name, edit=True)
    await callback.answer()


def _get_explorer_url(crypto_type: str, tx_hash: str) -> Optional[str]:
    """URL эксплорера для просмотра транзакции (было в admin/orders.py, здесь — локальная копия)."""
    if not tx_hash or tx_hash == "N/A":
        return None
    cur = (crypto_type or "").upper()
    if cur == "BTC":
        return f"https://live.blockcypher.com/btc/tx/{tx_hash}/"
    elif cur == "LTC":
        return f"https://live.blockcypher.com/ltc/tx/{tx_hash}/"
    elif cur in ["USDT", "TRX"]:
        return f"https://tronscan.org/#/transaction/{tx_hash}"
    return None
