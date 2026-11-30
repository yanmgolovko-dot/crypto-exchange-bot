# bot/services/db/user_repository.py
"""Репозиторий для работы с пользователями."""

import logging
import random
import string
import secrets
from typing import Optional, List, Dict, Any, Tuple
from dataclasses import dataclass
from datetime import datetime

from .base import BaseRepository, db_retry
import aiosqlite

logger = logging.getLogger(__name__)


@dataclass
class User:
    user_id: int
    username: Optional[str]
    first_name: Optional[str]
    last_name: Optional[str]
    created_at: str
    last_activity: Optional[str]
    total_exchanges: int
    total_volume: float
    is_banned: bool
    ban_reason: Optional[str]
    ban_date: Optional[str]
    banned_by: Optional[int]
    referral_code: Optional[str]
    referred_by: Optional[int]
    bonus_balance: float
    language: str
    notifications_enabled: bool
    fake_total_exchanges: int = 0
    available_spins: int = 0


def _generate_ref_code(first_name: Optional[str] = None) -> str:
    prefix = ""
    if first_name:
        cleaned = "".join(c for c in first_name.upper() if c.isascii() and c.isalpha())
        prefix = cleaned[:5]
    if len(prefix) < 2:
        prefix = "USR"

    total_len = random.choice([6, 7, 8])
    suffix_len = max(2, total_len - len(prefix))
    alphabet = string.ascii_uppercase + string.digits
    suffix = "".join(random.choices(alphabet, k=suffix_len))
    return f"{prefix}{suffix}"


class UserRepository(BaseRepository):

    @db_retry()
    async def add_or_update_user(self, user_id: int, username: str = None,
                                  first_name: str = None, last_name: str = None) -> bool:
        """Возвращает True, если пользователь новый, и False, если существующий."""
        logger.info(f"[{user_id}] Добавление/обновление пользователя")
        async with self.lock:
            cursor = await self.conn.execute(
                "SELECT referral_code FROM users WHERE user_id = ?", (user_id,)
            )
            row = await cursor.fetchone()

            is_new = False
            if row:
                await self.conn.execute("""
                    UPDATE users SET username = ?, first_name = ?, last_name = ?, last_activity = CURRENT_TIMESTAMP
                    WHERE user_id = ?
                """, (username, first_name, last_name, user_id))
            else:
                is_new = True
                referral_code = None
                for _ in range(10):
                    candidate = _generate_ref_code(first_name)
                    check = await self.conn.execute("SELECT 1 FROM users WHERE referral_code = ?", (candidate,))
                    if not await check.fetchone():
                        referral_code = candidate
                        break
                if not referral_code:
                    referral_code = secrets.token_hex(4).upper()

                await self.conn.execute("""
                    INSERT INTO users (user_id, username, first_name, last_name, referral_code, last_activity)
                    VALUES (?, ?, ?, ?, ?, CURRENT_TIMESTAMP)
                """, (user_id, username, first_name, last_name, referral_code))
            
            await self.conn.commit()
            return is_new

    @db_retry()
    async def set_referrer(self, user_id: int, referrer_id: int) -> bool:
        async with self.lock:
            cursor = await self.conn.execute("""
                WITH RECURSIVE ancestors(id) AS (
                    SELECT user_id FROM users WHERE user_id = ?
                    UNION
                    SELECT u.referred_by FROM users u JOIN ancestors a ON u.user_id = a.id
                    WHERE u.referred_by IS NOT NULL
                )
                UPDATE users SET referred_by = ?
                WHERE user_id = ? AND referred_by IS NULL
                  AND EXISTS (SELECT 1 FROM ancestors)
                  AND NOT EXISTS (SELECT 1 FROM ancestors WHERE id = ?)
                RETURNING user_id
            """, (referrer_id, referrer_id, user_id, user_id))
            updated = await cursor.fetchone()
            await cursor.close()
            await self.conn.commit()
            return updated is not None

    @db_retry()
    async def record_acquisition_source(self, user_id: int, source: str) -> None:
        async with self.lock:
            await self.conn.execute(
                "INSERT INTO user_acquisition (user_id, source) VALUES (?, ?) ON CONFLICT(user_id) DO NOTHING",
                (user_id, source),
            )
            await self.conn.commit()

    @db_retry()
    async def acquisition_stats(self):
        async with self.lock:
            cursor = await self.conn.execute("""
                SELECT a.source, COUNT(*), SUM(EXISTS (
                    SELECT 1 FROM exchange_orders o WHERE o.user_id = a.user_id AND o.status = 'completed'
                      AND NOT EXISTS (SELECT 1 FROM financial_records f WHERE f.order_id = o.id AND f.category = 'staff_payout')
                ))
                FROM user_acquisition a GROUP BY a.source ORDER BY COUNT(*) DESC, a.source LIMIT 40
            """)
            return await cursor.fetchall()

    @db_retry()
    async def record_acquisition_step(self, user_id: int, step: str) -> None:
        async with self.lock:
            await self.conn.execute("""
                INSERT INTO acquisition_steps (user_id, step)
                SELECT user_id, ? FROM user_acquisition WHERE user_id = ?
                ON CONFLICT(user_id, step) DO NOTHING
            """, (step, user_id))
            await self.conn.commit()

    @db_retry()
    async def acquisition_funnel(self):
        async with self.lock:
            cursor = await self.conn.execute("""
                WITH order_milestones AS (
                    SELECT o.user_id,
                        MAX(CASE WHEN o.bank_receipt IS NOT NULL OR
                            (o.order_type = 'p2p_sell' AND o.tx_hash IS NOT NULL) THEN 1 ELSE 0 END) AS evidence,
                        MAX(o.status = 'completed') AS completed
                    FROM user_acquisition a JOIN exchange_orders o ON o.user_id = a.user_id
                    WHERE o.created_at >= a.recorded_at
                      AND NOT EXISTS (SELECT 1 FROM financial_records f WHERE f.order_id = o.id AND f.category = 'staff_payout')
                    GROUP BY o.user_id
                )
                SELECT a.source, COUNT(*),
                    SUM(m.user_id IS NOT NULL OR d.user_id IS NOT NULL OR q.user_id IS NOT NULL),
                    SUM(m.user_id IS NOT NULL OR q.user_id IS NOT NULL),
                    COUNT(m.user_id),
                    SUM(COALESCE(m.evidence, 0) OR COALESCE(m.completed, 0)),
                    SUM(COALESCE(m.completed, 0))
                FROM user_acquisition a
                LEFT JOIN acquisition_steps d ON d.user_id = a.user_id AND d.step = 'direction'
                LEFT JOIN acquisition_steps q ON q.user_id = a.user_id AND q.step = 'quote'
                LEFT JOIN order_milestones m ON m.user_id = a.user_id
                GROUP BY a.source ORDER BY COUNT(*) DESC, a.source LIMIT 40
            """)
            return await cursor.fetchall()

    @db_retry()
    async def get_user(self, user_id: int) -> Optional[User]:
        async with self.lock:
            self.conn.row_factory = aiosqlite.Row
            cursor = await self.conn.execute("SELECT * FROM users WHERE user_id = ?", (user_id,))
            row = await cursor.fetchone()
            if row:
                return User(**dict(row))
            return None

    @db_retry()
    async def get_user_by_username(self, username: str) -> Optional[User]:
        clean = (username or "").lstrip("@").lower()
        if not clean: return None
        async with self.lock:
            self.conn.row_factory = aiosqlite.Row
            cursor = await self.conn.execute("SELECT * FROM users WHERE LOWER(username) = ?", (clean,))
            row = await cursor.fetchone()
            if row:
                return User(**dict(row))
            return None

    @db_retry()
    async def get_user_by_referral_code(self, code: str) -> Optional[User]:
        if not code: return None
        async with self.lock:
            self.conn.row_factory = aiosqlite.Row
            cursor = await self.conn.execute("SELECT * FROM users WHERE referral_code = ?", (code,))
            row = await cursor.fetchone()
            if row:
                return User(**dict(row))
            return None

    @db_retry()
    async def set_user_referral_code(self, user_id: int, code: str) -> bool:
        async with self.lock:
            await self.conn.execute("UPDATE users SET referral_code = ? WHERE user_id = ?", (code, user_id))
            await self.conn.commit()
            return True

    @db_retry()
    async def get_all_users(self) -> List[User]:
        async with self.lock:
            self.conn.row_factory = aiosqlite.Row
            cursor = await self.conn.execute("SELECT * FROM users ORDER BY user_id")
            rows = await cursor.fetchall()
            return [User(**dict(row)) for row in rows]

    @db_retry()
    async def ban_user(self, user_id: int, reason: str, banned_by: int) -> bool:
        async with self.lock:
            await self.conn.execute("""
                UPDATE users SET is_banned = 1, ban_reason = ?, ban_date = CURRENT_TIMESTAMP, banned_by = ?
                WHERE user_id = ?
            """, (reason, banned_by, user_id))
            await self.conn.commit()
            return True

    @db_retry()
    async def unban_user(self, user_id: int) -> bool:
        async with self.lock:
            await self.conn.execute("""
                UPDATE users SET is_banned = 0, ban_reason = NULL, ban_date = NULL, banned_by = NULL
                WHERE user_id = ?
            """, (user_id,))
            await self.conn.commit()
            return True

    @db_retry()
    async def is_user_banned(self, user_id: int) -> Tuple[bool, Optional[str]]:
        user = await self.get_user(user_id)
        if user and user.is_banned:
            return True, user.ban_reason
        return False, None

    @db_retry()
    async def count_vip_exchanges(self, user_id: int) -> int:
        async with self.lock, self.conn.execute("""
            SELECT COUNT(*) FROM exchange_orders o
            WHERE o.user_id = ? AND o.status = 'completed'
              AND NOT EXISTS (
                SELECT 1 FROM financial_records f
                WHERE f.order_id = o.id AND f.category = 'staff_payout'
              )
        """, (user_id,)) as cursor:
            return (await cursor.fetchone())[0]

    @db_retry()
    async def get_user_stats(self, user_id: int) -> Dict[str, Any]:
        async with self.lock:
            cursor = await self.conn.execute("SELECT COUNT(*) FROM exchange_orders WHERE user_id = ?", (user_id,))
            total_orders = (await cursor.fetchone())[0]

            cursor = await self.conn.execute("SELECT SUM(amount_rub) FROM exchange_orders WHERE user_id = ? AND status = 'completed'", (user_id,))
            total_volume = (await cursor.fetchone())[0] or 0

            cursor = await self.conn.execute("SELECT SUM(amount_rub * discount_percent / 100) FROM exchange_orders WHERE user_id = ? AND status = 'completed'", (user_id,))
            total_saved = (await cursor.fetchone())[0] or 0

            cursor = await self.conn.execute("SELECT fake_total_exchanges FROM users WHERE user_id = ?", (user_id,))
            row = await cursor.fetchone()
            fake_total = row[0] if row else 0

            return {'total_orders': total_orders, 'total_volume': total_volume, 'total_saved': total_saved, 'fake_total_exchanges': fake_total}

    @db_retry()
    async def set_user_notifications(self, user_id: int, enabled: bool) -> bool:
        async with self.lock:
            await self.conn.execute("UPDATE users SET notifications_enabled = ? WHERE user_id = ?", (enabled, user_id))
            await self.conn.commit()
            return True

    @db_retry()
    async def add_referral_earning(self, referrer_id: int, referred_id: int, order_id: int, amount: float, percent: float) -> int:
        async with self.lock:
            cursor = await self.conn.execute("""
                INSERT INTO referral_earnings (referrer_id, referred_id, order_id, amount, percent)
                VALUES (?, ?, ?, ?, ?)
            """, (referrer_id, referred_id, order_id, amount, percent))
            await self.conn.commit()
            return cursor.lastrowid

    @db_retry()
    async def get_referral_earnings(self, user_id: int) -> List[Dict]:
        async with self.lock:
            self.conn.row_factory = aiosqlite.Row
            cursor = await self.conn.execute("""
                SELECT re.*, o.amount_rub, o.created_at as order_date
                FROM referral_earnings re
                JOIN exchange_orders o ON re.order_id = o.id
                WHERE re.referrer_id = ?
                ORDER BY re.created_at DESC
            """, (user_id,))
            rows = await cursor.fetchall()
            return [dict(row) for row in rows]

    @db_retry()
    async def set_fake_total_exchanges(self, user_id: int, fake_count: int) -> bool:
        async with self.lock:
            await self.conn.execute("UPDATE users SET fake_total_exchanges = ? WHERE user_id = ?", (fake_count, user_id))
            await self.conn.commit()
            return True

    @db_retry()
    async def get_fake_total_exchanges(self, user_id: int) -> int:
        async with self.lock:
            cursor = await self.conn.execute("SELECT fake_total_exchanges FROM users WHERE user_id = ?", (user_id,))
            row = await cursor.fetchone()
            if row and row[0] is not None:
                return row[0]
            stats = await self.get_user_stats(user_id)
            return stats['total_orders']

    @db_retry()
    async def create_session(self, user_id: int) -> int:
        async with self.lock:
            cursor = await self.conn.execute("""
                INSERT INTO user_sessions (user_id, started_at, last_activity)
                VALUES (?, CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)
            """, (user_id,))
            await self.conn.commit()
            return cursor.lastrowid

    @db_retry()
    async def update_session_activity(self, session_id: int) -> bool:
        async with self.lock:
            await self.conn.execute("UPDATE user_sessions SET last_activity = CURRENT_TIMESTAMP WHERE id = ?", (session_id,))
            await self.conn.commit()
            return True

    @db_retry()
    async def get_online_users(self, minutes: int = 5) -> int:
        async with self.lock:
            cursor = await self.conn.execute("""
                SELECT COUNT(DISTINCT user_id) FROM user_sessions 
                WHERE last_activity >= DATETIME('now', '-{} minutes') AND is_active = 1
            """.format(minutes))
            return (await cursor.fetchone())[0]

    @db_retry()
    async def update_last_activity(self, user_id: int) -> bool:
        async with self.lock:
            await self.conn.execute("UPDATE users SET last_activity = CURRENT_TIMESTAMP WHERE user_id = ?", (user_id,))
            await self.conn.commit()
            return True

    # ===== НОВЫЕ МЕТОДЫ ДЛЯ МИНИ-ИГРЫ =====
    @db_retry()
    async def increment_total_exchanges(self, user_id: int) -> int:
        async with self.lock:
            await self.conn.execute("UPDATE users SET total_exchanges = total_exchanges + 1 WHERE user_id = ?", (user_id,))
            await self.conn.commit()
            cursor = await self.conn.execute("SELECT total_exchanges FROM users WHERE user_id = ?", (user_id,))
            row = await cursor.fetchone()
            return row[0] if row else 0

    @db_retry()
    async def add_spin(self, user_id: int, count: int = 1) -> bool:
        async with self.lock:
            await self.conn.execute("UPDATE users SET available_spins = available_spins + ? WHERE user_id = ?", (count, user_id))
            await self.conn.commit()
            return True

    @db_retry()
    async def use_spin(self, user_id: int) -> bool:
        async with self.lock:
            cursor = await self.conn.execute("SELECT available_spins FROM users WHERE user_id = ?", (user_id,))
            row = await cursor.fetchone()
            if not row or row[0] <= 0:
                return False
            await self.conn.execute("UPDATE users SET available_spins = available_spins - 1 WHERE user_id = ?", (user_id,))
            await self.conn.commit()
            return True

    @db_retry()
    async def get_available_spins(self, user_id: int) -> int:
        async with self.lock:
            cursor = await self.conn.execute("SELECT available_spins FROM users WHERE user_id = ?", (user_id,))
            row = await cursor.fetchone()
            return row[0] if row else 0

    @db_retry()
    async def add_bonus_balance(self, user_id: int, amount: float) -> bool:
        async with self.lock:
            await self.conn.execute("UPDATE users SET bonus_balance = bonus_balance + ? WHERE user_id = ?", (amount, user_id))
            await self.conn.commit()
            return True
