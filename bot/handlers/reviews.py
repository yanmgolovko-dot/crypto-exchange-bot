# bot/handlers/reviews.py
"""Обработчики для отзывов: публичный просмотр и создание после заявки."""

import logging
from aiogram import Router, F
from aiogram.types import Message, CallbackQuery
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.utils.keyboard import InlineKeyboardBuilder

from bot.utils.cards import card, replace_card
from bot.services.db import db
from bot.services.review_service import review_service
from bot.utils.helpers import escape_html

logger = logging.getLogger(__name__)
router = Router()


class ReviewStates(StatesGroup):
    waiting_for_rating = State()      # ожидание оценки (1-5)
    waiting_for_comment = State()      # ожидание комментария (опционально)


# ========== ПУБЛИЧНЫЙ РАЗДЕЛ ОТЗЫВОВ ==========
@router.message(F.text == "📝 Отзывы")
async def reviews_public(message: Message):
    user_id = message.from_user.id
    logger.info(f"[{user_id}] Запрос публичных отзывов")

    try:
        reviews = await review_service.get_approved_reviews(limit=10)
        if not reviews:
            text = "📝 Пока нет ни одного отзыва. Здесь появятся отзывы после проверки."
        else:
            text = "📝 <b>Отзывы наших клиентов</b>\n\n"
            for rev in reviews:
                # Определяем отображаемое имя
                if rev.username:
                    display_name = rev.username
                elif rev.user_id:
                    user = await db.get_user(rev.user_id)
                    if user and user.username:
                        display_name = f"@{user.username}"
                    elif user and user.first_name:
                        display_name = user.first_name
                    else:
                        display_name = f"ID {rev.user_id}"
                else:
                    display_name = "Аноним"

                # Определяем количество сделок
                if getattr(rev, 'fake_exchanges', None) is not None:
                    exchanges = rev.fake_exchanges
                elif rev.user_id:
                    try:
                        stats = await db.get_user_stats(rev.user_id)
                        exchanges = stats.get('total_orders', 0)
                    except Exception:
                        exchanges = 0
                else:
                    exchanges = 0

                rating_stars = "⭐" * rev.rating + "☆" * (5 - rev.rating)

                text += f"<b>{escape_html(display_name)}</b>  {rating_stars}  (<i>{exchanges} обменов</i>)\n"
                text += f"{escape_html(rev.comment) if rev.comment else '<i>Без комментария</i>'}\n"
                if rev.admin_reply:
                    text += f"<i>Ответ администратора: {escape_html(rev.admin_reply)}</i>\n"
                date_str = str(rev.created_at)[:10] if rev.created_at else ""
                text += f"—— {date_str}\n\n"

        kb = InlineKeyboardBuilder()
        kb.button(text="🔙 Главное меню", callback_data="reviews_back_main")
        await card(message, "reviews", text, reply_markup=kb.as_markup(), parse_mode="HTML")
        
    except Exception as e:
        logger.error(f"Ошибка при загрузке отзывов: {e}", exc_info=True)
        await card(message,"reviews","❌ Произошла ошибка при загрузке отзывов. Попробуй позже.")


@router.callback_query(F.data == "reviews_back_main")
async def reviews_back_main(callback: CallbackQuery):
    from .start import show_home

    await show_home(callback.message, callback.from_user.first_name, edit=True)
    await callback.answer()


@router.callback_query(F.data == "quote_verified_reviews")
async def quote_verified_reviews(callback: CallbackQuery):
    await callback.answer()
    reviews = await db.reviews.get_verified_reviews(limit=3)
    lines = ["<b>Отзывы по завершённым обменам</b>"]
    for review in reviews:
        comment = escape_html((review.comment or "").strip()[:450])
        lines.append(f"{'⭐' * review.rating} · {review.created_at[:10]}\n{comment}" if comment else
                     f"{'⭐' * review.rating} · {review.created_at[:10]}")
    if not reviews:
        lines.append("Пока нет опубликованных отзывов по завершённым заявкам.")
    await replace_card(callback.message, "reviews", "\n\n".join(lines),
                       reply_markup=InlineKeyboardBuilder().button(text="‹ К расчёту", callback_data="edit:quote").as_markup())


# ========== ПРЕДЛОЖЕНИЕ ОСТАВИТЬ ОТЗЫВ ПОСЛЕ ЗАЯВКИ ==========
@router.callback_query(F.data.regexp(r"^review_rate_[1-9][0-9]*_[1-5]$"))
async def review_rate_callback(callback: CallbackQuery, state: FSMContext):
    parts = callback.data.split("_")
    order_id = int(parts[2])
    rating = int(parts[3])
    order = await db.get_order(order_id)
    if not order or order.user_id != callback.from_user.id or order.status != "completed":
        return await callback.answer("Можно оценить только свой завершённый обмен.", show_alert=True)
    if any(r.order_id == order_id for r in await review_service.get_user_reviews(callback.from_user.id)):
        return await callback.answer("Отзыв уже принят.")

    await state.update_data(review_order_id=order_id, review_rating=rating)
    await state.set_state(ReviewStates.waiting_for_comment)

    await replace_card(
        callback.message, "reviews",
        f"Твоя оценка · {rating} ⭐. Напиши пару слов об обмене или отправь /skip."
    )
    await callback.answer()


@router.message(ReviewStates.waiting_for_comment)
async def review_comment_received(message: Message, state: FSMContext):
    data = await state.get_data()
    order_id = data.get('review_order_id')
    rating = data.get('review_rating')
    comment = None if message.text == "/skip" else message.text

    user_id = message.from_user.id

    try:
        review_id = await review_service.create_review(user_id, order_id, rating, comment)
        await card(message, "reviews",
            "✅ Спасибо за отзыв! Он будет опубликован после проверки администратором."
        )
        logger.info(f"Отзыв #{review_id} создан пользователем {user_id}")
    except Exception as e:
        logger.error(f"Ошибка при создании отзыва: {e}")
        await card(message,"reviews","❌ Произошла ошибка при сохранении отзыва. Попробуй позже.")

    await state.clear()
