# bot/handlers/profile.py
"""Обработчики для личного кабинета пользователя."""

import logging
import os
from urllib.parse import urlencode
from datetime import datetime, timedelta, timezone
from aiogram import Router, F
from aiogram.exceptions import TelegramAPIError
from aiogram.types import Message, CallbackQuery, BufferedInputFile, ChatJoinRequest
from aiogram.filters import Command
from aiogram.fsm.context import FSMContext
from aiogram.utils.keyboard import InlineKeyboardBuilder

from bot.utils.cards import card, replace_card
from bot.utils.panel import current
from bot.services.db import db
from bot.services.coupon_service import coupon_service
from bot.services.review_service import review_service
from bot.admin.main import is_admin
from bot.utils.helpers import escape_html
from bot.utils.qr_generator import generate_qr_bytes

logger = logging.getLogger(__name__)
router = Router()
VIP_CHAT_ID = os.getenv("VIP_CHAT_ID", "").strip()
VIP_MIN_EXCHANGES = 5


async def get_user_profile_keyboard(user_id: int):
    kb = InlineKeyboardBuilder()

    kb.button(text="📊 Статистика", callback_data="user_stats")
    kb.button(text="💰 Балансы", callback_data="user_bonus")

    kb.button(text="📋 Мои заявки", callback_data="user_orders")
    kb.button(text="🎫 Купоны", callback_data="user_my_coupons")

    kb.button(text="🎁 Промокоды", callback_data="user_promos")
    kb.button(text="📝 Отзывы", callback_data="user_my_reviews")

    kb.button(text="🔗 Пригласить друзей", callback_data="user_referral")
    kb.button(text="⚙️ Настройки", callback_data="user_settings")

    kb.button(text="Мои адреса", callback_data="book:list")
    kb.button(text="Избранное", callback_data="nav:favorites")
    partner = await db.partners.get_partner(user_id)
    if partner and partner.is_active:
        kb.button(text="🤝 Партнёрский кабинет", callback_data="user_partner_cabinet")

    if await is_admin(user_id):
        kb.button(text="👑 Админка", callback_data="user_admin_panel")

    if VIP_CHAT_ID:
        kb.button(text="💎 Grand Chat", callback_data="user_vip_chat")
    kb.button(text="🔙 Главное меню", callback_data="user_back_main")

    layout = [2, 2, 2, 2, 2]
    if partner and partner.is_active:
        layout.append(1)
    if await is_admin(user_id):
        layout.append(1)
    if VIP_CHAT_ID:
        layout.append(1)
    layout.append(1)
    kb.adjust(*layout)

    return kb.as_markup()


@router.callback_query(F.data == "user_vip_chat")
async def show_vip_chat(callback: CallbackQuery):
    if not VIP_CHAT_ID or not isinstance(callback.message, Message) or callback.message.chat.type != "private":
        await callback.answer("Grand Chat доступен в личном кабинете бота.", show_alert=True)
        return
    await callback.answer()
    user_id = callback.from_user.id
    completed = await db.users.count_vip_exchanges(user_id)
    if completed < VIP_MIN_EXCHANGES:
        await card(callback.message, "vip",
            f"💎 Grand Chat\n\nЗавершённые обмены: {completed} из {VIP_MIN_EXCHANGES}.\n"
            "После пятого обмена здесь появится приглашение в закрытый чат."
        )
        return
    try:
        invite = await callback.bot.create_chat_invite_link(
            chat_id=int(VIP_CHAT_ID), name=f"grand-vip-{user_id}",
            expire_date=datetime.now(timezone.utc) + timedelta(minutes=30),
            creates_join_request=True,
        )
    except (TelegramAPIError, ValueError):
        logger.warning("Не удалось создать приглашение Grand Chat", exc_info=True)
        await callback.message.answer("Приглашение временно недоступно. Попробуй позже.")
        return
    keyboard = InlineKeyboardBuilder()
    keyboard.button(text="Вступить в Grand Chat", url=invite.invite_link)
    await card(callback.message, "vip",
        "💎 Твоё приглашение в Grand Chat готово. Оно действует 30 минут. "
        "Нажми кнопку и отправь запрос на вступление.",
        reply_markup=keyboard.as_markup(),
    )


@router.chat_join_request()
async def approve_vip_join(request: ChatJoinRequest):
    invite = request.invite_link
    if str(request.chat.id) != VIP_CHAT_ID or not invite or invite.creator.id != request.bot.id:
        return
    if not (invite.name or "").startswith("grand-vip-"):
        return
    user_id = request.from_user.id
    if invite.name != f"grand-vip-{user_id}" or await db.users.count_vip_exchanges(user_id) < VIP_MIN_EXCHANGES:
        await request.decline()
        return
    await request.approve()
    await request.bot.revoke_chat_invite_link(request.chat.id, invite.invite_link)


def _build_referral_link(bot_username: str, user) -> str:
    code = getattr(user, "referral_code", None) or f"REF{user.user_id}"
    return f"https://t.me/{bot_username}?start={code}"


@router.message(Command("profile"))
@router.message(F.text == "👤 Личный кабинет")
async def cmd_profile(message: Message):
    await _show_profile(message, message.from_user)


async def _show_profile(message: Message, actor, *, edit=False):
    if message.chat.type != "private":
        await message.answer("Кабинет доступен в личном чате с ботом.")
        return
    user_id = actor.id
    user = await db.get_user(user_id)
    if not user:
        await db.add_or_update_user(
            user_id=user_id,
            username=actor.username,
            first_name=actor.first_name,
            last_name=actor.last_name
        )
        user = await db.get_user(user_id)

    is_banned, ban_reason = await db.is_user_banned(user_id)
    if is_banned:
        await message.answer(
            f"🚫 <b>Аккаунт заблокирован</b>\n\n"
            f"Причина: {escape_html(ban_reason or '—')}\n\n"
            f"Для разблокировки обратись в поддержку.",
            parse_mode="HTML"
        )
        return

    stats = await db.get_user_stats(user_id)
    
    # Получаем партнерский баланс
    partner = await db.partners.get_partner(user_id)
    partner_balance = partner.balance if partner else 0.0

    text = (
        f"👤 <b>Мой кабинет · Grand715</b>\n\n"
        f"<b>Информация:</b>\n"
        f"   ID: <code>{user.user_id}</code>\n"
        f"   Имя: {escape_html(user.first_name or 'Не указано')}\n"
        f"   Дата регистрации: {user.created_at[:10] if user.created_at else 'N/A'}\n\n"
        f"<b>Статистика:</b>\n"
        f"   Всего обменов: {stats['total_orders']}\n"
        f"   Общий объем: {stats['total_volume']:,.0f} ₽\n"
        f"   Сэкономлено: {stats['total_saved']:,.0f} ₽\n\n"
        f"<b>Балансы:</b>\n"
        f"   🤝 Партнерский: <b>{partner_balance:,.2f} ₽</b>\n"
        f"   🎁 Бонусный: <b>{user.bonus_balance:,.2f} ₽</b>\n\n"
    )

    if user.referral_code:
        text += f"<b>Реферальный код:</b> <code>{escape_html(user.referral_code)}</code>\n\n"

    if VIP_CHAT_ID:
        count = await db.users.count_vip_exchanges(user_id)
        left = max(0, VIP_MIN_EXCHANGES - count)
        text += f"💎 До Grand Chat осталось обменов · {left}\n" if left else "💎 Grand Chat доступен\n"
    text += "Выбери раздел"

    kb = await get_user_profile_keyboard(user_id)
    if edit:
        await replace_card(message, "profile", text, reply_markup=kb)
    else:
        await card(message, "profile", text, reply_markup=kb)


@router.callback_query(F.data == "user_orders")
async def user_orders(callback: CallbackQuery):
    from .orders import back_to_order_history

    await back_to_order_history(callback)


@router.callback_query(F.data == "user_partner_cabinet")
async def user_partner_cabinet(callback: CallbackQuery, state: FSMContext):
    user_id = callback.from_user.id
    partner = await db.partners.get_partner(user_id)
    if not partner or not partner.is_active:
        await callback.answer("⛔ Нет доступа к партнёрскому кабинету.", show_alert=True)
        return
    from bot.handlers.partner import partner_entry
    await partner_entry(callback.from_user.id, callback.bot)
    await callback.answer()


@router.callback_query(F.data == "user_admin_panel")
async def user_admin_panel(callback: CallbackQuery, state: FSMContext):
    if not await is_admin(callback.from_user.id):
        await callback.answer("⛔ Нет доступа к админ-панели.", show_alert=True)
        return
    from bot.admin.main import cmd_admin
    from .navigation import as_customer
    await cmd_admin(as_customer(callback), state)
    await callback.answer()


@router.callback_query(F.data == "user_stats")
async def user_stats(callback: CallbackQuery):
    user_id = callback.from_user.id
    stats = await db.get_user_stats(user_id)
    orders = await db.get_user_orders(user_id, limit=5)

    text = (
        f"📊 <b>Моя статистика</b>\n\n"
        f"<b>Общая информация:</b>\n"
        f"   Всего обменов: {stats['total_orders']}\n"
        f"   Общий объем: {stats['total_volume']:,.0f} ₽\n"
        f"   Сэкономлено на скидках: {stats['total_saved']:,.0f} ₽\n\n"
    )
    if orders:
        text += "<b>Последние заявки:</b>\n"
        for order in orders:
            status_emoji = {
                "pending": "⏳", "paid": "💳", "completed": "✅", "cancelled": "❌"
            }.get(order.status, "❓")
            status_text = {
                "pending": "Ожидает оплаты", "paid": "На проверке",
                "completed": "Выполнена", "cancelled": "Отменена"
            }.get(order.status, "Неизвестно")
            text += (
                f"{status_emoji} <b>#{order.id}</b> | {order.crypto_type}\n"
                f"   {order.amount_rub:,.0f} ₽ → {order.amount_crypto:.8f}\n"
                f"   Статус: {status_text}\n"
                f"   Дата: {order.created_at[:10] if order.created_at else 'N/A'}\n\n"
            )
    keyboard = InlineKeyboardBuilder()
    keyboard.button(text="🔙 Назад", callback_data="user_back_profile")
    await replace_card(callback.message, "profile", text, reply_markup=keyboard.as_markup(), parse_mode="HTML")
    await callback.answer()


@router.callback_query(F.data == "user_bonus")
async def user_bonus(callback: CallbackQuery):
    user_id = callback.from_user.id
    user = await db.get_user(user_id)
    partner = await db.partners.get_partner(user_id)
    
    if not user:
        await callback.answer("❌ Ошибка загрузки данных", show_alert=True)
        return
        
    partner_balance = partner.balance if partner else 0.0

    text = (
        f"💰 <b>Мои балансы</b>\n\n"
        f"🤝 <b>Партнерский баланс:</b> <b>{partner_balance:,.2f} ₽</b>\n"
        f"<i>(Начисляется за обмены ваших рефералов)</i>\n\n"
        f"🎁 <b>Бонусный баланс:</b> <b>{user.bonus_balance:,.2f} ₽</b>\n"
        f"<i>(Начисляется за победы в Колесе Фортуны)</i>\n\n"
        f"<b>Как заработать больше?</b>\n"
        f"• Приглашайте друзей по реферальной ссылке\n"
        f"• Используйте промокоды\n"
        f"• Совершайте обмены\n"
    )
    
    keyboard = InlineKeyboardBuilder()
    if partner and partner.is_active:
        keyboard.button(text="🤝 Партнёрский кабинет", callback_data="user_partner_cabinet")
    keyboard.button(text="🎰 Колесо фортуны", callback_data="spin:go")
    keyboard.button(text="🔗 Реферальная программа", callback_data="user_referral")
    keyboard.button(text="🔙 Назад", callback_data="user_back_profile")
    keyboard.adjust(1)
    
    await replace_card(callback.message, "bonus", text, reply_markup=keyboard.as_markup(), parse_mode="HTML")
    await callback.answer()


@router.callback_query(F.data == "user_promos")
async def user_promos(callback: CallbackQuery):
    user_id = callback.from_user.id
    try:
        all_promos = await db.get_all_promo_codes()
        used_promo_ids = set(await db.get_user_used_promo_ids(user_id))
        now = datetime.now().isoformat()
        available, used = [], []
        for promo in all_promos:
            if not promo.is_active:
                continue
            if promo.valid_to and promo.valid_to < now:
                continue
            if promo.id in used_promo_ids:
                used.append(promo)
            else:
                available.append(promo)

        text = "🎁 <b>Мои промокоды</b>\n\n"
        if available:
            text += "<b>Доступные для использования:</b>\n"
            for promo in available:
                text += f"• <code>{escape_html(promo.code)}</code> — скидка {promo.discount_percent}% (осталось {promo.max_uses - promo.used_count} шт.)\n"
        else:
            text += "Нет доступных промокодов.\n"
        if used:
            text += "\n<b>Использованные:</b>\n"
            for promo in used:
                text += f"• {escape_html(promo.code)} — скидка {promo.discount_percent}%\n"
        if not available and not used:
            text = "🎁 <b>Мои промокоды</b>\n\nПока нет промокодов. Следи за акциями!"
    except Exception as e:
        logger.error(f"[{user_id}] Ошибка при получении промокодов: {e}", exc_info=True)
        text = "❌ Произошла ошибка при загрузке промокодов."
    keyboard = InlineKeyboardBuilder()
    keyboard.button(text="🔙 Назад", callback_data="user_back_profile")
    await replace_card(callback.message, "bonus", text, reply_markup=keyboard.as_markup(), parse_mode="HTML")
    await callback.answer()


@router.callback_query(F.data == "user_my_coupons")
async def user_my_coupons(callback: CallbackQuery):
    user_id = callback.from_user.id
    coupons = await coupon_service.get_user_coupons(user_id)
    if not coupons:
        text = "🎫 <b>Мои купоны</b>\n\nПока нет доступных купонов."
    else:
        text = "🎫 <b>Мои купоны</b>\n\n"
        for coup in coupons:
            discount_str = f"{coup.discount_value}%" if coup.discount_type == 'percent' else f"{coup.discount_value:,.0f} ₽"
            on_str = "на всю сумму" if coup.discount_on == 'order' else "на комиссию"
            valid_str = "бессрочно" if not coup.valid_to else f"до {coup.valid_to[:10]}"
            text += (
                f"• <b>{escape_html(coup.code)}</b>\n"
                f"  Скидка: {discount_str} {on_str}\n"
                f"  {escape_html(coup.description or '—')}\n"
                f"  Действует: {valid_str}\n\n"
            )
    keyboard = InlineKeyboardBuilder()
    keyboard.button(text="🔙 Назад", callback_data="user_back_profile")
    await replace_card(callback.message, "bonus", text, reply_markup=keyboard.as_markup(), parse_mode="HTML")
    await callback.answer()


@router.callback_query(F.data == "user_my_reviews")
async def user_my_reviews(callback: CallbackQuery):
    user_id = callback.from_user.id
    reviews = await review_service.get_user_reviews(user_id)
    if not reviews:
        text = "📝 Пока нет отзывов."
    else:
        text = "📝 <b>Мои отзывы</b>\n\n"
        for rev in reviews:
            status = "✅ Опубликован" if rev.is_approved else "⏳ На модерации"
            rating_stars = "⭐" * rev.rating + "☆" * (5 - rev.rating)
            text += f"Заявка #{rev.order_id} {rating_stars} ({status})\n"
            text += f"Комментарий: {escape_html(rev.comment or '—')}\n"
            if rev.admin_reply:
                text += f"<i>Ответ: {escape_html(rev.admin_reply)}</i>\n"
            text += f"—— {rev.created_at[:10]}\n\n"
    keyboard = InlineKeyboardBuilder()
    keyboard.button(text="🔙 Назад", callback_data="user_back_profile")
    await replace_card(callback.message, "reviews", text, reply_markup=keyboard.as_markup(), parse_mode="HTML")
    await callback.answer()


# ==================== РЕФЕРАЛЫ + QR ====================

@router.callback_query(F.data.in_({"user_referral", "grand_qr"}))
async def user_referral(callback: CallbackQuery):
    user_id = callback.from_user.id
    user = await db.get_user(user_id)
    if not user:
        await callback.answer("❌ Ошибка загрузки данных", show_alert=True)
        return

    bot_info = await callback.bot.get_me()
    referral_link = _build_referral_link(bot_info.username, user)
    ref_code = user.referral_code or f"REF{user.user_id}"

    caption = (
        f"🔗 <b>Пригласи друзей</b>\n\n"
        f"<b>Код:</b> <code>{escape_html(ref_code)}</code>\n"
        f"<b>Ссылка:</b>\n<code>{escape_html(referral_link)}</code>\n\n"
        f"📲 Отправь другу ссылку или покажи QR-код.\n\n"
        f"💰 Получай <b>до 10%</b> с каждого обмена приглашённых."
    )

    kb = InlineKeyboardBuilder()
    params = urlencode({"url": referral_link, "text": "Заходи в Grand715 🦊"})
    kb.button(text="📤 Поделиться", url=f"https://t.me/share/url?{params}")
    if callback.data != "grand_qr":
        kb.button(text="Показать QR-код", callback_data="grand_qr")
    kb.button(text="🔙 Назад", callback_data="user_back_profile")
    kb.adjust(1)

    if callback.data == "grand_qr":
        qr_buf = generate_qr_bytes(referral_link)
        if qr_buf:
            photo = BufferedInputFile(qr_buf.read(), filename=f"ref_{user.user_id}.png")
            await current.get().draw("invite", caption, kb.as_markup(), custom_photo=photo)
        else:
            await callback.answer("QR-код недоступен. Скопируй ссылку из сообщения.", show_alert=True)
            return
    else:
        await replace_card(callback.message, "invite", caption, reply_markup=kb.as_markup())
    await callback.answer()


@router.callback_query(F.data == "user_settings")
async def user_settings(callback: CallbackQuery):
    await _settings_card(callback)


async def _settings_card(callback: CallbackQuery, status=None):
    user_id = callback.from_user.id
    user = await db.get_user(user_id)
    if not user:
        await callback.answer("❌ Ошибка загрузки данных", show_alert=True)
        return
    if status:
        await callback.answer(f"Уведомления {status}", show_alert=True)
    else:
        await callback.answer()
    text = (
        f"⚙️ <b>Настройки</b>\n\n"
        f"<b>Уведомления:</b> {'✅ Включены' if user.notifications_enabled else '❌ Отключены'}\n"
        f"<b>Язык:</b> {escape_html(user.language or 'ru')}\n\n"
        f"Выбери настройку для изменения:"
    )
    keyboard = InlineKeyboardBuilder()
    keyboard.button(text="🔔 Уведомления", callback_data="user_toggle_notifications")
    keyboard.button(text="🔙 Назад", callback_data="user_back_profile")
    keyboard.adjust(1)
    await replace_card(callback.message, "profile", text, reply_markup=keyboard.as_markup(), parse_mode="HTML")


@router.callback_query(F.data == "user_toggle_notifications")
async def user_toggle_notifications(callback: CallbackQuery):
    user_id = callback.from_user.id
    user = await db.get_user(user_id)
    if not user:
        await callback.answer("❌ Ошибка загрузки данных", show_alert=True)
        return
    new_value = not user.notifications_enabled
    await db.set_user_notifications(user_id, new_value)
    status = "включены" if new_value else "отключены"
    await _settings_card(callback, status)


@router.callback_query(F.data == "user_back_profile")
async def user_back_profile(callback: CallbackQuery):
    await _show_profile(callback.message, callback.from_user, edit=True)
    await callback.answer()


@router.callback_query(F.data == "user_back_main")
async def user_back_main(callback: CallbackQuery):
    from .start import show_home

    await show_home(callback.message, callback.from_user.first_name, edit=True)
    await callback.answer()
