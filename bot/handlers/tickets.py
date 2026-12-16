# bot/handlers/tickets.py
"""Обработчики для работы с тикетами (поддержка) с непрерывным диалогом и файлами."""
import logging
import os
import secrets
from aiogram import Router, F, Bot
from aiogram.types import Message, CallbackQuery, FSInputFile
from aiogram.filters import Command, StateFilter
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.utils.keyboard import InlineKeyboardBuilder
from bot.services.ticket_service import ticket_service
from bot.admin.main import notify_admins
from bot.config.settings import config
from bot.utils.cards import card, replace_card
from bot.utils.helpers import escape_html

logger = logging.getLogger(__name__)
router = Router()
_TICKETS_DIR = os.path.join(os.path.dirname(os.path.dirname(__file__)), "data", "ticket_files")


class TicketStates(StatesGroup):
    waiting_for_subject = State()
    waiting_for_first_message = State()
    in_dialog = State()


def ticket_user_keyboard(ticket_id: int, in_dialog: bool = False) -> InlineKeyboardBuilder:
    kb = InlineKeyboardBuilder()
    if not in_dialog:
        kb.button(text="📝 Ответить", callback_data=f"ticket_reply_{ticket_id}")
    else:
        kb.button(text="❌ Завершить диалог", callback_data=f"ticket_exit_dialog_{ticket_id}")
    kb.button(text="🔒 Закрыть тикет", callback_data=f"ticket_close_{ticket_id}")
    kb.button(text="◀️ Назад к списку", callback_data="ticket_list")
    kb.adjust(1)
    return kb.as_markup()


def tickets_list_keyboard(tickets: list, page: int = 0, per_page: int = 5) -> InlineKeyboardBuilder:
    kb = InlineKeyboardBuilder()
    start = page * per_page
    for ticket in tickets[start:start + per_page]:
        status_emoji = "🟢" if ticket.status == 'open' else "🔴"
        kb.button(
            text=f"{status_emoji} #{ticket.id} {ticket.subject or 'Без темы'}",
            callback_data=f"ticket_view_{ticket.id}"
        )
    if page > 0:
        kb.button(text="◀️ Назад", callback_data=f"ticket_page_{page - 1}")
    if start + per_page < len(tickets):
        kb.button(text="Вперёд ▶️", callback_data=f"ticket_page_{page + 1}")
    kb.button(text="➕ Новый тикет", callback_data="ticket_new")
    kb.button(text="📋 В меню поддержки", callback_data="support_entry")
    kb.adjust(1)
    return kb.as_markup()


@router.message(F.text == "🆘 Поддержка")
async def support_entry(message: Message, state: FSMContext):
    user_id = message.from_user.id
    logger.info(f"[{user_id}] Вход в раздел поддержки")
    current_state = await state.get_state()
    if current_state == TicketStates.in_dialog.state:
        data = await state.get_data()
        ticket_id = data.get('active_ticket_id')
        if ticket_id:
            kb = InlineKeyboardBuilder()
            kb.button(text="💬 Продолжить диалог", callback_data=f"ticket_view_{ticket_id}")
            kb.button(text="📋 Все обращения", callback_data="ticket_list")
            kb.button(text="❌ Завершить диалог", callback_data=f"ticket_exit_dialog_{ticket_id}")
            kb.button(text="◀️ В меню поддержки", callback_data="support_entry")
            kb.adjust(1)
            await card(message, "help",
                "Есть открытый диалог. Что хочешь сделать?",
                reply_markup=kb.as_markup()
            )
            return
    kb = InlineKeyboardBuilder()
    kb.button(text="➕ Создать новый тикет", callback_data="ticket_new")
    kb.button(text="📋 Мои обращения", callback_data="ticket_list")
    kb.button(text="❓ Часто задаваемые вопросы", callback_data="ticket_faq")
    kb.button(text="🏠 Главное меню", callback_data="ticket_back_main")
    kb.adjust(1)
    await card(message, "help",
        "🆘 <b>Поддержка</b>\n\nВыбери действие:",
        reply_markup=kb.as_markup(),
        parse_mode="HTML"
    )


@router.callback_query(F.data == "support_entry")
async def support_entry_callback(callback: CallbackQuery, state: FSMContext):
    from .navigation import as_customer
    await support_entry(as_customer(callback), state)
    await callback.answer()


@router.callback_query(F.data == "ticket_faq")
async def ticket_faq(callback: CallbackQuery):
    text = (
        "❓ <b>Часто задаваемые вопросы</b>\n\n"
        "• <b>Как создать обращение?</b>\n"
        "  Нажми «Создать новый тикет» и следуй инструкциям.\n\n"
        "• <b>Как прикрепить файл?</b>\n"
        "  Во время диалога просто отправь файл (PDF, изображение).\n\n"
        "• <b>Как закрыть тикет?</b>\n"
        "  В просмотре тикета есть кнопка «Закрыть тикет».\n\n"
        "• <b>Как посмотреть историю обращений?</b>\n"
        "  В меню поддержки выбери «Мои обращения».\n\n"
        "• <b>Как продолжить диалог?</b>\n"
        "  Если есть открытый тикет, при входе в поддержку появится предложение продолжить."
    )
    kb = InlineKeyboardBuilder()
    kb.button(text="◀️ Назад", callback_data="support_entry")
    await replace_card(callback.message, "help", text, reply_markup=kb.as_markup(), parse_mode="HTML")
    await callback.answer()


@router.callback_query(F.data == "ticket_new")
async def ticket_new_from_menu(callback: CallbackQuery, state: FSMContext):
    await state.set_state(TicketStates.waiting_for_subject)
    await replace_card(
        callback.message, "help",
        "📝 Напиши тему обращения или отправь /skip, чтобы пропустить этот шаг."
    )
    await callback.answer()


@router.message(TicketStates.waiting_for_subject)
async def ticket_subject_received(message: Message, state: FSMContext):
    if not message.text:
        return await card(message,"help","Пришли тему текстом или нажми /skip.")
    subject = message.text.strip() if message.text != "/skip" else None
    await state.update_data(subject=subject)
    await state.set_state(TicketStates.waiting_for_first_message)
    await card(message, "help",
        "✏️ Теперь опиши, что произошло. Администратор ответит в этом чате."
    )


@router.message(TicketStates.waiting_for_first_message)
async def ticket_first_message(message: Message, state: FSMContext):
    user_id = message.from_user.id
    data = await state.get_data()
    subject = data.get('subject')
    first_msg = message.text
    if not first_msg:
        return await card(message,"help","Сначала опиши проблему текстом.")
    ticket_id = await ticket_service.create_ticket(user_id, subject)
    await ticket_service.add_message(ticket_id, user_id, False, first_msg)
    await state.set_state(TicketStates.in_dialog)
    await state.update_data(active_ticket_id=ticket_id)
    await card(message, "help",
        f"✅ Ваше обращение #{ticket_id} создано. Теперь можешь писать сообщения, "
        f"они будут отправляться в этот тикет.\n"
        f"Для выхода из диалога используй /cancel или кнопку «❌ Завершить диалог».",
        reply_markup=InlineKeyboardBuilder().button(
            text="❌ Завершить диалог",
            callback_data=f"ticket_exit_dialog_{ticket_id}"
        ).as_markup()
    )
    admin_text = (
        f"🆕 <b>Новое обращение #{ticket_id}</b>\n"
        f"Пользователь: @{escape_html(message.from_user.username or 'N/A')} (ID: {user_id})\n"
        f"Тема: {escape_html(subject) if subject else 'Без темы'}\n\n"
        f"{escape_html(first_msg)}"
    )
    kb = InlineKeyboardBuilder()
    kb.button(text="📝 Ответить", callback_data=f"admin_ticket_view_{ticket_id}")
    await notify_admins(message.bot, admin_text, reply_markup=kb.as_markup())


@router.callback_query(F.data == "ticket_list")
async def ticket_list(callback: CallbackQuery):
    user_id = callback.from_user.id
    tickets = await ticket_service.get_user_tickets(user_id)
    if not tickets:
        await replace_card(
            callback.message, "help",
            "📭 Пока нет обращений.\n\nХочешь создать новое?",
            reply_markup=InlineKeyboardBuilder().button(
                text="➕ Создать тикет", callback_data="ticket_new"
            ).as_markup()
        )
        await callback.answer()
        return
    text = "📋 <b>Мои обращения в поддержку:</b>\n\n"
    kb = tickets_list_keyboard(tickets)
    await replace_card(callback.message, "help", text, reply_markup=kb, parse_mode="HTML")
    await callback.answer()


@router.callback_query(F.data.startswith("ticket_view_"))
async def ticket_view_callback(callback: CallbackQuery, state: FSMContext):
    ticket_id = int(callback.data.split("_")[2])
    await show_ticket(callback.message, ticket_id, state, user_id=callback.from_user.id, edit=True)
    await callback.answer()


async def show_ticket(message: Message, ticket_id: int, state: FSMContext, *, user_id: int, edit: bool = False):
    ticket = await ticket_service.get_ticket(ticket_id)
    if message.chat.type != "private" or not ticket or ticket.user_id != user_id:
        await card(message, "help", "❌ Тикет не найден или доступ запрещён.")
        return
    if ticket.status == 'open':
        await state.set_state(TicketStates.in_dialog)
        await state.update_data(active_ticket_id=ticket_id)
        in_dialog = True
    else:
        in_dialog = False
    messages = await ticket_service.get_messages(ticket_id)
    text = f"📄 <b>Тикет #{ticket_id}</b> ({'🟢 открыт' if ticket.status == 'open' else '🔴 закрыт'})\n\n"
    if ticket.subject:
        text += f"<b>Тема:</b> {escape_html(ticket.subject)}\n\n"
    for msg in messages:
        sender = "👤 Вы" if not msg.is_admin else "🛡️ Админ"
        time_str = msg.created_at[:16] if msg.created_at else ""
        file_info = " 📎 (файл)" if msg.file_path else ""
        text += f"<b>{sender}</b> [{time_str}]:{file_info}\n{escape_html(msg.message)}\n\n"
    if edit:
        await replace_card(
            message, "help", text,
            reply_markup=ticket_user_keyboard(ticket_id, in_dialog) if ticket.status == 'open' else None,
            parse_mode="HTML"
        )
    else:
        await card(message, "help",
            text,
            reply_markup=ticket_user_keyboard(ticket_id, in_dialog) if ticket.status == 'open' else None,
            parse_mode="HTML"
        )


@router.callback_query(F.data.startswith("ticket_reply_"))
async def ticket_reply_start(callback: CallbackQuery, state: FSMContext):
    ticket_id = int(callback.data.split("_")[2])
    user_id = callback.from_user.id
    ticket = await ticket_service.get_ticket(ticket_id)
    if not ticket or ticket.user_id != user_id:
        await callback.answer("❌ Доступ запрещён", show_alert=True)
        return
    if ticket.status != 'open':
        await callback.answer("❌ Тикет уже закрыт", show_alert=True)
        return
    await state.set_state(TicketStates.in_dialog)
    await state.update_data(active_ticket_id=ticket_id)
    await replace_card(
        callback.message, "help",
        f"💬 Открыт диалог по обращению №{ticket_id}. Все твои сообщения попадут сюда.\n"
        "Для выхода используй /cancel или кнопку ниже.",
        reply_markup=InlineKeyboardBuilder().button(
            text="❌ Завершить диалог",
            callback_data=f"ticket_exit_dialog_{ticket_id}"
        ).as_markup()
    )
    await callback.answer()


@router.callback_query(F.data.startswith("ticket_exit_dialog_"))
async def ticket_exit_dialog(callback: CallbackQuery, state: FSMContext):
    ticket_id = int(callback.data.split("_")[3])
    await state.clear()
    await replace_card(
        callback.message, "help",
        f"✅ Завершён диалог по тикету #{ticket_id}. Чтобы продолжить общение, открой тикет.",
        reply_markup=InlineKeyboardBuilder().button(
            text="📄 К тикету", callback_data=f"ticket_view_{ticket_id}"
        ).as_markup()
    )
    await callback.answer()


@router.message(TicketStates.in_dialog)
async def handle_dialog_message(message: Message, state: FSMContext, bot: Bot):
    user_id = message.from_user.id
    data = await state.get_data()
    ticket_id = data.get('active_ticket_id')
    if not ticket_id:
        await state.clear()
        await card(message, "help", "❌ Ошибка: не найден активный тикет. Попробуйте начать заново.")
        return
    ticket = await ticket_service.get_ticket(ticket_id)
    if not ticket or ticket.user_id != user_id or ticket.status != 'open':
        await state.clear()
        await card(message, "help", "❌ Тикет уже закрыт. Создай новое обращение, если нужно.")
        return

    file_path = None
    content = ""
    if message.document:
        document = message.document
        if (document.file_size or 0) > 10 * 1024 * 1024:
            return await card(message,"help","Максимальный размер файла 10 МБ.")
        file = await bot.get_file(document.file_id)
        tickets_dir = _TICKETS_DIR
        os.makedirs(tickets_dir, exist_ok=True)
        file_path = os.path.join(
            tickets_dir,
            f"ticket_{ticket_id}_{secrets.token_hex(16)}.bin"
        )
        await bot.download_file(file.file_path, file_path)
        content = f"📎 Отправлен файл: {document.file_name}"
        logger.info(f"Файл сохранён: {file_path}")
    elif message.photo:
        photo = message.photo[-1]
        file = await bot.get_file(photo.file_id)
        tickets_dir = _TICKETS_DIR
        os.makedirs(tickets_dir, exist_ok=True)
        file_path = os.path.join(tickets_dir, f"ticket_{ticket_id}_{secrets.token_hex(16)}.jpg")
        await bot.download_file(file.file_path, file_path)
        content = "📎 Отправлен скриншот"
        logger.info(f"Фото сохранено: {file_path}")
    elif message.text:
        content = message.text
    else:
        await card(message, "help", "❌ Пожалуйста, отправь текст, документ (PDF) или изображение.")
        return

    await ticket_service.add_message(ticket_id, user_id, False, content, file_path)

    admin_text = (
        f"📨 <b>Новый ответ пользователя в тикете #{ticket_id}</b>\n\n"
        f"{escape_html(content)}"
    )
    if file_path:
        admin_text += "\n\n📎 <i>Файл прикреплён ниже.</i>"

    for admin_id in config.ADMIN_IDS:
        try:
            if file_path:
                input_file = FSInputFile(file_path)
                if message.document:
                    await bot.send_document(admin_id, input_file, caption=admin_text, parse_mode="HTML")
                elif message.photo:
                    await bot.send_photo(admin_id, input_file, caption=admin_text, parse_mode="HTML")
            else:
                await bot.send_message(admin_id, admin_text, parse_mode="HTML")
        except Exception as e:
            logger.error(f"Не удалось уведомить админа {admin_id}: {e}")

    await card(message, "help", "✅ Сообщение отправлено в тикет.", reply_markup=ticket_user_keyboard(ticket_id, True))


@router.callback_query(F.data.startswith("ticket_close_"))
async def ticket_close(callback: CallbackQuery, state: FSMContext):
    ticket_id = int(callback.data.split("_")[2])
    user_id = callback.from_user.id
    ticket = await ticket_service.get_ticket(ticket_id)
    if not ticket or ticket.user_id != user_id:
        await callback.answer("❌ Доступ запрещён", show_alert=True)
        return
    if ticket.status != 'open':
        await callback.answer("❌ Тикет уже закрыт", show_alert=True)
        return
    await ticket_service.close_ticket(ticket_id, user_id)
    await state.clear()
    await callback.answer("✅ Тикет закрыт.")
    await show_ticket(callback.message, ticket_id, state, user_id=callback.from_user.id, edit=True)


@router.callback_query(F.data.startswith("ticket_page_"))
async def ticket_page(callback: CallbackQuery):
    page = int(callback.data.split("_")[2])
    user_id = callback.from_user.id
    tickets = await ticket_service.get_user_tickets(user_id)
    text = "📋 <b>Мои обращения в поддержку:</b>\n\n"
    kb = tickets_list_keyboard(tickets, page)
    await replace_card(callback.message, "help", text, reply_markup=kb, parse_mode="HTML")
    await callback.answer()


@router.callback_query(F.data == "ticket_back_main")
async def ticket_back_main(callback: CallbackQuery):
    from .start import show_home

    await show_home(callback.message, callback.from_user.first_name, edit=True)
    await callback.answer()


@router.message(Command("cancel"), StateFilter(TicketStates.in_dialog))
async def cancel_dialog(message: Message, state: FSMContext):
    data = await state.get_data()
    ticket_id = data.get('active_ticket_id')
    await state.clear()
    if ticket_id:
        await card(message, "help",
            f"✅ Завершён диалог по тикету #{ticket_id}. Чтобы продолжить, открой тикет.",
            reply_markup=InlineKeyboardBuilder().button(
                text="📄 К тикету", callback_data=f"ticket_view_{ticket_id}"
            ).as_markup()
        )
    else:
        await card(message, "help", "✅ Диалог завершён.")
