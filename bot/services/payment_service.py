# bot/services/payment_service.py
"""Сервис для работы с оплатой и чеками."""

import os
import html
import logging
from typing import Optional, Dict, Any

from aiogram import Bot
from aiogram.utils.keyboard import InlineKeyboardBuilder

from bot.services.db import Database
from bot.keyboards import receipt_keyboard

logger = logging.getLogger(__name__)


class PaymentService:
    """
    Сервис для обработки платежей:
    - сохранение чеков
    - уведомление администраторов о новых чеках
    - получение банковских реквизитов
    - отправка реквизитов пользователю (ручной режим)
    - отправка напоминаний об оплате
    """

    def __init__(self, db: Database):
        self.db = db

    async def save_receipt(self, order_id: int, file_path: str) -> bool:
        """Сохраняет чек и переводит ожидающую заявку в paid одним запросом."""
        return await self.db.orders.accept_bank_receipt(order_id, file_path)

    async def get_bank_details_for_order(self, payment_mode: str, payment_source: str) -> Dict[str, Any]:
        """
        Возвращает реквизиты для оплаты в зависимости от режима и источника.
        :param payment_mode: 'auto' или 'manual' (глобальный режим оплаты)
        :param payment_source: 'auto' или 'manual' (источник реквизитов в ручном режиме)
        :return: словарь с ключами 'success', 'auto' и данными реквизитов или сообщением об ошибке
        """
        logger.debug(f"Получение реквизитов: payment_mode={payment_mode}, payment_source={payment_source}")
        if payment_mode == 'auto' or (payment_mode == 'manual' and payment_source == 'auto'):
            details = await self.db.get_bank_details()
            if not details:
                logger.warning("Нет доступных реквизитов в БД")
                return {'success': False, 'error': 'Нет доступных реквизитов'}
            logger.debug(f"Найдены реквизиты: банк {details.bank_name}, карта {details.card_number[:4]}...")
            return {
                'success': True,
                'auto': True,
                'bank_name': details.bank_name,
                'card_number': details.card_number,
                'holder_name': details.holder_name
            }
        else:
            logger.debug("Ручной режим с вводом реквизитов администратором")
            return {
                'success': True,
                'auto': False,
                'message': 'Ожидайте, администратор отправит реквизиты.'
            }

    async def process_manual_payment_details(
        self,
        order_id: int,
        details: str,
        user_id: int,
        username: Optional[str],
        bot: Bot
    ) -> bool:
        """
        Отправляет введённые администратором реквизиты пользователю.
        :param order_id: ID заявки
        :param details: текст реквизитов
        :param user_id: ID пользователя
        :param username: username пользователя (для логов)
        :param bot: объект бота
        :return: True, если сообщение отправлено успешно
        """
        logger.info(f"Отправка введённых реквизитов пользователю {user_id} по заявке #{order_id}")
        if not await self.db.orders.claim_manual_details(order_id, details):
            return False
        return await self.deliver_saved_details(bot, order_id, details, user_id)

    async def deliver_saved_details(self, bot: Bot, order_id: int, details: str, user_id: int) -> bool:

        try:
            await bot.send_message(
                user_id,
                f"💳 <b>Реквизиты для оплаты заявки #{order_id}</b>\n\n"
                f"{html.escape(details)}\n\n"
                f"После оплаты нажмите кнопку ниже, чтобы прикрепить чек.",
                reply_markup=receipt_keyboard(order_id),
                parse_mode="HTML"
            )
            logger.info(f"Реквизиты успешно отправлены пользователю {user_id}")
            return True
        except Exception as e:
            logger.error(f"Ошибка отправки реквизитов пользователю {user_id}: {e}")
            return False

    async def send_payment_reminder(self, bot: Bot, order, user_id: int) -> bool:
        """
        Отправляет пользователю напоминание об оплате с деталями заявки и кнопкой для загрузки чека.
        :param bot: объект бота
        :param order: объект заявки (Order)
        :param user_id: ID пользователя
        :return: True, если сообщение отправлено успешно
        """
        logger.info(f"Отправка напоминания об оплате пользователю {user_id} по заявке #{order.id}")
        try:
            safe_address = order.crypto_address
            text = (
                f"⏰ <b>Напоминание об оплате</b>\n\n"
                f"📋 <b>Заявка #{order.id}</b>\n"
                f"Криптовалюта: {order.crypto_type}\n"
                f"Сумма к оплате: {order.amount_rub:,.0f} ₽\n"
                f"Вы получите: {order.amount_crypto:.8f} {order.crypto_type}\n"
                f"Кошелёк: <code>{safe_address}</code>\n\n"
                f"Вы создали заявку, но ещё не оплатили её.\n"
                f"Пожалуйста, выполните перевод и загрузите чек, чтобы получить криптовалюту.\n\n"
                f"Если у вас возникли вопросы, обратитесь в поддержку."
            )
            await bot.send_message(
                user_id,
                text,
                reply_markup=receipt_keyboard(order.id),
                parse_mode="HTML"
            )
            logger.info(f"Напоминание отправлено пользователю {user_id}")
            return True
        except Exception as e:
            logger.error(f"Ошибка отправки напоминания пользователю {user_id}: {e}")
            return False