# bot/services/admin_order_service.py
"""Сервис для админ-операций с заявками."""

import logging
from datetime import datetime
from typing import Optional, Dict, Any, Tuple

from aiogram import Bot
from aiogram.exceptions import TelegramForbiddenError, TelegramBadRequest

from bot.services.db import Database
from bot.services.crypto_wallets import CryptoWalletManager
from bot.services.coupon_service import coupon_service
from bot.services.partner_service import partner_service
from bot.services.procurement import needs_procurement, publish_procurement_progress
from bot.utils.tx_validator import validate_tx_hash

logger = logging.getLogger(__name__)


class AdminOrderService:
    """Содержит бизнес-логику для подтверждения, отклонения заявок администратором."""

    def __init__(self, db: Database, wallet_manager: CryptoWalletManager):
        self.db = db
        self.wallet_manager = wallet_manager

    def _get_tx_url(self, crypto_type: str, tx_hash: str) -> str:
        """Возвращает ссылку на транзакцию в блок-эксплорере."""
        crypto = crypto_type.upper()
        if crypto == 'BTC':
            return f"https://blockstream.info/tx/{tx_hash}"
        elif crypto == 'LTC':
            return f"https://blockchair.com/litecoin/transaction/{tx_hash}"
        return f"https://blockchair.com/search?q={tx_hash}"

    async def _notify_user_about_completion(self, bot: Bot, order, tx_hash: str):
        """Отправляет клиенту сообщение о завершении заявки с хешем и ссылкой."""
        try:
            if await publish_procurement_progress(self.db, bot, order.id):
                return
        except Exception:
            logger.exception("Не удалось закрыть карточку закупки заявки %s", order.id)
        if not tx_hash or tx_hash == 'N/A':
            logger.warning(f"Не удалось отправить уведомление клиенту: tx_hash отсутствует для заявки #{order.id}")
            return

        tx_url = self._get_tx_url(order.crypto_type, tx_hash)
        text = (
            f"✅ Заявка #{order.id} выполнена!\n\n"
            f"Сумма: {order.amount_crypto:.8f} {order.crypto_type}\n"
            f"Хеш транзакции: `{tx_hash}`\n"
            f"[Посмотреть в блок-эксплорере]({tx_url})"
        )

        try:
            await bot.send_message(
                chat_id=order.user_id,
                text=text,
                parse_mode="Markdown",
                disable_web_page_preview=False
            )
            logger.info(f"Уведомление о завершении заявки #{order.id} отправлено пользователю {order.user_id}")
        except TelegramForbiddenError:
            logger.warning(
                f"Не удалось отправить уведомление пользователю {order.user_id} "
                f"по заявке #{order.id}: бот заблокирован пользователем"
            )
        except TelegramBadRequest as e:
            logger.warning(
                f"Не удалось отправить уведомление пользователю {order.user_id} "
                f"по заявке #{order.id}: {e}"
            )
        except Exception as e:
            logger.exception(
                f"Неожиданная ошибка при отправке уведомления пользователю {order.user_id} "
                f"по заявке #{order.id}: {e}"
            )

    async def _run_post_completion_hooks(self, order, admin_id: int) -> None:
        """
        Пост-обработка после завершения заявки.

        Все шаги независимы: падение одного не должно блокировать остальные.
        Инцидент #43 (18.11.2026): AttributeError: 'UnitOfWork' object has no attribute 'partners'
        в partner_service.process_order_reward срывал уведомление клиенту и запрос отзыва.
        """
        try:
            await coupon_service.check_and_give_activity_coupons(order.user_id)
        except Exception:
            logger.exception(
                "[ADMIN %s] coupon_service.check_and_give_activity_coupons "
                "failed for order #%s",
                admin_id, order.id,
            )

        try:
            await partner_service.process_order_reward(order)
        except Exception:
            logger.exception(
                "[ADMIN %s] partner_service.process_order_reward "
                "failed for order #%s — продолжаем",
                admin_id, order.id,
            )

    async def approve_order_auto(
        self,
        order_id: int,
        admin_id: int,
        bot: Bot,
        *, as_operator: bool = False,
    ) -> Dict[str, Any]:
        """
        Подтверждение заявки в автоматическом режиме.
        Комиссия сети фиксированная (из настроек), проверка загрузки сети не выполняется.
        """
        logger.info(f"[ADMIN {admin_id}] Автоматическое подтверждение заявки #{order_id}")
        order = await self.db.get_order(order_id)
        if not order:
            logger.warning(f"[ADMIN {admin_id}] Заявка #{order_id} не найдена")
            return {'success': False, 'error': 'Заявка не найдена'}

        if order.status != 'paid':
            logger.warning(f"[ADMIN {admin_id}] Заявка #{order_id} имеет статус {order.status}, требуется paid")
            return {'success': False, 'error': f'Заявка не в статусе "оплачена". Текущий статус: {order.status}'}

        authorized_wallet = None
        if as_operator:
            try:
                authorized_wallet = await self.db.ops.operator_check(admin_id, order, claim=True)
            except ValueError as exc:
                return {'success': False, 'error': str(exc)}
        elif not await self.db.orders.update_order_status(order_id, 'processing', expected_status='paid'):
            return {'success': False, 'error': 'Заявка уже обрабатывается или была изменена'}

        logger.debug(f"[ADMIN {admin_id}] Заявка #{order_id} заблокирована (статус processing)")

        wallets = await self.db.get_all_wallets(crypto_type=order.crypto_type, include_inactive=False)
        if not wallets:
            logger.warning(f"[ADMIN {admin_id}] Нет активных кошельков {order.crypto_type} для заявки #{order_id}")
            await self.db.ops.cancel_before_broadcast(order_id, 'Нет кошельков, блокировка снята')
            return {'success': False, 'error': f'Нет активных кошельков {order.crypto_type}'}

        fee_sat = round((order.network_fee_crypto or 0) * 100_000_000)
        if not fee_sat:
            fee_sat = await self.wallet_manager.get_fixed_fee_sat(order.crypto_type)
        fee_estimate = fee_sat / 1e8
        required_amount = order.amount_crypto + fee_estimate
        logger.debug(f"Необходимая сумма с учётом комиссии ({fee_estimate} {order.crypto_type}): {required_amount} {order.crypto_type}")

        payout_wallet_id = order.reserve_wallet_id
        if needs_procurement(order):
            progress = await self.db.procurements.get(order_id)
            if progress:
                payout_wallet_id = progress["draft"].get("wallet_id")
        if authorized_wallet is not None:
            payout_wallet_id = authorized_wallet
        selected_wallet = None
        units = round(order.amount_crypto * 100_000_000) + fee_sat
        for wallet in wallets:
            if payout_wallet_id is not None and wallet.id != payout_wallet_id:
                continue
            balance_result = await self.wallet_manager.update_balance(wallet.id, force=True)
            if not balance_result['success']:
                logger.warning(f"Не удалось обновить баланс кошелька {wallet.id}: {balance_result.get('error')}")
                continue
            balance = balance_result['balance']
            if balance >= required_amount and await self.db.orders.claim_payout_wallet(order_id, wallet.id, units):
                selected_wallet = wallet
                logger.info(f"Выбран кошелёк {wallet.address} с балансом {balance} {order.crypto_type}")
                break

        if not selected_wallet:
            logger.warning(f"[ADMIN {admin_id}] Недостаточно средств для заявки #{order_id}")
            await self.db.ops.cancel_before_broadcast(order_id, 'Недостаточно средств, блокировка снята')
            return {
                'success': False,
                'error': f'Нет кошельков с достаточным балансом. Требуется {required_amount:.8f} {order.crypto_type}'
            }

        try:
            if as_operator:
                await self.db.ops.operator_check(admin_id, order, final=True)
            if await self.db.get_setting("ops_stop", "0") == "1":
                raise ValueError("Отправка остановлена владельцем.")
        except ValueError as exc:
            await self.db.ops.cancel_before_broadcast(order_id, str(exc))
            return {"success": False, "error": str(exc)}
        tx_result = await self.wallet_manager.send_transaction_real(
            order_id=order_id,
            crypto_type=order.crypto_type,
            to_address=order.crypto_address,
            amount=order.amount_crypto,
            wallet=selected_wallet,
            fee_sat=fee_sat,
            confirmed_only=order.fulfillment_mode == 'express' or payout_wallet_id is not None,
        )
        if not tx_result['success']:
            logger.error("Не удалось подтвердить отправку по заявке #%s: %s", order_id, tx_result.get('error'))
            return {'success': False, 'error': 'Заявка оставлена в обработке. Сверьте выплату с блокчейном.'}

        tx_hash = tx_result.get('tx_hash') or ''
        ok, error = validate_tx_hash(order.crypto_type, tx_hash)
        if not ok:
            logger.error("Некорректный хеш выплаты по заявке #%s: %s", order_id, error)
            return {'success': False, 'error': 'Заявка оставлена в обработке. Сверьте выплату с блокчейном.'}

        tx_hash = tx_hash.strip()
        logger.info("Транзакция по заявке #%s отправлена, tx_hash=%s", order_id, tx_hash)
        completed = await self.db.orders.complete_with_finance(
            order, tx_hash, admin_id, f"Подтверждено админом {admin_id}. TX: {tx_hash}"
        )
        if not completed:
            return {'success': False, 'error': 'Не удалось завершить заявку. Сверьте выплату с блокчейном.'}

        logger.info(f"[ADMIN {admin_id}] Заявка #{order_id} завершена, финансовые записи созданы")

        # 🔔 Уведомление клиенту с хешем и ссылкой — до пост-обработки.
        await self._notify_user_about_completion(bot, order, tx_hash)

        # 🎁 Пост-обработка: купоны и партнёрское вознаграждение (каждый шаг в try/except).
        await self._run_post_completion_hooks(order, admin_id)

        return {
            'success': True,
            'tx_hash': tx_hash,
            'order': order
        }

    async def approve_order_manual(self, order_id: int, admin_id: int) -> bool:
        logger.info(f"[ADMIN {admin_id}] Ручное подтверждение заявки #{order_id}")
        order = await self.db.get_order(order_id)
        if not order:
            logger.warning(f"[ADMIN {admin_id}] Заявка #{order_id} не найдена")
            return False
        if order.status != 'paid':
            logger.warning(
                f"[ADMIN {admin_id}] Заявка #{order_id} в статусе '{order.status}', "
                f"перевод в processing невозможен"
            )
            return False

        ok = await self.db.orders.update_order_status(
            order_id,
            'processing',
            expected_status='paid'
        )
        if not ok:
            logger.warning(
                f"[ADMIN {admin_id}] Не удалось перевести заявку #{order_id} в processing "
                f"(статус не изменился)"
            )
            return False

        logger.info(f"[ADMIN {admin_id}] Заявка #{order_id} переведена в processing")
        return True

    async def complete_order_with_tx_hash(
        self,
        order_id: int,
        tx_hash: str,
        admin_id: int,
        bot: Bot
    ) -> Tuple[bool, str]:
        logger.info(f"[ADMIN {admin_id}] Завершение заявки #{order_id} с хешем {tx_hash}")
        order = await self.db.get_order(order_id)
        if not order:
            logger.warning(f"[ADMIN {admin_id}] Заявка #{order_id} не найдена")
            return False, "Заявка не найдена"
        if order.status != 'processing':
            return False, "Заявка должна быть в обработке"

        ok, error = validate_tx_hash(order.crypto_type, tx_hash)
        if not ok:
            return False, error

        tx_hash = tx_hash.strip()
        completed = await self.db.orders.complete_with_finance(
            order, tx_hash, admin_id, f"Хеш введён админом {admin_id}"
        )
        if not completed:
            return False, "Статус или хеш заявки изменился"

        logger.info(f"[ADMIN {admin_id}] Заявка #{order_id} завершена, финансовые записи созданы")

        await self._notify_user_about_completion(bot, order, tx_hash)
        await self._run_post_completion_hooks(order, admin_id)

        return True, ""

    async def reject_order(self, order_id: int, admin_id: int) -> bool:
        logger.info(f"[ADMIN {admin_id}] Отклонение заявки #{order_id}")
        order = await self.db.get_order(order_id)
        if not order or order.status not in {'pending', 'paid'}:
            return False
        return await self.db.orders.update_order_status(
            order_id, 'cancelled', f'Отклонено админом {admin_id}', admin_id,
            expected_status=order.status,
        )

    async def request_receipt(self, order_id: int, user_id: int) -> bool:
        logger.debug(f"Запрос чека для заявки #{order_id}")
        order = await self.db.get_order(order_id)
        if not order:
            return False
        return True

    async def send_payment_details(
        self,
        order_id: int,
        details: str,
        user_id: int
    ) -> bool:
        logger.info(f"Сохранение платёжных реквизитов для заявки #{order_id}")
        await self.db.set_order_manual_payment_details(order_id, details)
        return True