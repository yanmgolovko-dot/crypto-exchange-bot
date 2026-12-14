# bot/admin/main.py
"""Главные обработчики админ-панели и общие функции."""

import logging
import os
from aiogram import Router, F, Bot
from aiogram.types import Message, CallbackQuery, FSInputFile
from aiogram.filters import Command
from aiogram.fsm.context import FSMContext
from aiogram.utils.keyboard import InlineKeyboardBuilder
from datetime import datetime

from bot.services.db import db
from bot.services.crypto_api import crypto_api
from bot.config.settings import config
from bot.utils.helpers import safe_edit_message, escape_html

logger = logging.getLogger(__name__)
router = Router()


async def is_admin(user_id: int) -> bool:
    if user_id in config.ADMIN_IDS:
        return True
    try:
        return await db.admins.is_admin(user_id)
    except AttributeError:
        async with db._connection.conn.execute(
            "SELECT 1 FROM admins WHERE user_id = ?", (user_id,)
        ) as cursor:
            result = await cursor.fetchone()
            return result is not None


async def notify_admins(bot: Bot, text: str, reply_markup=None, exclude_id: int = None):
    admin_ids = set(config.ADMIN_IDS)
    try:
        admins_from_db = await db.admins.get_all_admins()
        for admin in admins_from_db:
            admin_ids.add(admin.user_id)
    except AttributeError:
        async with db._connection.conn.execute("SELECT user_id FROM admins") as cursor:
            rows = await cursor.fetchall()
            for row in rows:
                admin_ids.add(row[0])

    for admin_id in admin_ids:
        if exclude_id and admin_id == exclude_id:
            continue
        try:
            await bot.send_message(admin_id, text, reply_markup=reply_markup, parse_mode="HTML")
            logger.info(f"Уведомление отправлено админу {admin_id}")
        except Exception as e:
            logger.error(f"Не удалось отправить сообщение админу {admin_id}: {e}")


async def send_receipt(chat_id, file_path, caption, bot: Bot):
    if not file_path or not os.path.exists(file_path):
        return False
    try:
        if file_path.lower().endswith('.pdf'):
            await bot.send_document(chat_id, FSInputFile(file_path), caption=caption)
        else:
            await bot.send_photo(chat_id, FSInputFile(file_path), caption=caption)
        return True
    except Exception as e:
        logger.error(f"Ошибка отправки чека: {e}")
        return False


def admin_main_keyboard():
    """Главная клавиатура админ-панели."""
    keyboard = InlineKeyboardBuilder()
    keyboard.button(text="＋ Закупка", callback_data="funding_start")
    keyboard.button(text="📋 Заявки", callback_data="admin_orders_menu")
    keyboard.button(text="💰 Финансы", callback_data="admin_finance_menu")
    keyboard.button(text="💳 Реквизиты", callback_data="admin_bank_menu") # <-- ДОБАВЛЕНА КНОПКА
    keyboard.button(text="⚙️ Курсы обмена", callback_data="admin_rates_menu")
    keyboard.button(text="👥 Пользователи", callback_data="admin_users_menu")
    keyboard.button(text="🔗 Реф. ссылки", callback_data="admin_ref_links_menu")
    keyboard.button(text="🎰 Мини-игра", callback_data="admin_spin_menu")
    keyboard.button(text="💎 Кошельки", callback_data="admin_wallets_menu")
    keyboard.button(text="🎯 Маркетинг", callback_data="admin_marketing_menu")
    keyboard.button(text="🪄 Фейк-менеджер", callback_data="admin_fake_menu")
    keyboard.button(text="📢 Рассылка", callback_data="admin_broadcast")
    keyboard.button(text="⚙️ Настройки", callback_data="admin_settings_menu")
    keyboard.button(text="🔍 Диагностика", callback_data="admin_diagnostic")
    keyboard.button(text="📊 Дашборд", callback_data="admin_dashboard")
    keyboard.button(text="👑 Управление админами", callback_data="admin_manage_admins")
    keyboard.adjust(2, 2, 2, 2, 2, 2, 2, 1)
    return keyboard.as_markup()


async def _build_admin_main_text() -> str:
    stats = await db.get_dashboard_stats()
    online = await db.get_online_users(minutes=5)
    payment_mode = await db.get_payment_mode()
    mode_text = "Авто" if payment_mode == 'auto' else "Ручной"

    return (
        f"🔐 <b>Админ-панель</b>\n\n"
        f"👥 <b>Пользователи:</b>\n"
        f"   Всего: {stats['total_users']}\n"
        f"   Онлайн: {online}\n"
        f"   Новых за 24ч: {stats['new_users_24h']}\n"
        f"   Активных за 24ч: {stats['active_users_24h']}\n"
        f"   Забанено: {stats['banned_users']}\n\n"
        f"📋 <b>Заявки:</b>\n"
        f"   Всего: {stats['total_orders']}\n"
        f"   ⏳ Ожидают оплаты: {stats['pending_orders']}\n"
        f"   💳 На проверке: {stats['paid_orders']}\n"
        f"   ✅ Выполнено: {stats['completed_orders']}\n\n"
        f"💰 <b>Финансы:</b>\n"
        f"   Оборот: {stats['total_volume']:,.0f} ₽\n"
        f"   За 24ч: {stats['volume_24h']:,.0f} ₽\n"
        f"   Комиссия обменника: {stats['total_fees']:,.0f} ₽\n\n"
        f"🎁 Акций активно: {stats['active_promos']}\n"
        f"💳 Реквизитов активно: {stats['active_bank_details']}\n\n"
        f"⚙️ <b>Текущий режим оплаты:</b> {mode_text}"
    )


@router.message(Command("admin"))
async def cmd_admin(message: Message, state: FSMContext):
    if not await is_admin(message.from_user.id):
        await message.answer("⛔ У вас нет доступа к админ-панели.")
        return

    await state.clear()
    text = await _build_admin_main_text()
    await message.answer(text, reply_markup=admin_main_keyboard(), parse_mode="HTML")


@router.callback_query(F.data == "admin_dashboard")
async def admin_dashboard(callback: CallbackQuery):
    if not await is_admin(callback.from_user.id):
        await callback.answer("⛔ Нет доступа", show_alert=True)
        return

    stats_24h = await db.get_financial_stats(days=1)
    stats_7d = await db.get_financial_stats(days=7)
    stats_30d = await db.get_financial_stats(days=30)
    daily_stats = await db.get_daily_stats(days=7)

    text = (
        f"📊 <b>Дашборд обменника</b>\n\n"
        f"<b>Последние 24 часа</b>\n"
        f"   Комиссия обменника: {stats_24h['revenue']:,.0f} ₽\n"
        f"   Операционные расходы: {stats_24h['expenses']:,.0f} ₽\n"
        f"   Сетевые расходы по расчёту: {stats_24h['network_expenses']:,.0f} ₽\n"
        f"   Результат по учёту: {stats_24h['profit']:,.0f} ₽\n"
        f"   Выплаты сотрудникам: {stats_24h['staff_payouts']:,.0f} ₽\n"
        f"   Оборот: {stats_24h['trading_volume']:,.0f} ₽\n\n"
        f"<b>Последние 7 суток</b>\n"
        f"   Комиссия обменника: {stats_7d['revenue']:,.0f} ₽\n"
        f"   Операционные расходы: {stats_7d['expenses']:,.0f} ₽\n"
        f"   Сетевые расходы по расчёту: {stats_7d['network_expenses']:,.0f} ₽\n"
        f"   Результат по учёту: {stats_7d['profit']:,.0f} ₽\n"
        f"   Выплаты сотрудникам: {stats_7d['staff_payouts']:,.0f} ₽\n"
        f"   Оборот: {stats_7d['trading_volume']:,.0f} ₽\n\n"
        f"<b>Последние 30 суток</b>\n"
        f"   Комиссия обменника: {stats_30d['revenue']:,.0f} ₽\n"
        f"   Операционные расходы: {stats_30d['expenses']:,.0f} ₽\n"
        f"   Сетевые расходы по расчёту: {stats_30d['network_expenses']:,.0f} ₽\n"
        f"   Результат по учёту: {stats_30d['profit']:,.0f} ₽\n"
        f"   Выплаты сотрудникам: {stats_30d['staff_payouts']:,.0f} ₽\n"
        f"   Оборот: {stats_30d['trading_volume']:,.0f} ₽\n\n"
    )

    wallets = await db.get_all_wallets()
    rates = await crypto_api.get_all_prices()
    balances = {
        coin: sum(wallet.balance for wallet in wallets if wallet.crypto_type == coin)
        for coin in ("BTC", "LTC")
    }
    text += "<b>Остатки активных кошельков</b>\n"
    for coin, balance in balances.items():
        rate = rates.get(coin)
        value = f" ≈ {balance * rate:,.0f} ₽" if rate else " · курс недоступен"
        if rate and rates.get("USD"):
            value += f" · {balance * rate / rates['USD']:,.2f} USDT"
        text += f"   {balance:.8f} {coin}{value}\n"
    text += "Оценка сохранённых остатков по текущему курсу. Результат обменов за период показан выше.\n\n"

    if daily_stats:
        text += "<b>Завершённые заявки по датам (UTC)</b>\n"
        for day in daily_stats[:5]:
            text += f"   {day['date']} · {day['orders_count']} шт. · {day['volume']:,.0f} ₽\n"

    keyboard = InlineKeyboardBuilder()
    keyboard.button(text="Пополнения кошельков", callback_data="funding_menu")
    keyboard.button(text="Сбросить отчётность", callback_data="admin_finance_reset")
    keyboard.button(text="🔙 Назад", callback_data="admin_back_main")

    await safe_edit_message(callback.message, text, reply_markup=keyboard.as_markup(), parse_mode="HTML")
    await callback.answer()


@router.callback_query(F.data == "admin_back_main")
async def admin_back_main(callback: CallbackQuery, state: FSMContext):
    if not await is_admin(callback.from_user.id):
        await callback.answer("⛔ Нет доступа", show_alert=True)
        return
    await state.clear()

    text = await _build_admin_main_text()
    try:
        await callback.message.edit_text(text, reply_markup=admin_main_keyboard(), parse_mode="HTML")
    except Exception:
        await callback.message.answer(text, reply_markup=admin_main_keyboard(), parse_mode="HTML")
    await callback.answer()