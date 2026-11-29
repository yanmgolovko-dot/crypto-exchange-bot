# bot/handlers/p2p.py
"""
P2P-обмен: покупка и продажа USDT, TRX, BTC, LTC по ручным курсам.
"""

import logging
from typing import Optional
from aiogram import Router, F, Bot
from aiogram.types import Message, CallbackQuery
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.utils.keyboard import InlineKeyboardBuilder

from bot.services.db import db, Database
from bot.services.payment_service import PaymentService
from bot.services.user_service import UserService
from bot.services.coupon_service import coupon_service
from bot.services.validator import validate_crypto_address
from bot.keyboards import (
    exchange_input_currency_keyboard,
    exchange_menu_keyboard,
    order_info_keyboard,
    receipt_keyboard,
    manual_pending_keyboard,
    auto_pending_keyboard,
)
from bot.keyboards.inline import coupons_selection_keyboard
from bot.admin.main import notify_admins
from bot.utils.helpers import safe_edit_message, escape_html

logger = logging.getLogger(__name__)
router = Router()

COIN_NETWORKS = {'USDT': 'TRC20', 'TRX': 'TRC20', 'BTC': 'BTC', 'LTC': 'LTC'}
COIN_NAMES = {'USDT': '💵 USDT', 'TRX': '⚡ TRX', 'BTC': '₿ BTC', 'LTC': 'Ł LTC'}

P2P_DISABLED_TEXT = (
    "⏸ <b>Обмен временно приостановлен</b>\n\n"
    "Приносим извинения за неудобства. Попробуйте позже.\n\n"
    "💡 Пока что можно пользоваться режимом 🛒 <b>Шоп</b> — быстрая покупка BTC/LTC на ваш кошелёк."
)


class P2PStates(StatesGroup):
    entering_amount = State()
    entering_promo = State()
    entering_promo_text = State()
    entering_wallet = State()
    entering_payment_details = State()
    entering_client_tx_hash = State()


def _fmt_rub(val) -> str:
    try: return f"{int(round(float(val))):,}".replace(',', ' ')
    except (ValueError, TypeError): return str(val)


def _fmt_crypto(val) -> str:
    try: return f"{float(val):,.8f}".replace(',', ' ')
    except (ValueError, TypeError): return str(val)


def _validate_address(address: str, coin: str) -> bool:
    a = (address or '').strip()
    if not a: return False
    if coin in ('USDT', 'TRX'): return a.startswith('T') and len(a) == 34
    try: return validate_crypto_address(a, coin)
    except Exception: return False


async def _get_rate(coin: str, action: str) -> float:
    key = f"rate_{coin.lower()}_{action}"
    val = await db.get_setting(key, "0")
    try: return float(val)
    except (ValueError, TypeError): return 0.0


async def _is_p2p_enabled() -> bool:
    """Проверяет, включён ли режим P2P Обмена (exchange_enabled в system_settings)."""
    try:
        value = await db.get_setting('exchange_enabled', '1')
        return value == '1'
    except Exception as e:
        logger.warning(f"Не удалось прочитать exchange_enabled: {e}")
        return True


async def _block_if_disabled(target) -> bool:
    """Возвращает True если P2P выключен (и уже отправил сообщение). False — работать дальше."""
    enabled = await _is_p2p_enabled()
    if enabled:
        return False
    if isinstance(target, CallbackQuery):
        await target.answer("⏸ Обмен временно приостановлен", show_alert=True)
        try:
            await target.message.answer(P2P_DISABLED_TEXT, parse_mode="HTML")
        except Exception:
            pass
    else:
        await target.answer(P2P_DISABLED_TEXT, parse_mode="HTML")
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
    if rate <= 0:
        warning = f"Курс для {COIN_NAMES[coin]} временно недоступен. Выберите другое направление."
        if is_callback:
            await target.answer(warning, show_alert=True)
        else:
            await target.answer(warning)
        return False
    await state.update_data(p2p_action=action, p2p_coin=coin, p2p_rate=rate)
    verb = "купить" if action == "buy" else "продать"
    text = f"{COIN_NAMES[coin]} — <b>{verb}</b>\n\nТекущий курс: <b>{_fmt_rub(rate)} ₽</b> за 1 {coin}\nСеть: <b>{COIN_NETWORKS[coin]}</b>\n\nВ чём вы хотите ввести сумму?"
    keyboard = exchange_input_currency_keyboard(action, coin)
    if is_callback:
        await safe_edit_message(target.message, text, reply_markup=keyboard, parse_mode="HTML")
        await target.answer()
    else:
        await target.answer(text, reply_markup=keyboard, parse_mode="HTML")
    await db.users.record_acquisition_step(target.from_user.id, "direction")
    return True


@router.callback_query(F.data.regexp(r"^exch_input_(buy|sell)_(USDT|TRX|BTC|LTC)_(rub|crypto)$"))
async def p2p_input_type_selected(callback: CallbackQuery, state: FSMContext):
    if await _block_if_disabled(callback):
        return
    parts = callback.data.split("_")
    action, coin, input_type = parts[2], parts[3], parts[4]
    rate = await _get_rate(coin, action)
    if rate <= 0:
        await callback.answer("⚠️ Курс не настроен", show_alert=True)
        return
    await state.update_data(p2p_action=action, p2p_coin=coin, p2p_rate=rate, p2p_input_type=input_type)
    await state.set_state(P2PStates.entering_amount)
    if input_type == 'rub':
        prompt = "💰 Введите сумму в <b>рублях</b> (например, 1000 или 5000.50):"
    else:
        prompt = f"🪙 Введите количество <b>{coin}</b> (например, 10 или 0.001):"
    kb = InlineKeyboardBuilder()
    kb.button(text="❌ Отмена", callback_data="p2p_cancel")
    await safe_edit_message(callback.message, f"{COIN_NAMES[coin]} — {'покупка' if action == 'buy' else 'продажа'}\nКурс: {_fmt_rub(rate)} ₽\n\n{prompt}", reply_markup=kb.as_markup(), parse_mode="HTML")
    await callback.answer()


@router.message(P2PStates.entering_amount)
async def p2p_amount_received(message: Message, state: FSMContext):
    if await _block_if_disabled(message):
        await state.clear()
        return
    if not message.text:
        await message.answer("❌ Введите число текстом.")
        return
    try:
        amount = float(message.text.replace(",", ".").replace(" ", ""))
        if amount <= 0: raise ValueError
    except ValueError:
        await message.answer("❌ Введите положительное число (например, 1000 или 10.5).")
        return
    data = await state.get_data()
    action = data.get('p2p_action')
    coin = data.get('p2p_coin')
    rate = data.get('p2p_rate')
    input_type = data.get('p2p_input_type')
    if not all([action, coin, rate, input_type]):
        await message.answer("❌ Ошибка: данные потеряны. Начните заново через меню.")
        await state.clear()
        return
    if input_type == 'rub':
        amount_rub = amount
        amount_crypto = amount_rub / rate
    else:
        amount_crypto = amount
        amount_rub = amount_crypto * rate
    await state.update_data(p2p_amount_rub=round(amount_rub, 2), p2p_amount_crypto=round(amount_crypto, 8))

    coupons = await coupon_service.get_user_coupons(message.from_user.id)
    valid = []
    for c in coupons:
        if c.discount_on == 'order':
            ok, _, _ = await db.validate_coupon(c.code, message.from_user.id, amount_rub)
            if ok: valid.append(c)

    if valid:
        await state.set_state(P2PStates.entering_promo)
        kb = coupons_selection_keyboard(valid, skip_cb="p2p_skip_promo")
        await message.answer(f"🎁 <b>У вас есть купоны!</b>\n\nВыберите купон для скидки или пропустите этот шаг.\n\nСумма: {_fmt_rub(amount_rub)} ₽", reply_markup=kb)
    else:
        await _p2p_ask_for_details_or_wallet(message, state)


async def _p2p_ask_for_details_or_wallet(target, state: FSMContext):
    data = await state.get_data()
    action = data.get('p2p_action')
    coin = data.get('p2p_coin')
    rate = data.get('p2p_rate')
    amount_rub = data.get('p2p_amount_rub')
    amount_crypto = data.get('p2p_amount_crypto')
    
    discount = data.get('p2p_discount_percent', 0)
    if discount > 0:
        if action == 'buy':
            amount_rub = amount_rub * (1 - discount / 100)
            amount_crypto = amount_rub / rate
        else:
            amount_rub = amount_rub * (1 + discount / 100)
        await state.update_data(p2p_amount_rub=round(amount_rub, 2), p2p_amount_crypto=round(amount_crypto, 8))
        
    network = COIN_NETWORKS.get(coin, '')
    kb = InlineKeyboardBuilder()
    kb.button(text="❌ Отмена", callback_data="p2p_cancel")

    if action == 'buy':
        prompt = (
            f"📋 <b>Заявка на покупку {coin}</b>\n\n"
            f"Сумма к оплате: <b>{_fmt_rub(amount_rub)} ₽</b>\n"
            f"Вы получите: <b>{_fmt_crypto(amount_crypto)} {coin}</b>\n"
            f"Курс: {_fmt_rub(rate)} ₽\nСеть: <b>{network}</b>\n\n"
            f"Введите адрес вашего <b>{coin}</b>-кошелька:"
        )
        await state.set_state(P2PStates.entering_wallet)
        if isinstance(target, CallbackQuery): await target.message.answer(prompt, reply_markup=kb.as_markup(), parse_mode="HTML")
        else: await target.answer(prompt, reply_markup=kb.as_markup(), parse_mode="HTML")
    else:
        prompt = (
            f"📋 <b>Заявка на продажу {coin}</b>\n\n"
            f"Вы отправите: <b>{_fmt_crypto(amount_crypto)} {coin}</b>\n"
            f"Вы получите: <b>{_fmt_rub(amount_rub)} ₽</b>\n"
            f"Курс: {_fmt_rub(rate)} ₽\nСеть: <b>{network}</b>\n\n"
            f"Введите реквизиты для получения рублей:\n<i>(номер карты / телефон / банк — например: 2200 1234 5678 9012, Сбер)</i>"
        )
        await state.set_state(P2PStates.entering_payment_details)
        if isinstance(target, CallbackQuery): await target.message.answer(prompt, reply_markup=kb.as_markup(), parse_mode="HTML")
        else: await target.answer(prompt, reply_markup=kb.as_markup(), parse_mode="HTML")

    await db.users.record_acquisition_step(target.from_user.id, "quote")


@router.callback_query(P2PStates.entering_promo, F.data.startswith("apply_coupon_"))
async def p2p_apply_coupon(callback: CallbackQuery, state: FSMContext, db: Database):
    if await _block_if_disabled(callback):
        await state.clear()
        return
    code = callback.data.split("_")[2]
    data = await state.get_data()
    amount_rub = data.get('p2p_amount_rub')
    is_valid, msg, coupon = await db.validate_coupon(code, callback.from_user.id, amount_rub)
    if is_valid:
        if coupon.discount_type == 'percent':
            discount = coupon.discount_value
        else:
            discount = (coupon.discount_value / amount_rub) * 100
        await state.update_data(p2p_discount_percent=discount, p2p_coupon_code=code)
        await _p2p_ask_for_details_or_wallet(callback, state)
    else:
        await callback.answer(f"❌ {msg}", show_alert=True)


@router.callback_query(P2PStates.entering_promo, F.data == "p2p_skip_promo")
async def p2p_skip_promo(callback: CallbackQuery, state: FSMContext):
    if await _block_if_disabled(callback):
        await state.clear()
        return
    await state.update_data(p2p_discount_percent=0, p2p_coupon_code=None)
    await _p2p_ask_for_details_or_wallet(callback, state)


@router.callback_query(P2PStates.entering_promo, F.data == "promo_manual")
async def p2p_promo_manual(callback: CallbackQuery, state: FSMContext):
    if await _block_if_disabled(callback):
        await state.clear()
        return
    await state.set_state(P2PStates.entering_promo_text)
    await callback.message.answer("🎁 <b>Промокод</b>\n\nВведите код промокода или нажмите /cancel:")
    await callback.answer()


@router.message(P2PStates.entering_promo_text)
async def p2p_promo_text(message: Message, state: FSMContext, db: Database):
    if await _block_if_disabled(message):
        await state.clear()
        return
    code = message.text.strip()
    data = await state.get_data()
    amount_rub = data.get('p2p_amount_rub')
    is_valid, msg, coupon = await db.validate_coupon(code, message.from_user.id, amount_rub)
    if is_valid:
        if coupon.discount_type == 'percent':
            discount = coupon.discount_value
        else:
            discount = (coupon.discount_value / amount_rub) * 100
        await state.update_data(p2p_discount_percent=discount, p2p_coupon_code=code)
        await _p2p_ask_for_details_or_wallet(message, state)
    else:
        await message.answer(f"❌ {msg}\nПродолжаем без скидки.")
        await state.update_data(p2p_discount_percent=0, p2p_coupon_code=None)
        await _p2p_ask_for_details_or_wallet(message, state)


@router.message(P2PStates.entering_wallet)
async def p2p_wallet_received(message: Message, state: FSMContext, bot: Bot, payment_service: PaymentService, user_service: UserService):
    if await _block_if_disabled(message):
        await state.clear()
        return
    address = (message.text or '').strip()
    data = await state.get_data()
    coin = data.get('p2p_coin')
    network = COIN_NETWORKS.get(coin, '')
    if not _validate_address(address, coin):
        await message.answer(f"❌ Похоже, это не валидный {coin}-адрес ({network}).\nПроверьте и отправьте ещё раз.")
        return
    await user_service.register_or_update(
        user_id=message.from_user.id, username=message.from_user.username,
        first_name=message.from_user.first_name, last_name=message.from_user.last_name
    )
    await _create_p2p_order(message=message, state=state, bot=bot, payment_service=payment_service, crypto_address=address, user_payment_details=None)


@router.message(P2PStates.entering_payment_details)
async def p2p_details_received(message: Message, state: FSMContext, bot: Bot, payment_service: PaymentService, user_service: UserService):
    if await _block_if_disabled(message):
        await state.clear()
        return
    details = (message.text or '').strip()
    if len(details) < 5:
        await message.answer("❌ Реквизиты слишком короткие. Введите подробнее (карта, банк).")
        return
    await user_service.register_or_update(
        user_id=message.from_user.id, username=message.from_user.username,
        first_name=message.from_user.first_name, last_name=message.from_user.last_name
    )
    await _create_p2p_order(message=message, state=state, bot=bot, payment_service=payment_service, crypto_address='N/A', user_payment_details=details)


async def _create_p2p_order(message: Message, state: FSMContext, bot: Bot, payment_service: PaymentService, crypto_address: str, user_payment_details):
    # Финальная защита от гонки: если админ выключил P2P, пока клиент вводил данные
    if await _block_if_disabled(message):
        await state.clear()
        return
    data = await state.get_data()
    action = data.get('p2p_action')
    coin = data.get('p2p_coin')
    rate = data.get('p2p_rate')
    amount_rub = data.get('p2p_amount_rub')
    amount_crypto = data.get('p2p_amount_crypto')
    network = COIN_NETWORKS.get(coin, '')
    discount_percent = data.get('p2p_discount_percent', 0)
    coupon_code = data.get('p2p_coupon_code')

    if not all([action, coin, rate, amount_rub, amount_crypto]):
        await message.answer("❌ Ошибка: данные потеряны. Начните заново через меню.")
        await state.clear()
        return

    order_type = 'p2p_buy' if action == 'buy' else 'p2p_sell'
    username = message.from_user.username
    coupon_id = None
    if coupon_code:
        coupon = await db.get_coupon(coupon_code)
        if coupon: coupon_id = coupon.id

    try:
        order_id = await db.create_order(
            user_id=message.from_user.id, username=username, crypto_type=coin,
            amount_rub=amount_rub, amount_crypto=amount_crypto, rate=rate,
            fee_percent=0, crypto_address=crypto_address,
            promo_code=coupon_code, discount_percent=discount_percent,
            coupon_id=coupon_id, order_type=order_type, network=network,
            user_payment_details=user_payment_details,
        )
        if coupon_id:
            await db.use_coupon(coupon_id, message.from_user.id, order_id)
    except Exception as e:
        logger.exception(f"Ошибка создания P2P-заявки: {e}")
        await message.answer("❌ Не удалось создать заявку. Попробуйте позже.")
        await state.clear()
        return

    order = await db.get_order(order_id)
    public_number = order.public_order_number if order and order.public_order_number else order_id
    safe_username = escape_html(username) if username else 'N/A'

    if action == 'buy':
        payment_mode = await db.get_payment_mode()
        payment_source = await db.get_manual_payment_source()
        payment_info = await payment_service.get_bank_details_for_order(payment_mode, payment_source)
        if payment_info.get('success') and payment_info.get('auto'):
            text = (
                f"✅ <b>Заявка #{public_number} создана!</b>\n\n"
                f"💳 <b>Реквизиты для оплаты:</b>\nБанк: {escape_html(payment_info['bank_name'])}\n"
                f"Карта: <code>{escape_html(payment_info['card_number'])}</code>\nПолучатель: {escape_html(payment_info['holder_name'])}\n\n"
                f"💰 <b>Сумма к переводу:</b> {_fmt_rub(amount_rub)} ₽\n"
                f"💵 <b>Вы получите:</b> {_fmt_crypto(amount_crypto)} {coin}\n"
                f"📬 На адрес: <code>{escape_html(crypto_address)}</code>\n\n"
                f"⚠️ После оплаты нажмите «Прикрепить чек» и отправьте PDF."
            )
            await message.answer(text, reply_markup=receipt_keyboard(order_id), parse_mode="HTML")
        else:
            text = (
                f"✅ <b>Заявка #{public_number} создана!</b>\n\nОжидайте — администратор пришлёт реквизиты для оплаты.\n\n"
                f"💰 Сумма: {_fmt_rub(amount_rub)} ₽\n💵 Получите: {_fmt_crypto(amount_crypto)} {coin}\n"
            )
            await message.answer(text, reply_markup=order_info_keyboard(order_id), parse_mode="HTML")

        admin_text = (
            f"🔔 <b>P2P-покупка #{public_number}</b>\n\n"
            f"👤 @{safe_username} (ID: {message.from_user.id})\n🪙 {coin} ({network})\n"
            f"💰 Оплата: {_fmt_rub(amount_rub)} ₽\n💵 Получит: {_fmt_crypto(amount_crypto)} {coin}\n"
            f"📬 Адрес: <code>{escape_html(crypto_address)}</code>\n💱 Курс: {_fmt_rub(rate)} ₽\n"
        )
        await notify_admins(bot, admin_text, reply_markup=(auto_pending_keyboard(order_id) if payment_info.get('auto') else manual_pending_keyboard(order_id)))
    else:
        text = (
            f"✅ <b>Заявка #{public_number} создана!</b>\n\n"
            f"Вы продаёте: <b>{_fmt_crypto(amount_crypto)} {coin}</b>\n"
            f"Вы получите: <b>{_fmt_rub(amount_rub)} ₽</b> на реквизиты:\n"
            f"<code>{escape_html(user_payment_details)}</code>\n\n"
            f"⏳ Ожидайте — администратор пришлёт вам адрес <b>{network}</b> для отправки криптовалюты."
        )
        await message.answer(text, reply_markup=order_info_keyboard(order_id), parse_mode="HTML")
        admin_text = (
            f"🔔 <b>P2P-продажа #{public_number}</b>\n\n"
            f"👤 @{safe_username} (ID: {message.from_user.id})\n🪙 {coin} ({network})\n"
            f"💵 Клиент отправит: {_fmt_crypto(amount_crypto)} {coin}\n"
            f"💰 Клиент получит: {_fmt_rub(amount_rub)} ₽\n"
            f"📬 Реквизиты клиента: <code>{escape_html(user_payment_details)}</code>\n💱 Курс: {_fmt_rub(rate)} ₽\n\n"
            f"⚠️ Отправьте клиенту адрес для приёма крипты через кнопку «🏦 Отправить адрес для крипты»."
        )
        kb_sell = InlineKeyboardBuilder()
        kb_sell.button(text="🏦 Отправить адрес для крипты", callback_data=f"admin_p2p_address_{order_id}")
        kb_sell.button(text="💬 Написать клиенту", callback_data=f"admin_msg_{order_id}")
        kb_sell.adjust(1)
        await notify_admins(bot, admin_text, reply_markup=kb_sell.as_markup())

    await state.clear()


@router.callback_query(F.data.startswith("p2p_client_confirm_tx_"))
async def p2p_client_confirm_tx_start(callback: CallbackQuery, state: FSMContext):
    order_id = int(callback.data.split("_")[4])
    order = await db.get_order(order_id)
    if not order or order.user_id != callback.from_user.id:
        await callback.answer("❌ Заявка не найдена", show_alert=True)
        return
    if order.status != 'pending':
        await callback.answer("❌ Эта заявка уже обрабатывается или закрыта.", show_alert=True)
        return
    await state.update_data(p2p_tx_order_id=order_id)
    await state.set_state(P2PStates.entering_client_tx_hash)
    await callback.message.answer("✏️ Введите <b>хеш транзакции</b> (TX Hash), подтверждающий отправку криптовалюты.\nДля отмены введите /cancel.", parse_mode="HTML")
    await callback.answer()


@router.message(P2PStates.entering_client_tx_hash)
async def p2p_client_tx_hash_received(message: Message, state: FSMContext, bot: Bot):
    if message.text == "/cancel":
        await state.clear()
        await message.answer("❌ Ввод хеша отменён.")
        return
    tx_hash = message.text.strip()
    if len(tx_hash) < 10:
        await message.answer("❌ Хеш слишком короткий. Скопируйте его из кошелька и попробуйте снова.")
        return
    data = await state.get_data()
    order_id = data.get('p2p_tx_order_id')
    order = await db.get_order(order_id)
    if not order:
        await message.answer("❌ Заявка не найдена.")
        await state.clear()
        return
    await db.update_order_tx_hash(order_id, tx_hash, admin_id=0)
    await db.update_order_status(order_id, 'paid', admin_comment="Клиент отправил крипту, хеш прикреплён", expected_status='pending')
    await message.answer(f"✅ Хеш транзакции принят! Заявка #{order.public_order_number} переведена в статус «На проверке».\nОжидайте, администратор проверит поступление средств и переведёт вам рубли.")
    explorer_url = _get_explorer_url(order.crypto_type, tx_hash)
    hash_text = f"🔗 Хеш: <code>{escape_html(tx_hash)}</code>\n"
    if explorer_url: hash_text += f"<a href='{explorer_url}'>👀 Открыть в эксплорере</a>\n"
    admin_text = f"🔔 <b>Клиент прислал хеш по заявке #{order.public_order_number} (Продажа)</b>\n\n👤 @{escape_html(order.username or 'N/A')}\n🪙 {order.crypto_type} ({order.network})\n{hash_text}\nПроверьте поступление крипты и подтвердите заявку в разделе «Заявки»."
    await notify_admins(bot, admin_text)
    await state.clear()


@router.callback_query(F.data == "p2p_cancel")
async def p2p_cancel(callback: CallbackQuery, state: FSMContext):
    await state.clear()
    await safe_edit_message(callback.message, "❌ Создание P2P-заявки отменено.")
    await callback.message.answer("Выберите действие в меню 👇", reply_markup=exchange_menu_keyboard())
    await callback.answer()


def _get_explorer_url(crypto_type: str, tx_hash: str) -> Optional[str]:
    """URL эксплорера для просмотра транзакции (было в admin/orders.py, здесь — локальная копия)."""
    if not tx_hash or tx_hash == 'N/A':
        return None
    cur = (crypto_type or "").upper()
    if cur == 'BTC':
        return f"https://live.blockcypher.com/btc/tx/{tx_hash}/"
    elif cur == 'LTC':
        return f"https://live.blockcypher.com/ltc/tx/{tx_hash}/"
    elif cur in ['USDT', 'TRX']:
        return f"https://tronscan.org/#/transaction/{tx_hash}"
    return None