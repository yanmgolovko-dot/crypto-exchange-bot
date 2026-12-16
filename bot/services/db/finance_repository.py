# bot/services/db/finance_repository.py
"""Репозиторий для работы с финансовыми записями и статистикой."""

import logging
from typing import Optional, List, Dict, Any
from dataclasses import dataclass
from datetime import datetime, timedelta

from .base import BaseRepository, db_retry
import aiosqlite

logger = logging.getLogger(__name__)


@dataclass
class FinancialRecord:
    id: int
    record_type: str
    category: str
    amount: float
    currency: str
    description: str
    order_id: Optional[int]
    created_at: str
    created_by: Optional[int]


class FinanceRepository(BaseRepository):
    """
    Репозиторий для работы с таблицей financial_records.
    Предоставляет методы для добавления записей, получения статистики,
    дашборда и ежедневной статистики.
    """

    @db_retry()
    async def add_financial_record(self, record_type: str, category: str,
                                    amount: float, currency: str = 'RUB',
                                    description: str = None, order_id: int = None,
                                    created_by: int = None) -> int:
        """
        Добавляет финансовую запись (доход, расход или прибыль).
        :param record_type: 'income', 'expense' или 'profit'
        :param category: категория (например, 'exchange_fee', 'operational')
        :param amount: сумма
        :param currency: валюта (по умолчанию RUB)
        :param description: описание
        :param order_id: ID связанной заявки (если есть)
        :param created_by: ID администратора (если запись создана вручную)
        :return: ID созданной записи
        """
        logger.info(f"Добавление финансовой записи: {record_type}, {category}, сумма={amount} {currency}")
        async with self.lock:
            cursor = await self.conn.execute("""
                INSERT INTO financial_records 
                (record_type, category, amount, currency, description, order_id, created_by)
                VALUES (?, ?, ?, ?, ?, ?, ?)
            """, (record_type, category, amount, currency, description, order_id, created_by))
            await self.conn.commit()
            record_id = cursor.lastrowid
            logger.info(f"Финансовая запись добавлена, ID: {record_id}")
            return record_id

    @db_retry()
    async def reset_reporting_period(self) -> None:
        async with self.lock:
            await self.conn.execute(
                """
                INSERT INTO system_settings (key, value)
                SELECT 'reporting_' || name || '_cutoff', seq
                FROM sqlite_sequence WHERE name IN ('exchange_orders', 'financial_records')
                ON CONFLICT(key) DO UPDATE SET value = excluded.value
                """
            )
            await self.conn.commit()

    async def _reporting_cutoffs(self) -> tuple[int, int]:
        cursor = await self.conn.execute(
            """SELECT key, value FROM system_settings
               WHERE key IN ('reporting_exchange_orders_cutoff', 'reporting_financial_records_cutoff')"""
        )
        cutoffs = dict((row[0], int(row[1])) for row in await cursor.fetchall())
        return (
            cutoffs.get('reporting_exchange_orders_cutoff', 0),
            cutoffs.get('reporting_financial_records_cutoff', 0),
        )

    async def get_staff_payout(self, order_id: int):
        async with self.lock:
            cursor = await self.conn.execute(
                "SELECT created_by, created_at, amount FROM financial_records "
                "WHERE order_id = ? AND category = 'staff_payout'",
                (order_id,),
            )
            return await cursor.fetchone()

    @db_retry()
    async def mark_staff_payout(self, order_id: int, admin_id: int) -> bool:
        async with self.lock:
            cursor = await self.conn.execute(
                """
                INSERT INTO financial_records
                    (record_type, category, amount, currency, description, order_id, created_by)
                SELECT 'expense', 'staff_payout', ROUND(amount_crypto * rate, 2), 'RUB',
                       'Выплата заработка сотруднику', id, ?
                FROM exchange_orders
                WHERE id = ? AND status = 'completed' AND COALESCE(order_type, 'shop') = 'shop'
                  AND NOT EXISTS (SELECT 1 FROM ops_runs r WHERE r.order_id=exchange_orders.id)
                  AND NOT EXISTS (
                      SELECT 1 FROM financial_records WHERE order_id = ? AND category = 'staff_payout'
                  )
                """, (admin_id, order_id, order_id),
            )
            await self.conn.commit()
            return cursor.rowcount == 1

    @db_retry()
    async def get_financial_stats(self, days: int = 30) -> Dict[str, Any]:
        """
        Возвращает сводную финансовую статистику за указанный период.
        :param days: количество дней (например, 1, 7, 30, 365)
        :return: словарь с ключами revenue, expenses, profit, trading_volume, period_days
        """
        logger.info(f"Запрос финансовой статистики за {days} дней")
        async with self.lock:
            order_cutoff, record_cutoff = await self._reporting_cutoffs()
            date_from = (datetime.utcnow() - timedelta(days=days)).isoformat(sep=' ')

            # Выручка (комиссии)
            cursor = await self.conn.execute("""
                SELECT SUM(amount) FROM financial_records AS ledger
                WHERE record_type = 'income' AND category = 'exchange_fee'
                AND id > ? AND (order_id IS NULL OR order_id > ?)
                AND created_at >= ? AND NOT EXISTS (
                    SELECT 1 FROM financial_records AS payout
                    WHERE payout.order_id = ledger.order_id AND payout.category = 'staff_payout'
                )
            """, (record_cutoff, order_cutoff, date_from))
            revenue = (await cursor.fetchone())[0] or 0
            logger.debug(f"Выручка за {days} дней: {revenue}")

            # Расходы
            cursor = await self.conn.execute("""
                SELECT SUM(amount) FROM financial_records AS ledger
                WHERE record_type = 'expense'
                AND id > ? AND (order_id IS NULL OR order_id > ?)
                AND created_at >= ? AND NOT EXISTS (
                    SELECT 1 FROM financial_records AS payout
                    WHERE payout.order_id = ledger.order_id AND payout.category = 'staff_payout'
                )
            """, (record_cutoff, order_cutoff, date_from))
            expenses = (await cursor.fetchone())[0] or 0
            logger.debug(f"Расходы за {days} дней: {expenses}")

            cursor = await self.conn.execute(
                """
                SELECT COALESCE(SUM(amount), 0) FROM financial_records AS ledger
                WHERE record_type = 'expense' AND category = 'network_fee_expense'
                AND id > ? AND (order_id IS NULL OR order_id > ?)
                AND created_at >= ? AND NOT EXISTS (
                    SELECT 1 FROM financial_records AS payout
                    WHERE payout.order_id = ledger.order_id AND payout.category = 'staff_payout'
                )
                """, (record_cutoff, order_cutoff, date_from),
            )
            # The exchange quote already charges the customer for this estimated network fee.
            network_expenses = (await cursor.fetchone())[0]
            operating_expenses = expenses - network_expenses

            # Торговый оборот (сумма выполненных заявок)
            cursor = await self.conn.execute("""
                SELECT SUM(amount_rub) FROM exchange_orders 
                WHERE status = 'completed' AND id > ? AND completed_at >= ?
                AND NOT EXISTS (
                    SELECT 1 FROM financial_records AS payout
                    WHERE payout.order_id = exchange_orders.id AND payout.category = 'staff_payout'
                )
            """, (order_cutoff, date_from))
            trading_volume = (await cursor.fetchone())[0] or 0
            logger.debug(f"Торговый оборот за {days} дней: {trading_volume}")

            cursor = await self.conn.execute(
                """
                SELECT COALESCE(SUM(payout.amount), 0)
                FROM financial_records AS payout
                JOIN exchange_orders AS orders ON orders.id = payout.order_id
                WHERE payout.category = 'staff_payout' AND payout.id > ?
                  AND orders.id > ? AND orders.completed_at >= ?
                """, (record_cutoff, order_cutoff, date_from),
            )
            staff_payouts = (await cursor.fetchone())[0]

            return {
                'staff_payouts': staff_payouts,
                'revenue': revenue,
                'expenses': operating_expenses,
                'network_expenses': network_expenses,
                'profit': revenue - operating_expenses,
                'trading_volume': trading_volume,
                'period_days': days
            }

    @db_retry()
    async def get_recent_financial_records(self, limit: int = 20) -> List[FinancialRecord]:
        """
        Возвращает последние финансовые записи.
        :param limit: максимальное количество записей
        """
        logger.debug(f"Запрос последних {limit} финансовых записей")
        async with self.lock:
            order_cutoff, record_cutoff = await self._reporting_cutoffs()
            self.conn.row_factory = aiosqlite.Row
            cursor = await self.conn.execute("""
                SELECT * FROM financial_records 
                WHERE id > ? AND (order_id IS NULL OR order_id > ?)
                ORDER BY created_at DESC, id DESC
                LIMIT ?
            """, (record_cutoff, order_cutoff, limit))
            rows = await cursor.fetchall()
            records = [FinancialRecord(**dict(row)) for row in rows]
            logger.debug(f"Получено {len(records)} записей")
            return records

    @db_retry()
    async def get_daily_stats(self, days: int = 7) -> List[Dict[str, Any]]:
        """
        Возвращает ежедневную статистику по заявкам (количество, объём, комиссия).
        :param days: количество дней (обычно 7 или 30)
        :return: список словарей с ключами date, orders_count, volume, fee_earned
        """
        logger.info(f"Запрос ежедневной статистики за {days} дней")
        async with self.lock:
            order_cutoff, record_cutoff = await self._reporting_cutoffs()
            cursor = await self.conn.execute("""
                SELECT 
                    DATE(completed_at) as date,
                    COUNT(*) as orders_count,
                    SUM(amount_rub) as volume,
                    SUM(COALESCE((
                        SELECT SUM(amount) FROM financial_records
                        WHERE order_id = exchange_orders.id AND id > ?
                          AND record_type = 'income' AND category = 'exchange_fee'
                    ), 0)) as fee_earned
                FROM exchange_orders 
                WHERE status = 'completed' 
                AND id > ? AND completed_at >= DATE('now', ?)
                AND NOT EXISTS (
                    SELECT 1 FROM financial_records AS payout
                    WHERE payout.order_id = exchange_orders.id AND payout.category = 'staff_payout'
                )
                GROUP BY DATE(completed_at)
                ORDER BY date DESC
            """, (record_cutoff, order_cutoff, f"-{days} days"))
            rows = await cursor.fetchall()
            stats = [
                {
                    'date': row[0],
                    'orders_count': row[1],
                    'volume': row[2] or 0,
                    'fee_earned': row[3] or 0
                }
                for row in rows
            ]
            logger.debug(f"Получено {len(stats)} записей ежедневной статистики")
            return stats

    @db_retry()
    async def get_dashboard_stats(self) -> Dict[str, Any]:
        """
        Возвращает общую статистику для главного дашборда админки:
        количество пользователей, заявок, оборот, комиссии и т.д.
        """
        logger.info("Запрос статистики для дашборда")
        async with self.lock:
            order_cutoff, record_cutoff = await self._reporting_cutoffs()
            stats = {}

            # Пользователи
            cursor = await self.conn.execute("SELECT COUNT(*) FROM users")
            stats['total_users'] = (await cursor.fetchone())[0]

            cursor = await self.conn.execute("""
                SELECT COUNT(*) FROM users 
                WHERE created_at >= DATETIME('now', '-1 day')
            """)
            stats['new_users_24h'] = (await cursor.fetchone())[0]

            cursor = await self.conn.execute("""
                SELECT COUNT(*) FROM users 
                WHERE last_activity >= DATETIME('now', '-1 day')
            """)
            stats['active_users_24h'] = (await cursor.fetchone())[0]

            cursor = await self.conn.execute("SELECT COUNT(*) FROM users WHERE is_banned = 1")
            stats['banned_users'] = (await cursor.fetchone())[0]

            # Заявки
            cursor = await self.conn.execute("SELECT COUNT(*) FROM exchange_orders WHERE id > ?", (order_cutoff,))
            stats['total_orders'] = (await cursor.fetchone())[0]

            cursor = await self.conn.execute(
                "SELECT COUNT(*) FROM exchange_orders WHERE status = 'pending' AND id > ?", (order_cutoff,)
            )
            stats['pending_orders'] = (await cursor.fetchone())[0]

            cursor = await self.conn.execute(
                "SELECT COUNT(*) FROM exchange_orders WHERE status = 'paid' AND id > ?", (order_cutoff,)
            )
            stats['paid_orders'] = (await cursor.fetchone())[0]

            cursor = await self.conn.execute(
                "SELECT COUNT(*) FROM exchange_orders WHERE status = 'completed' AND id > ?", (order_cutoff,)
            )
            stats['completed_orders'] = (await cursor.fetchone())[0]

            # Финансы
            cursor = await self.conn.execute("""
                SELECT SUM(amount_rub) FROM exchange_orders WHERE status = 'completed' AND id > ?
                AND NOT EXISTS (SELECT 1 FROM financial_records AS payout
                                WHERE payout.order_id = exchange_orders.id AND payout.category = 'staff_payout')
            """, (order_cutoff,))
            stats['total_volume'] = (await cursor.fetchone())[0] or 0

            cursor = await self.conn.execute("""
                SELECT SUM(amount_rub) FROM exchange_orders 
                WHERE status = 'completed' AND id > ? AND completed_at >= DATETIME('now', '-1 day')
                AND NOT EXISTS (SELECT 1 FROM financial_records AS payout
                                WHERE payout.order_id = exchange_orders.id AND payout.category = 'staff_payout')
            """, (order_cutoff,))
            stats['volume_24h'] = (await cursor.fetchone())[0] or 0

            cursor = await self.conn.execute("""
                SELECT SUM(amount) FROM financial_records AS ledger
                WHERE record_type = 'income' AND category = 'exchange_fee'
                  AND id > ? AND (order_id IS NULL OR order_id > ?)
                  AND NOT EXISTS (SELECT 1 FROM financial_records AS payout
                                  WHERE payout.order_id = ledger.order_id AND payout.category = 'staff_payout')
            """, (record_cutoff, order_cutoff))
            stats['total_fees'] = (await cursor.fetchone())[0] or 0

            # Акции и реквизиты
            cursor = await self.conn.execute(
                "SELECT COUNT(*) FROM promo_codes WHERE is_active = 1"
            )
            stats['active_promos'] = (await cursor.fetchone())[0]

            cursor = await self.conn.execute(
                "SELECT COUNT(*) FROM bank_details WHERE is_active = 1"
            )
            stats['active_bank_details'] = (await cursor.fetchone())[0]

            logger.debug(f"Статистика дашборда собрана: {stats}")
            return stats