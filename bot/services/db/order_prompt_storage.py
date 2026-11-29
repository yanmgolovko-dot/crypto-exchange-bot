"""Restore operational prompts whose context consists of order IDs."""

from dataclasses import astuple
import json

from aiogram.fsm.storage.memory import MemoryStorage


_PERSISTED_FIELDS = {
    "ExchangeStates:uploading_receipt": ("order_id",),
    "AdminStates:waiting_tx_hash": ("confirming_order_id", "confirming_admin"),
    "ProcurementEntry:entering": ("procurement_id", "procurement_stage"),
}


class OrderPromptStorage(MemoryStorage):
    def __init__(self, connection):
        super().__init__()
        self.connection = connection

    @staticmethod
    def _key(key):
        return json.dumps(astuple(key), separators=(",", ":"))

    async def get_state(self, key):
        if key not in self.storage:
            async with self.connection.lock:
                cursor = await self.connection.conn.execute(
                    "SELECT state, context FROM order_prompts WHERE storage_key = ?", (self._key(key),),
                )
                row = await cursor.fetchone()
            if row and row[0] in _PERSISTED_FIELDS:
                await super().set_data(key, json.loads(row[1]))
                await super().set_state(key, row[0])
        return await super().get_state(key)

    async def set_state(self, key, state=None):
        await super().set_state(key, state)
        await self._checkpoint(key)

    async def set_data(self, key, data):
        await super().set_data(key, data)
        await self._checkpoint(key)

    async def _checkpoint(self, key):
        state = await super().get_state(key)
        fields = _PERSISTED_FIELDS.get(state, ())
        context = await super().get_data(key)
        async with self.connection.lock:
            if fields and all(type(context.get(field)) is int for field in fields):
                await self.connection.conn.execute("""
                    INSERT INTO order_prompts (storage_key, state, context) VALUES (?, ?, ?)
                    ON CONFLICT(storage_key) DO UPDATE SET state = excluded.state, context = excluded.context
                """, (self._key(key), state, json.dumps({field: context[field] for field in fields})))
            else:
                await self.connection.conn.execute("DELETE FROM order_prompts WHERE storage_key = ?", (self._key(key),))
            await self.connection.conn.commit()
