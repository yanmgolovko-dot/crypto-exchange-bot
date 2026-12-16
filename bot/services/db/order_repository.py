# bot/services/db/order_repository.py
"""Репозиторий для работы с заявками."""

import logging
from datetime import datetime
from typing import Optional, List, Dict, Any, Tuple
from dataclasses import dataclass

from .base import BaseRepository, db_retry
from bot.utils.tx_validator import validate_tx_hash
import aiosqlite

logger = logging.getLogger(__name__)


@dataclass
class Order:
    id: int
    user_id: int
    username: Optional[str]
    crypto_type: str
    amount_rub: float
    amount_crypto: float
    rate: float
    fee_percent: float
    status: str
    bank_receipt: Optional[str]
    crypto_address: str
    created_at: str
    paid_at: Optional[str]
    completed_at: Optional[str]
    admin_comment: Optional[str]
    promo_code: Optional[str]
    discount_percent: float
    admin_checked_by: Optional[int]
    admin_checked_at: Optional[str]
    manual_payment_details: Optional[str] = None
    tx_hash: Optional[str] = None
    reminder_count: int = 0
    last_reminder_at: Optional[str] = None
    coupon_id: Optional[int] = None
    public_order_number: Optional[int] = None
    order_type: Optional[str] = 'shop'
    network: Optional[str] = None
    user_payment_details: Optional[str] = None
    commission_rub: float = 0.0
    network_fee_rub: float = 0.0
    network_fee_crypto: float = 0.0

    fulfillment_mode: str = "standard"
    reserve_wallet_id: Optional[int] = None
    reserve_units: int = 0
    reserve_until: Optional[str] = None
    speed_surcharge_rub: int = 0
    payout_wallet_id: Optional[int] = None


class AlreadySubmitted(ValueError):
    """The original transaction has committed. Do not repeat its side effects."""
    def __init__(self, order_id):
        self.order_id = order_id
        super().__init__("Заявка уже создана")


class DiscountUnavailable(ValueError):
    """The discount changed after the customer reviewed the quote."""


class ShopUnavailable(ValueError):
    pass


class ReserveUnavailable(ValueError):
    pass


_FREE_BALANCE = """
CAST(ROUND(w.balance * 100000000) AS INTEGER) - COALESCE((
    SELECT SUM(o.reserve_units) FROM exchange_orders AS o
    WHERE o.reserve_wallet_id = w.id AND o.id != ?
      AND o.status IN ('pending', 'paid', 'processing')
), 0)
"""


_TX_HASH_ALLOWED_STATUSES = {"processing", "pending"}


class OrderRepository(BaseRepository):
    """
    Репозиторий для работы с таблицей exchange_orders.
    """

    async def _reserve_candidate(self, coin: str, units: int, minimum_left: int) -> Optional[int]:
        cursor = await self.conn.execute(
            f"""
            SELECT w.id FROM exchange_wallets AS w
            WHERE w.crypto_type = ? AND w.is_active = 1
              AND w.confirmed_reserve_at >= DATETIME('now', '-2 minutes')
              AND w.confirmed_reserve_units >= ?
              AND NOT EXISTS (
                  SELECT 1 FROM exchange_orders AS o
                  WHERE (o.payout_wallet_id = w.id AND o.status = 'processing')
                     OR (o.reserve_wallet_id = w.id AND o.status IN ('pending', 'paid', 'processing'))
              )
            ORDER BY w.is_default DESC, w.id LIMIT 1
            """, (coin, units + minimum_left),
        )
        row = await cursor.fetchone()
        return row[0] if row else None

    async def has_express_reserve(self, coin: str, units: int, minimum_left: int) -> bool:
        async with self.lock:
            return await self._reserve_candidate(coin, units, minimum_left) is not None

    @db_retry()
    async def claim_payout_wallet(self, order_id: int, wallet_id: int, units: int) -> bool:
        async with self.lock:
            cursor = await self.conn.execute(
                f"""
                UPDATE exchange_orders SET payout_wallet_id = ?
                WHERE id = ? AND status = 'processing' AND payout_wallet_id IS NULL
                  AND NOT EXISTS (SELECT 1 FROM system_settings WHERE key='ops_stop' AND value='1')
                  AND (reserve_wallet_id IS NULL OR reserve_wallet_id = ?)
                  AND EXISTS (
                      SELECT 1 FROM exchange_wallets AS w WHERE w.id = ?
                        AND w.is_active = 1 AND w.crypto_type = exchange_orders.crypto_type
                        AND w.last_balance_check >= DATETIME('now', '-2 minutes')
                        AND ({_FREE_BALANCE}) >= ?
                        AND NOT EXISTS (
                            SELECT 1 FROM exchange_orders AS o
                            WHERE (o.payout_wallet_id = w.id AND o.status = 'processing')
                               OR (o.id != exchange_orders.id AND o.reserve_wallet_id = w.id
                                   AND o.status IN ('pending', 'paid', 'processing'))
                        )
                  )
                """, (wallet_id, order_id, wallet_id, wallet_id, order_id, units),
            )
            await self.conn.commit()
            return cursor.rowcount == 1

    async def _claim_discount(self, user_id, order_id, coupon_id, promo_code, discount_percent):
        """Called only inside the same locked write transaction as the new order."""
        now = datetime.now().isoformat()
        if coupon_id:
            cursor = await self.conn.execute("""
                UPDATE coupons SET used_count = used_count + 1
                WHERE id = ? AND is_active = 1 AND (owner_id IS NULL OR owner_id = ?)
                  AND (valid_to IS NULL OR valid_to >= ?)
                  AND (max_uses_total IS NULL OR used_count < max_uses_total)
                  AND (max_uses_per_user IS NULL OR max_uses_per_user > (
                    SELECT COUNT(*) FROM coupon_usage WHERE coupon_id = coupons.id AND user_id = ?
                  ))
            """, (coupon_id, user_id, now, user_id))
            if cursor.rowcount != 1:
                raise DiscountUnavailable()
            await self.conn.execute("INSERT INTO coupon_usage (coupon_id,user_id,order_id) VALUES(?,?,?)",
                                    (coupon_id, user_id, order_id))
        elif promo_code:
            row = await (await self.conn.execute("""
                UPDATE promo_codes SET used_count = used_count + 1
                WHERE code = ? AND discount_percent = ? AND is_active = 1
                  AND (owner_id IS NULL OR owner_id = ?) AND valid_to >= ?
                  AND used_count < max_uses AND NOT EXISTS (
                    SELECT 1 FROM promo_usage WHERE promo_id = promo_codes.id AND user_id = ?
                  ) RETURNING id
            """, (promo_code.upper(), discount_percent, user_id, now, user_id))).fetchone()
            if not row:
                raise DiscountUnavailable()
            await self.conn.execute("INSERT INTO promo_usage (promo_id,user_id,order_id) VALUES(?,?,?)",
                                    (row[0], user_id, order_id))

    @db_retry()
    async def create_order(self, user_id: int, username: str, crypto_type: str,
                           amount_rub: float, amount_crypto: float, rate: float,
                           fee_percent: float, crypto_address: str,
                           promo_code: str = None, discount_percent: float = 0,
                           coupon_id: Optional[int] = None,
                           order_type: str = 'shop',
                           network: Optional[str] = None,
                           user_payment_details: Optional[str] = None,
                           commission_rub: float = 0,
                           network_fee_rub: float = 0,
                           network_fee_crypto: float = 0,
                           speed_surcharge_rub: int = 0,
                           reserve_minutes: int = 0,
                           minimum_reserve_units: int = 0,
                           request_id: Optional[str] = None) -> int:
        """
        Создаёт новую заявку со статусом 'pending' и присваивает публичный номер из счётчика.
        """
        logger.debug(
            f"Создание заявки для user_id={user_id}, crypto={crypto_type}, "
            f"сумма={amount_rub}, type={order_type}, "
            f"commission_rub={commission_rub}, network_fee_rub={network_fee_rub}"
        )

        if not coupon_id:
            coupon_id = None

        async with self.lock:
            await self.conn.execute("BEGIN IMMEDIATE")
            try:
                if request_id:
                    prior = await (await self.conn.execute(
                        "SELECT order_id FROM client_submissions WHERE user_id=? AND request_id=?",
                        (user_id, request_id),
                    )).fetchone()
                    if prior:
                        raise AlreadySubmitted(prior[0])
                if order_type in ("shop", None):
                    options = dict(await (await self.conn.execute(
                        "SELECT key,value FROM system_settings WHERE key IN ('ops_mode','ops_night_max','ops_stop')"
                    )).fetchall())
                    if options.get("ops_mode") == "closed" or options.get("ops_stop") == "1":
                        raise ShopUnavailable("Новые покупки временно приостановлены.")
                    if options.get("ops_mode") == "night" and (
                        not reserve_minutes or round(amount_rub*100)>int(options.get("ops_night_max","0"))
                    ):
                        raise ShopUnavailable("В ночном режиме доступны только покупки из резерва в пределах лимита.")
                wallet_id = deadline = None
                reserve_units = 0
                if reserve_minutes:
                    if order_type != "shop" or not 1 <= reserve_minutes <= 120:
                        raise ValueError("Недопустимые параметры резерва")
                    reserve_units = round(amount_crypto * 100_000_000) + round(network_fee_crypto * 100_000_000)
                    wallet_id = await self._reserve_candidate(crypto_type, reserve_units, minimum_reserve_units)
                    if wallet_id is None:
                        raise ReserveUnavailable("Быстрый вариант больше недоступен.")
                    cursor = await self.conn.execute("SELECT DATETIME('now', ?)", (f"+{reserve_minutes} minutes",))
                    deadline = (await cursor.fetchone())[0]
                cursor = await self.conn.execute(
                    "SELECT value FROM system_settings WHERE key = 'next_order_number'"
                )
                row = await cursor.fetchone()
                if row:
                    public_number = int(row[0])
                    logger.info(f"Текущий счётчик next_order_number = {public_number}")
                    await self.conn.execute(
                        "UPDATE system_settings SET value = ? WHERE key = 'next_order_number'",
                        (str(public_number + 1),)
                    )
                    logger.info(f"Счётчик увеличен до {public_number + 1}")
                else:
                    public_number = 1
                    await self.conn.execute(
                        "INSERT INTO system_settings (key, value) VALUES ('next_order_number', ?)",
                        (str(public_number + 1),)
                    )
                    logger.info(f"Счётчик отсутствовал, создан со значением {public_number + 1}")

                cursor = await self.conn.execute("""
                    INSERT INTO exchange_orders
                    (user_id, username, crypto_type, amount_rub, amount_crypto, rate,
                     fee_percent, crypto_address, status, promo_code, discount_percent,
                     reminder_count, coupon_id, public_order_number, order_type, network,
                     user_payment_details, commission_rub, network_fee_rub, network_fee_crypto,
                     fulfillment_mode, reserve_wallet_id, reserve_units, reserve_until, speed_surcharge_rub)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'pending', ?, ?, 0, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    RETURNING id
                """, (user_id, username, crypto_type, amount_rub, amount_crypto,
                      rate, fee_percent, crypto_address, promo_code, discount_percent,
                      coupon_id, public_number, order_type, network, user_payment_details,
                      commission_rub, network_fee_rub, network_fee_crypto,
                      'express' if reserve_minutes else 'standard', wallet_id, reserve_units,
                      deadline, speed_surcharge_rub))
                row = await cursor.fetchone()
                order_id = row[0]
                if request_id:
                    await self._claim_discount(user_id, order_id, coupon_id, promo_code, discount_percent)
                    await self.conn.execute("INSERT INTO client_submissions VALUES(?,?,?)",
                                            (user_id, request_id, order_id))
                await self.conn.commit()
                logger.info(f"Заявка #{order_id} создана в БД, публичный номер: {public_number}, тип: {order_type}")
                return order_id
            except BaseException:
                await self.conn.rollback()
                raise

    @db_retry()
    async def get_order(self, order_id: int) -> Optional[Order]:
        logger.debug(f"Запрос заявки #{order_id}")
        async with self.lock:
            self.conn.row_factory = aiosqlite.Row
            cursor = await self.conn.execute(
                "SELECT * FROM exchange_orders WHERE id = ?", (order_id,)
            )
            row = await cursor.fetchone()
            if row:
                return Order(**dict(row))
            return None

    @db_retry()
    async def get_order_by_public_number(self, number: int) -> Optional[Order]:
        logger.debug(f"Запрос заявки по публичному номеру #{number}")
        async with self.lock:
            self.conn.row_factory = aiosqlite.Row
            cursor = await self.conn.execute(
                "SELECT * FROM exchange_orders WHERE public_order_number = ?", (number,)
            )
            row = await cursor.fetchone()
            if row:
                return Order(**dict(row))
            return None

    @db_retry()
    async def update_order_status(self, order_id: int, status: str,
                                   admin_comment: str = None,
                                   admin_id: int = None,
                                   expected_status: Optional[str] = None) -> bool:
        logger.info(
            "Обновление статуса заявки #%s на '%s' (expected=%s)",
            order_id, status, expected_status,
        )
        async with self.lock:
            where = "id = ?"
            params_tail: tuple = (order_id,)
            if expected_status is not None:
                where += " AND status = ?"
                params_tail = (order_id, expected_status)

            if status == "processing":
                where += " AND NOT EXISTS (SELECT 1 FROM system_settings WHERE key='ops_stop' AND value='1')"
            if status == 'paid':
                cursor = await self.conn.execute(f"""
                    UPDATE exchange_orders 
                    SET status = ?, admin_comment = ?, paid_at = CURRENT_TIMESTAMP
                    WHERE {where}
                """, (status, admin_comment) + params_tail)
            elif status == 'completed':
                cursor = await self.conn.execute(f"""
                    UPDATE exchange_orders 
                    SET status = ?, admin_comment = ?, completed_at = CURRENT_TIMESTAMP,
                        admin_checked_by = ?, admin_checked_at = CURRENT_TIMESTAMP
                    WHERE {where}
                """, (status, admin_comment, admin_id) + params_tail)
            else:
                cursor = await self.conn.execute(f"""
                    UPDATE exchange_orders 
                    SET status = ?, admin_comment = ?
                    WHERE {where}
                """, (status, admin_comment) + params_tail)

            await self.conn.commit()
            updated = cursor.rowcount > 0
            if updated:
                logger.info(f"Статус заявки #{order_id} изменён")
            else:
                logger.warning(
                    "Статус заявки #%s НЕ изменён: ожидался '%s', фактический статус другой",
                    order_id, expected_status,
                )
            return updated

    @db_retry()
    async def complete_with_finance(
        self, order: Order, tx_hash: str, admin_id: int, comment: str
    ) -> bool:
        async with self.lock:
            try:
                cursor = await self.conn.execute(
                    """
                    UPDATE exchange_orders
                    SET status = 'completed', tx_hash = ?, admin_comment = ?,
                        completed_at = CURRENT_TIMESTAMP, admin_checked_by = ?,
                        admin_checked_at = CURRENT_TIMESTAMP
                    WHERE id = ? AND status = 'processing'
                      AND (tx_hash IS NULL OR tx_hash = ?)
                    """,
                    (tx_hash, comment, admin_id, order.id, tx_hash),
                )
                if cursor.rowcount != 1:
                    await self.conn.rollback()
                    return False

                # Re-read the claim for automatic payouts and debit the cache in the same transaction.
                payout = await self.conn.execute(
                    "SELECT payout_wallet_id FROM exchange_orders WHERE id = ?", (order.id,),
                )
                wallet_id = (await payout.fetchone())[0]
                if wallet_id is not None:
                    await self.conn.execute(
                        "UPDATE exchange_wallets SET balance = MAX(0, balance - ?), confirmed_reserve_at = NULL WHERE id = ?",
                        (order.amount_crypto + (order.network_fee_crypto or 0), wallet_id),
                    )

                records = (
                    ('income', 'exchange_fee', order.commission_rub, 'Маржа обменника'),
                    ('expense', 'network_fee_expense', order.network_fee_rub, 'Сетевая комиссия'),
                )
                await self.conn.executemany(
                    """
                    INSERT INTO financial_records
                    (record_type, category, amount, currency, description, order_id, created_by)
                    VALUES (?, ?, ?, 'RUB', ?, ?, ?)
                    """,
                    [
                        (kind, category, amount, f'{description} по заявке #{order.id}', order.id, admin_id)
                        for kind, category, amount, description in records
                        if amount and amount > 0
                    ],
                )
                await self.conn.commit()
                return True
            except BaseException:
                await self.conn.rollback()
                raise

    @db_retry()
    async def update_order_tx_hash_checked(
        self, order_id: int, tx_hash: str, admin_id: int
    ) -> Tuple[bool, str]:
        order = await self.get_order(order_id)
        if order is None:
            return False, f"Заявка #{order_id} не найдена."

        if order.status not in _TX_HASH_ALLOWED_STATUSES:
            return (
                False,
                f"Заявка #{order_id} в статусе '{order.status}'. "
                f"Хеш можно ввести только в статусе: "
                f"{', '.join(sorted(_TX_HASH_ALLOWED_STATUSES))}.",
            )

        ok, err = validate_tx_hash(order.crypto_type, tx_hash)
        if not ok:
            return False, err

        tx_hash = tx_hash.strip()
        async with self.lock:
            await self.conn.execute("""
                UPDATE exchange_orders 
                SET tx_hash = ?, admin_checked_by = ?, admin_checked_at = CURRENT_TIMESTAMP
                WHERE id = ?
            """, (tx_hash, admin_id, order_id))
            await self.conn.commit()
            logger.info(
                "Хеш сохранён для заявки #%s (валюта=%s, admin=%s)",
                order_id, order.crypto_type, admin_id,
            )
            return True, ""

    @db_retry()
    async def update_order_tx_hash(self, order_id: int, tx_hash: str, admin_id: int) -> bool:
        ok, err = await self.update_order_tx_hash_checked(order_id, tx_hash, admin_id)
        if not ok:
            logger.warning(
                "update_order_tx_hash отклонён для #%s: %s", order_id, err
            )
        return ok

    @db_retry()
    async def accept_bank_receipt(self, order_id: int, receipt_path: str) -> bool:
        async with self.lock:
            cursor = await self.conn.execute(
                """
                UPDATE exchange_orders
                SET bank_receipt = ?, status = 'paid', paid_at = CURRENT_TIMESTAMP,
                    admin_comment = NULL
                WHERE id = ? AND status = 'pending'
                  AND (reserve_until IS NULL OR reserve_until >= CURRENT_TIMESTAMP)
                """,
                (receipt_path, order_id),
            )
            await self.conn.commit()
            return cursor.rowcount == 1

    @db_retry()
    async def add_bank_receipt(self, order_id: int, receipt_path: str) -> bool:
        logger.info(f"Добавление чека для заявки #{order_id}: {receipt_path}")
        async with self.lock:
            await self.conn.execute(
                "UPDATE exchange_orders SET bank_receipt = ? WHERE id = ?",
                (receipt_path, order_id)
            )
            await self.conn.commit()
            return True

    async def accept_customer_hash(self, uid, order_id, tx_hash):
        async with self.lock:
            result = await self.conn.execute("""
                UPDATE exchange_orders SET tx_hash=?,status='paid',paid_at=CURRENT_TIMESTAMP
                WHERE id=? AND user_id=? AND status='pending' AND order_type='p2p_sell'
                  AND (tx_hash IS NULL OR tx_hash='')
                  AND NOT EXISTS (SELECT 1 FROM exchange_orders WHERE lower(tx_hash)=lower(?))
            """, (tx_hash, order_id, uid, tx_hash))
            await self.conn.commit()
            return result.rowcount == 1

    @db_retry()
    async def get_user_orders(self, user_id: int, limit: int = 10, *, offset=0, scope="all") -> List[Order]:
        condition = {"all": "", "active": "AND status IN ('pending','paid','processing')",
                     "closed": "AND status IN ('completed','cancelled','expired')"}[scope]
        async with self.lock:
            self.conn.row_factory = aiosqlite.Row
            cursor = await self.conn.execute(f"""
                SELECT * FROM exchange_orders WHERE user_id=? {condition}
                ORDER BY created_at DESC, id DESC LIMIT ? OFFSET ?
            """, (user_id, limit, offset))
            return [Order(**dict(row)) for row in await cursor.fetchall()]

    @db_retry()
    async def get_pending_orders(self) -> List[Order]:
        logger.debug("Запрос всех ожидающих и оплаченных заявок")
        async with self.lock:
            self.conn.row_factory = aiosqlite.Row
            cursor = await self.conn.execute("""
                SELECT * FROM exchange_orders 
                WHERE status IN ('pending', 'paid') 
                ORDER BY created_at DESC
            """)
            rows = await cursor.fetchall()
            return [Order(**dict(row)) for row in rows]

    @db_retry()
    async def get_all_orders(self, limit: int = 50, offset: int = 0) -> List[Order]:
        logger.debug(f"Запрос всех заявок (limit={limit}, offset={offset})")
        async with self.lock:
            self.conn.row_factory = aiosqlite.Row
            cursor = await self.conn.execute("""
                SELECT * FROM exchange_orders 
                ORDER BY created_at DESC 
                LIMIT ? OFFSET ?
            """, (limit, offset))
            rows = await cursor.fetchall()
            return [Order(**dict(row)) for row in rows]

    @db_retry()
    async def set_order_manual_payment_details(self, order_id: int, details: str) -> bool:
        logger.info(f"Сохранение ручных реквизитов для заявки #{order_id}")
        async with self.lock:
            await self.conn.execute("""
                UPDATE exchange_orders 
                SET manual_payment_details = ? 
                WHERE id = ?
            """, (details, order_id))
            await self.conn.commit()
            return True

    @db_retry()
    async def claim_manual_details(self, order_id: int, details: str) -> bool:
        """Only issue the initial instructions for a still-pending order."""
        async with self.lock:
            cursor = await self.conn.execute("""
                UPDATE exchange_orders SET manual_payment_details = ?
                WHERE id = ? AND status = 'pending' AND COALESCE(manual_payment_details, '') = ''
            """, (details, order_id))
            await self.conn.commit()
            return cursor.rowcount == 1

    @db_retry()
    async def get_pending_orders_for_reminder(self, minutes: int = 5, max_reminders: int = 3) -> List[Order]:
        logger.debug(f"Запрос заявок для напоминаний (минут={minutes}, макс_напоминаний={max_reminders})")
        async with self.lock:
            self.conn.row_factory = aiosqlite.Row
            cursor = await self.conn.execute("""
                SELECT * FROM exchange_orders
                WHERE status = 'pending'
                AND (julianday('now') - julianday(created_at)) * 24 * 60 >= ?
                AND reminder_count < ?
                AND EXISTS (
                    SELECT 1 FROM users u WHERE u.user_id = exchange_orders.user_id AND u.notifications_enabled = 1
                )
            """, (minutes, max_reminders))
            rows = await cursor.fetchall()
            return [Order(**dict(row)) for row in rows]

    @db_retry()
    async def increment_reminder_count(self, order_id: int) -> bool:
        logger.debug(f"Увеличение счётчика напоминаний для заявки #{order_id}")
        async with self.lock:
            await self.conn.execute("""
                UPDATE exchange_orders
                SET reminder_count = reminder_count + 1,
                    last_reminder_at = CURRENT_TIMESTAMP
                WHERE id = ?
            """, (order_id,))
            await self.conn.commit()
            return True