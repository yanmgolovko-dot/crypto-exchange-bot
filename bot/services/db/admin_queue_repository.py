"""Durable FIFO for admin actions on exchange orders."""

from .base import BaseRepository


_ACTIVE_QUEUE = """
    FROM admin_order_queue q JOIN exchange_orders o ON o.id = q.order_id
    WHERE q.closed = 0 AND NOT EXISTS (
        SELECT 1 FROM desk_cases c WHERE c.kind='o' AND c.ref=o.id AND c.dispute=1
    ) AND (
        (q.phase = 'details' AND o.status = 'pending') OR
        (q.phase = 'review' AND o.status IN ('paid', 'processing'))
    )
"""
_QUEUE_ORDER = """
    CASE WHEN q.started = 1 THEN 0 WHEN o.status = 'processing' THEN 1 ELSE 2 END,
    q.queued_at, q.id
"""


class AdminQueueRepository(BaseRepository):
    async def enqueue_details(self, order_id: int) -> None:
        async with self.lock:
            await self.conn.execute("""
                INSERT INTO admin_order_queue (order_id, phase, queued_at)
                SELECT id, 'details', CURRENT_TIMESTAMP FROM exchange_orders WHERE id = ? AND status = 'pending'
                ON CONFLICT(order_id, phase) DO NOTHING
            """, (order_id,))
            await self.conn.commit()

    async def close_details(self, order_id: int) -> None:
        async with self.lock:
            await self.conn.execute("""
                UPDATE admin_order_queue SET closed = 1 WHERE order_id = ? AND phase = 'details'
            """, (order_id,))
            await self.conn.commit()

    async def current(self, *, activate: bool = False):
        async with self.lock:
            await self._sync_reviews()
            cursor = await self.conn.execute(f"""
                SELECT q.id, q.order_id, q.phase, o.public_order_number, COUNT(*) OVER ()
                {_ACTIVE_QUEUE}
                ORDER BY {_QUEUE_ORDER} LIMIT 1
            """)
            row = await cursor.fetchone()
            if activate and row:
                await self.conn.execute("UPDATE admin_order_queue SET started = 1 WHERE id = ?", (row[0],))
            await self.conn.commit()
            return row

    async def _sync_reviews(self) -> None:
        await self.conn.execute("""
            INSERT INTO admin_order_queue (order_id, phase, queued_at)
            SELECT id, 'review', COALESCE(paid_at, created_at) FROM exchange_orders
            WHERE status IN ('paid', 'processing')
            ON CONFLICT(order_id, phase) DO NOTHING
        """)

    async def positions(self, user_id: int) -> dict[int, int]:
        async with self.lock:
            await self._sync_reviews()
            cursor = await self.conn.execute(f"""
                WITH ranked AS (
                    SELECT q.order_id, o.user_id, ROW_NUMBER() OVER (ORDER BY {_QUEUE_ORDER}) AS position
                    {_ACTIVE_QUEUE}
                )
                SELECT order_id, position FROM ranked WHERE user_id = ?
            """, (user_id,))
            rows = await cursor.fetchall()
            await self.conn.commit()
            return dict((row[0], row[1]) for row in rows)

    async def can_work(self, order_id: int, phase: str) -> bool:
        async with self.lock:
            hold = await (await self.conn.execute(
                "SELECT 1 FROM desk_cases WHERE kind='o' AND ref=? AND dispute=1", (order_id,)
            )).fetchone()
        if hold:
            return False
        head = await self.current(activate=True)
        return not head or (head[1] == order_id and head[2] == phase)

    async def deliveries(self, job_id: int) -> set[int]:
        async with self.lock:
            cursor = await self.conn.execute("SELECT admin_id FROM admin_queue_delivery WHERE job_id = ?", (job_id,))
            return {row[0] for row in await cursor.fetchall()}

    async def mark_delivered(self, job_id: int, admin_id: int) -> None:
        async with self.lock:
            await self.conn.execute("""
                INSERT OR IGNORE INTO admin_queue_delivery (job_id, admin_id) VALUES (?, ?)
            """, (job_id, admin_id))
            await self.conn.commit()
