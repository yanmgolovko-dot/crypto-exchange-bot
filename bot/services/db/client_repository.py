"""Private Telegram state. Only the current keyboard is actionable."""

import base64
import hashlib
import hmac
import json
from functools import lru_cache

from cryptography.fernet import Fernet, InvalidToken

from bot.config.settings import config
from .base import BaseRepository


@lru_cache(maxsize=1)
def _cipher():
    # Key separation from wallet encryption. Rotating the bot token must not lose addresses.
    import os

    salt = os.environ.get("ENCRYPTION_SALT")
    if (
        not salt
        or not config.ENCRYPTION_KEY
        or config.ENCRYPTION_KEY == "default-insecure-key-change-in-production"
    ):
        raise RuntimeError("Set ENCRYPTION_KEY and ENCRYPTION_SALT for private client state")
    key = hashlib.pbkdf2_hmac(
        "sha256", config.ENCRYPTION_KEY.encode(), b"grand715:client:v1:" + salt.encode(), 240000
    )
    return Fernet(base64.urlsafe_b64encode(key))


def sealed(owner, value):
    return _cipher().encrypt(json.dumps([owner, value], allow_nan=False).encode())


def opened(owner, value):
    stored, payload = json.loads(_cipher().decrypt(value))
    if stored != owner:
        raise InvalidToken
    return payload


class ClientRepository(BaseRepository):
    async def load(self, bot_id, uid):
        async with self.lock:
            row = await (
                await self.conn.execute(
                    "SELECT payload FROM client_panels WHERE bot_id=? AND user_id=?", (bot_id, uid)
                )
            ).fetchone()
        if row:
            return opened([bot_id, uid], row[0])
        return {}

    async def save(self, bot_id, uid, data):
        payload = sealed([bot_id, uid], data)
        async with self.lock:
            await self.conn.execute(
                """
                INSERT INTO client_panels(bot_id,user_id,watch_id,payload) VALUES(?,?,?,?)
                ON CONFLICT(bot_id,user_id) DO UPDATE SET watch_id=excluded.watch_id,
                    payload=excluded.payload, updated_at=CURRENT_TIMESTAMP
            """,
                (bot_id, uid, data.get("watch"), payload),
            )
            await self.conn.commit()

    async def watches(self, bot_id):
        async with self.lock:
            return await (
                await self.conn.execute(
                    """
                SELECT user_id,watch_id FROM client_panels WHERE bot_id=? AND watch_id IS NOT NULL
            """,
                    (bot_id,),
                )
            ).fetchall()

    async def submitted(self, uid, key):
        async with self.lock:
            row = await (
                await self.conn.execute(
                    "SELECT order_id FROM client_submissions WHERE user_id=? AND request_id=?", (uid, key)
                )
            ).fetchone()
        return row[0] if row else None

    async def addresses(self, uid, coin=None):
        async with self.lock:
            rows = await (
                await self.conn.execute(
                    """
                SELECT id,coin,address FROM client_addresses WHERE user_id=? ORDER BY id DESC
            """,
                    (uid,),
                )
            ).fetchall()
        return {
            key: (asset, opened([uid, asset], value))
            for key, asset, value in rows
            if coin is None or coin == asset
        }

    async def add_address(self, uid, coin, address):
        token = hmac.digest(config.ENCRYPTION_KEY.encode(), f"{uid}:{coin}:{address}".encode(), "sha256")
        async with self.lock:
            result = await self.conn.execute(
                """
                INSERT OR IGNORE INTO client_addresses(user_id,coin,address,digest)
                SELECT ?,?,?,? WHERE (SELECT COUNT(*) FROM client_addresses WHERE user_id=?) < 12
            """,
                (uid, coin, sealed([uid, coin], address), token, uid),
            )
            await self.conn.commit()
            return result.rowcount == 1

    async def forget(self, uid, key):
        async with self.lock:
            await self.conn.execute("DELETE FROM client_addresses WHERE user_id=? AND id=?", (uid, key))
            await self.conn.commit()
