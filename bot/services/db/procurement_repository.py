"""Durable procurement progress for paid shop orders."""

import json

from .base import BaseRepository, db_retry


class ProcurementRepository(BaseRepository):
    @db_retry()
    async def start(self, order_id: int, admin_id: int) -> None:
        async with self.lock:
            await self.conn.execute(
                """
                INSERT INTO order_procurements (order_id, operator_id)
                SELECT id, ? FROM exchange_orders
                WHERE id = ? AND COALESCE(order_type, 'shop') = 'shop' AND fulfillment_mode = 'standard' AND status = 'paid'
                ON CONFLICT(order_id) DO NOTHING
                """, (admin_id, order_id),
            )
            await self.conn.commit()

    async def get(self, order_id: int) -> dict | None:
        async with self.lock:
            cursor = await self.conn.execute(
                "SELECT stage, operator_id, draft_json, customer_message_id FROM order_procurements WHERE order_id = ?",
                (order_id,),
            )
            row = await cursor.fetchone()
        if not row:
            return None
        return {"stage": row[0], "operator_id": row[1], "draft": json.loads(row[2]), "customer_message_id": row[3]}

    @db_retry()
    async def advance(self, order_id: int, admin_id: int, stage: int, draft: dict) -> bool:
        # Keep persisted stage numbers stable. The old fee prompts 6 and 9
        # are skipped because debit and credit already determine the fee.
        next_stage = {5: 7, 8: 10}.get(stage, stage + 1)
        if stage == 1 and draft.get("net_only"):
            next_stage = 11
        async with self.lock:
            cursor = await self.conn.execute(
                """
                UPDATE order_procurements SET stage = ?, draft_json = ?
                WHERE order_id = ? AND stage = ? AND operator_id = ?
                  AND EXISTS (SELECT 1 FROM exchange_orders WHERE id = ? AND status = 'paid')
                """, (next_stage, json.dumps(draft), order_id, stage, admin_id, order_id),
            )
            await self.conn.commit()
            return cursor.rowcount == 1

    @db_retry()
    async def retreat(self, order_id: int, admin_id: int, stage: int) -> bool:
        async with self.lock:
            cursor = await self.conn.execute(
                """
                UPDATE order_procurements SET stage = CASE
                    WHEN stage = 11 AND json_extract(draft_json, '$.net_only') = 1 THEN 1
                    WHEN stage = 10 THEN 8
                    WHEN stage = 7 THEN 5
                    ELSE stage - 1 END
                WHERE order_id = ? AND operator_id = ? AND stage = ?
                  AND EXISTS (SELECT 1 FROM exchange_orders WHERE id = ? AND status = 'paid')
                """, (order_id, admin_id, stage, order_id),
            )
            await self.conn.commit()
            return cursor.rowcount == 1

    @db_retry()
    async def take(self, order_id: int, admin_id: int, previous_admin: int, stage: int) -> bool:
        async with self.lock:
            cursor = await self.conn.execute(
                """
                UPDATE order_procurements SET operator_id = ?
                WHERE order_id = ? AND operator_id = ? AND stage = ?
                  AND EXISTS (SELECT 1 FROM exchange_orders WHERE id = ? AND status = 'paid')
                """, (admin_id, order_id, previous_admin, stage, order_id),
            )
            await self.conn.commit()
            return cursor.rowcount == 1

    @db_retry()
    async def confirm_linked_funding(self, order_id: int, admin_id: int, ready_stage: int) -> bool:
        async with self.lock:
            cursor = await self.conn.execute(
                """
                UPDATE order_procurements SET stage = ?
                WHERE order_id = ? AND operator_id = ? AND stage = 1
                  AND EXISTS (SELECT 1 FROM exchange_orders WHERE id = ? AND status = 'paid')
                  AND EXISTS (SELECT 1 FROM order_funding_allocations WHERE order_id = ?)
                """, (ready_stage, order_id, admin_id, order_id, order_id),
            )
            await self.conn.commit()
            return cursor.rowcount == 1

    async def remember_message(self, order_id: int, message_id: int) -> None:
        async with self.lock:
            await self.conn.execute(
                "UPDATE order_procurements SET customer_message_id = ? WHERE order_id = ?",
                (message_id, order_id),
            )
            await self.conn.commit()
