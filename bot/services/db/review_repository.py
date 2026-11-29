# bot/services/db/review_repository.py
import logging
from typing import Optional, List
from dataclasses import dataclass
import aiosqlite
from .base import BaseRepository, db_retry

logger = logging.getLogger(__name__)


@dataclass
class Review:
    id: int
    user_id: Optional[int]
    order_id: Optional[int]
    rating: int
    comment: Optional[str]
    created_at: str
    is_approved: bool
    admin_reply: Optional[str]
    replied_at: Optional[str]
    username: Optional[str]
    fake_exchanges: Optional[int] = None


class ReviewRepository(BaseRepository):

    def _row_to_review(self, row) -> Review:
        """Безопасно преобразует строку БД в объект Review, игнорируя лишние колонки."""
        if row is None:
            return None
        valid_keys = Review.__annotations__.keys()
        data = {k: row[k] for k in valid_keys if k in row.keys()}
        return Review(**data)

    @db_retry()
    async def create_review(self, user_id: Optional[int], order_id: Optional[int], rating: int,
                            comment: Optional[str] = None,
                            username: Optional[str] = None,
                            fake_exchanges: Optional[int] = None) -> int:
        logger.info(f"Создание отзыва от пользователя {user_id}, оценка {rating}, фейк-сделок: {fake_exchanges}")
        async with self.lock:
            cursor = await self.conn.execute("""
                INSERT INTO reviews (user_id, order_id, rating, comment, username, fake_exchanges)
                VALUES (?, ?, ?, ?, ?, ?)
            """, (user_id, order_id, rating, comment, username, fake_exchanges))
            await self.conn.commit()
            review_id = cursor.lastrowid
            logger.info(f"Отзыв #{review_id} создан")
            return review_id

    @db_retry()
    async def get_review(self, review_id: int) -> Optional[Review]:
        async with self.lock:
            self.conn.row_factory = aiosqlite.Row
            cursor = await self.conn.execute(
                "SELECT * FROM reviews WHERE id = ?", (review_id,)
            )
            row = await cursor.fetchone()
            return self._row_to_review(row)

    @db_retry()
    async def get_reviews_by_user(self, user_id: int) -> List[Review]:
        async with self.lock:
            self.conn.row_factory = aiosqlite.Row
            cursor = await self.conn.execute(
                "SELECT * FROM reviews WHERE user_id = ? ORDER BY created_at DESC",
                (user_id,)
            )
            rows = await cursor.fetchall()
            return [self._row_to_review(row) for row in rows]

    @db_retry()
    async def get_approved_reviews(self, limit: int = 20) -> List[Review]:
        async with self.lock:
            self.conn.row_factory = aiosqlite.Row
            cursor = await self.conn.execute("""
                SELECT * FROM reviews WHERE is_approved = 1
                ORDER BY created_at DESC LIMIT ?
            """, (limit,))
            rows = await cursor.fetchall()
            return [self._row_to_review(row) for row in rows]

    @db_retry()
    async def get_verified_reviews(self, limit: int = 3) -> List[Review]:
        async with self.lock:
            self.conn.row_factory = aiosqlite.Row
            cursor = await self.conn.execute("""
                SELECT r.* FROM reviews r JOIN exchange_orders o ON o.id = r.order_id AND o.user_id = r.user_id
                WHERE r.is_approved = 1 AND r.fake_exchanges IS NULL AND o.status = 'completed'
                  AND NOT EXISTS (SELECT 1 FROM financial_records f WHERE f.order_id = o.id AND f.category = 'staff_payout')
                ORDER BY r.created_at DESC, r.id DESC LIMIT ?
            """, (limit,))
            return [self._row_to_review(row) for row in await cursor.fetchall()]

    @db_retry()
    async def get_pending_reviews(self) -> List[Review]:
        async with self.lock:
            self.conn.row_factory = aiosqlite.Row
            cursor = await self.conn.execute(
                "SELECT * FROM reviews WHERE is_approved = 0 ORDER BY created_at ASC"
            )
            rows = await cursor.fetchall()
            return [self._row_to_review(row) for row in rows]

    @db_retry()
    async def approve_review(self, review_id: int) -> bool:
        logger.info(f"Одобрение отзыва #{review_id}")
        async with self.lock:
            await self.conn.execute(
                "UPDATE reviews SET is_approved = 1 WHERE id = ?",
                (review_id,)
            )
            await self.conn.commit()
            return True

    @db_retry()
    async def add_admin_reply(self, review_id: int, reply: str) -> bool:
        logger.info(f"Добавление ответа админа на отзыв #{review_id}")
        async with self.lock:
            await self.conn.execute("""
                UPDATE reviews SET admin_reply = ?, replied_at = CURRENT_TIMESTAMP
                WHERE id = ?
            """, (reply, review_id))
            await self.conn.commit()
            return True