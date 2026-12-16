# bot/admin/finance.py
"""Обработчики админ-панели для финансов"""

import logging
from datetime import datetime
from aiogram import Router, F
from aiogram.types import Message, CallbackQuery
from aiogram.fsm.context import FSMContext
from aiogram.utils.keyboard import InlineKeyboardBuilder

from bot.services.db import db
from bot.services.crypto_api import crypto_api
from bot.services.admin_finance_service import AdminFinanceService
from bot.admin.main import is_admin
from bot.admin.states import AdminStates
from bot.config.settings import config
from bot.utils.helpers import safe_edit_message, escape_html

logger = logging.getLogger(__name__)
router = Router()


@router.callback_query(F.data == "admin_finance_menu")
async def admin_finance_menu(callback: CallbackQuery):
    if not await is_admin(callback.from_user.id):
        await callback.answer("⛔ Нет доступа", show_alert=True)
        return

    keyboard = InlineKeyboardBuilder()
    keyboard.button(text="📊 Статистика комиссий", callback_data="admin_finance_stats")
    keyboard.button(text="📈 Графики", callback_data="admin_finance_charts")
    keyboard.button(text="➕ Добавить расход", callback_data="admin_finance_add_expense")
    keyboard.button(text="📋 История операций", callback_data="admin_finance_history")
    keyboard.button(text="🔄 Обновить курсы", callback_data="admin_finance_refresh_rates")
    keyboard.button(text="Фонды", callback_data="treasury_menu")
    keyboard.button(text="Пополнения кошельков", callback_data="funding_menu")
    if callback.from_user.id in config.ADMIN_IDS:
        keyboard.button(text="Сбросить отчётность", callback_data="admin_finance_reset")
    keyboard.button(text="🔙 Назад", callback_data="admin_back_main")
    keyboard.adjust(2, 2, 2, 1, 1)

    text = "💰 <b>Финансовое меню</b>\n\nВыберите действие:"
    await safe_edit_message(callback.message, text, reply_markup=keyboard.as_markup(), parse_mode="HTML")
    await callback.answer()


@router.callback_query(F.data == "admin_finance_reset")
async def admin_finance_reset(callback: CallbackQuery, state: FSMContext):
    if not await is_admin(callback.from_user.id):
        await callback.answer("⛔ Нет доступа", show_alert=True)
        return

    await state.update_data(finance_reset_message_id=callback.message.message_id)
    keyboard = InlineKeyboardBuilder()
    keyboard.button(text="Подтвердить сброс", callback_data="admin_finance_reset_confirm")
    keyboard.button(text="Отмена", callback_data="admin_finance_reset_cancel")
    await safe_edit_message(
        callback.message,
        "Начать новый отчётный период? Финансы и дашборд обнулятся. "
        "Существующие заявки и операции сохранятся в базе.",
        reply_markup=keyboard.as_markup(),
    )
    await callback.answer()


@router.callback_query(F.data.in_({"admin_finance_reset_confirm", "admin_finance_reset_cancel"}))
async def admin_finance_reset_finish(callback: CallbackQuery, state: FSMContext):
    admin_id = callback.from_user.id
    if not await is_admin(admin_id):
        await callback.answer("⛔ Нет доступа", show_alert=True)
        return

    data = await state.get_data()
    if data.get("finance_reset_message_id") != callback.message.message_id:
        await callback.answer("Откройте подтверждение сброса заново.", show_alert=True)
        return

    await state.update_data(finance_reset_message_id=None)
    if callback.data == "admin_finance_reset_cancel":
        await admin_finance_menu(callback)
        return

    await db.finance.reset_reporting_period()
    logger.info("Администратор %s начал новый отчётный период", admin_id)
    keyboard = InlineKeyboardBuilder()
    keyboard.button(text="К финансам", callback_data="admin_finance_menu")
    keyboard.button(text="К дашборду", callback_data="admin_dashboard")
    await safe_edit_message(callback.message, "✅ Начат новый отчётный период.", reply_markup=keyboard.as_markup())
    await callback.answer()


@router.callback_query(F.data == "admin_finance_stats")
async def admin_finance_stats(callback: CallbackQuery, admin_finance_service: AdminFinanceService):
    if not await is_admin(callback.from_user.id):
        await callback.answer("⛔ Нет доступа", show_alert=True)
        return

    stats_24h = await admin_finance_service.get_financial_stats(days=1)
    stats_7d = await admin_finance_service.get_financial_stats(days=7)
    stats_30d = await admin_finance_service.get_financial_stats(days=30)

    text = (
        f"📊 <b>Финансовая статистика</b>\n\n"
        f"<b>За 24 часа:</b>\n"
        f"   💰 Комиссия обменника: {stats_24h['revenue']:,.0f} ₽\n"
        f"   📤 Операционные расходы: {stats_24h['expenses']:,.0f} ₽\n"
        f"   Сетевые расходы по расчёту: {stats_24h['network_expenses']:,.0f} ₽\n"
        f"   📈 Результат по учёту: {stats_24h['profit']:,.0f} ₽\n"
        f"   Выплаты сотрудникам: {stats_24h['staff_payouts']:,.0f} ₽\n"
        f"   🔄 Оборот: {stats_24h['trading_volume']:,.0f} ₽\n\n"
        f"<b>За 7 дней:</b>\n"
        f"   💰 Комиссия обменника: {stats_7d['revenue']:,.0f} ₽\n"
        f"   📤 Операционные расходы: {stats_7d['expenses']:,.0f} ₽\n"
        f"   Сетевые расходы по расчёту: {stats_7d['network_expenses']:,.0f} ₽\n"
        f"   📈 Результат по учёту: {stats_7d['profit']:,.0f} ₽\n"
        f"   Выплаты сотрудникам: {stats_7d['staff_payouts']:,.0f} ₽\n"
        f"   🔄 Оборот: {stats_7d['trading_volume']:,.0f} ₽\n\n"
        f"<b>За 30 дней:</b>\n"
        f"   💰 Комиссия обменника: {stats_30d['revenue']:,.0f} ₽\n"
        f"   📤 Операционные расходы: {stats_30d['expenses']:,.0f} ₽\n"
        f"   Сетевые расходы по расчёту: {stats_30d['network_expenses']:,.0f} ₽\n"
        f"   📈 Результат по учёту: {stats_30d['profit']:,.0f} ₽\n"
        f"   Выплаты сотрудникам: {stats_30d['staff_payouts']:,.0f} ₽\n"
        f"   🔄 Оборот: {stats_30d['trading_volume']:,.0f} ₽\n\n"
        f"<b>Маржинальность:</b> {(stats_30d['profit'] / stats_30d['revenue'] * 100) if stats_30d['revenue'] > 0 else 0:.1f}%"
    )

    keyboard = InlineKeyboardBuilder()
    keyboard.button(text="🔙 Назад", callback_data="admin_finance_menu")

    await safe_edit_message(callback.message, text, reply_markup=keyboard.as_markup(), parse_mode="HTML")
    await callback.answer()


@router.callback_query(F.data == "admin_finance_charts")
async def admin_finance_charts(callback: CallbackQuery, admin_finance_service: AdminFinanceService):
    if not await is_admin(callback.from_user.id):
        await callback.answer("⛔ Нет доступа", show_alert=True)
        return

    rows = await admin_finance_service.get_daily_stats(days=7)
    peak = max((row["volume"] for row in rows), default=0)
    lines = ["<b>Оборот и комиссия по дням</b>", ""]
    for row in reversed(rows):
        width = max(1, round(row["volume"] / peak * 12)) if peak and row["volume"] > 0 else 0
        bar = "━" * width + "─" * (12 - width)
        lines.append(
            f'{row["date"]} · {row["orders_count"]} заявок\n'
            f'<code>{bar}</code>  {row["volume"]:,.0f} ₽\n'
            f'Комиссия {row["fee_earned"]:,.0f} ₽'
        )
    if not rows:
        lines.append("За последние 7 дней завершённых обменов нет.")
    keyboard = InlineKeyboardBuilder()
    keyboard.button(text="Назад", callback_data="admin_finance_menu")
    await safe_edit_message(callback.message, "\n\n".join(lines), reply_markup=keyboard.as_markup(), parse_mode="HTML")
    await callback.answer()


@router.callback_query(F.data == "admin_finance_history")
async def admin_finance_history(callback: CallbackQuery, admin_finance_service: AdminFinanceService):
    if not await is_admin(callback.from_user.id):
        await callback.answer("⛔ Нет доступа", show_alert=True)
        return

    records = await admin_finance_service.get_recent_records(limit=20)

    if not records:
        text = "📭 История операций пуста."
        keyboard = InlineKeyboardBuilder()
        keyboard.button(text="🔙 Назад", callback_data="admin_finance_menu")
        await safe_edit_message(callback.message, text, reply_markup=keyboard.as_markup())
        await callback.answer()
        return

    text = "📋 <b>Последние финансовые операции:</b>\n\n"
    for rec in records:
        emoji = {
            'income': '💰',
            'expense': '📤',
            'profit': '📈'
        }.get(rec.record_type, '🔄')

        sign = '+' if rec.record_type in ('income', 'profit') else '-'
        amount_str = f"{sign}{rec.amount:,.0f} ₽"

        text += (
            f"{emoji} <b>{escape_html(rec.category)}</b>\n"
            f"   {amount_str} | {rec.created_at[:16]}\n"
            f"   {escape_html(rec.description or '—')}\n"
            f"   {rec.currency}\n\n"
        )

    keyboard = InlineKeyboardBuilder()
    keyboard.button(text="🔙 Назад", callback_data="admin_finance_menu")

    await safe_edit_message(callback.message, text, reply_markup=keyboard.as_markup(), parse_mode="HTML")
    await callback.answer()


@router.callback_query(F.data == "admin_finance_add_expense")
async def admin_add_expense_start(callback: CallbackQuery, state: FSMContext):
    if not await is_admin(callback.from_user.id):
        await callback.answer("⛔ Нет доступа", show_alert=True)
        return

    await state.set_state(AdminStates.adding_expense)
    text = "➕ <b>Добавление расхода</b>\n\nВведите сумму расхода в рублях:"
    await safe_edit_message(callback.message, text, parse_mode="HTML")
    await callback.answer()


@router.message(AdminStates.adding_expense)
async def admin_add_expense_amount(message: Message, state: FSMContext):
    try:
        amount = float(message.text.replace(" ", "").replace(",", "."))
        await state.update_data(expense_amount=amount)
        await state.set_state(AdminStates.adding_expense_desc)
        await message.answer("Введите описание расхода:")
    except ValueError:
        await message.answer("❌ Пожалуйста, введите корректное число:")


@router.message(AdminStates.adding_expense_desc)
async def admin_add_expense_desc(message: Message, state: FSMContext, admin_finance_service: AdminFinanceService):
    data = await state.get_data()
    amount = data.get('expense_amount')
    description = message.text

    await admin_finance_service.add_expense(amount, description, message.from_user.id)

    text = f"✅ Расход добавлен:\n\nСумма: {amount:,.0f} ₽\nОписание: {escape_html(description)}"
    keyboard = InlineKeyboardBuilder()
    keyboard.button(text="🔙 К финансам", callback_data="admin_finance_menu")

    await message.answer(text, reply_markup=keyboard.as_markup())
    await state.clear()


@router.callback_query(F.data == "admin_finance_refresh_rates")
async def admin_finance_refresh_rates(callback: CallbackQuery, admin_finance_service: AdminFinanceService):
    if not await is_admin(callback.from_user.id):
        await callback.answer("⛔ Нет доступа", show_alert=True)
        return

    await callback.answer("🔄 Обновляю курсы...", show_alert=False)

    prices = await admin_finance_service.get_exchange_rates(force_refresh=True)

    text = (
        "✅ <b>Курсы успешно обновлены!</b>\n\n"
        f"₿ BTC: {prices['BTC']:,.0f} ₽\n"
        f"Ł LTC: {prices['LTC']:,.0f} ₽\n\n"
        f"Время обновления: {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}"
    )

    keyboard = InlineKeyboardBuilder()
    keyboard.button(text="🔙 Назад", callback_data="admin_finance_menu")

    await safe_edit_message(callback.message, text, reply_markup=keyboard.as_markup(), parse_mode="HTML")
    await callback.answer()