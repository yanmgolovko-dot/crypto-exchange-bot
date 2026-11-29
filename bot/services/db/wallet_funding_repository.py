"""Подтверждённые закупки и пополнения кошельков."""

from dataclasses import dataclass
from decimal import Decimal

from .base import BaseRepository, db_retry
from bot.services.wallet_funding import received_cost_kopecks
from bot.utils.tx_validator import validate_tx_hash


@dataclass(frozen=True)
class WalletFunding:
    wallet_id: int
    coin: str
    rub_kopecks: int
    usdt_units: int
    bought_units: int
    bybit_debit: int
    kucoin_credit: int
    kucoin_debit: int
    wallet_credit: int
    tx_hash: str

    @property
    def credited_cost(self) -> int:
        return received_cost_kopecks(
            self.rub_kopecks, self.bought_units, self.bybit_debit,
            self.kucoin_credit, self.kucoin_debit, self.wallet_credit,
        )


class WalletFundingRepository(BaseRepository):
    @db_retry()
    async def record(self, funding: WalletFunding, admin_id: int) -> int | None:
        cost = funding.credited_cost
        tx_hash = funding.tx_hash.strip().lower()
        valid, error = validate_tx_hash(funding.coin, tx_hash)
        if funding.coin not in {"BTC", "LTC"} or not valid or funding.rub_kopecks <= 0 or funding.usdt_units <= 0:
            raise ValueError(error or "Некорректная закупка.")

        async with self.lock:
            try:
                cursor = await self.conn.execute(
                    """
                    INSERT INTO wallet_fundings (
                        wallet_id, coin, rub_kopecks, usdt_units, bought_units, bybit_debit,
                        kucoin_credit, kucoin_debit, wallet_credit, credited_cost_kopecks,
                        tx_hash, created_by
                    )
                    SELECT id, crypto_type, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?
                    FROM exchange_wallets WHERE id = ? AND crypto_type = ? AND is_active = 1
                    ON CONFLICT(wallet_id, tx_hash) DO NOTHING
                    RETURNING id
                    """,
                    (
                        funding.rub_kopecks, funding.usdt_units, funding.bought_units,
                        funding.bybit_debit, funding.kucoin_credit, funding.kucoin_debit,
                        funding.wallet_credit, cost, tx_hash, admin_id, funding.wallet_id, funding.coin,
                    ),
                )
                row = await cursor.fetchone()
                await cursor.close()
                await self.conn.commit()
            except BaseException:
                await self.conn.rollback()
                raise
        return row[0] if row else None

    async def latest_unit_cost_rub(self, coin: str) -> Decimal | None:
        async with self.lock:
            cursor = await self.conn.execute(
                """
                SELECT credited_cost_kopecks, wallet_credit FROM wallet_fundings
                WHERE coin = ? AND credited_cost_kopecks > 0
                ORDER BY id DESC LIMIT 1
                """, (coin,),
            )
            row = await cursor.fetchone()
        return Decimal(row[0]).scaleb(6) / row[1] if row else None

    async def list_recent(self):
        async with self.lock:
            cursor = await self.conn.execute(
                """
                SELECT id, coin, wallet_credit, credited_cost_kopecks, created_at
                FROM wallet_fundings ORDER BY id DESC LIMIT 10
                """
            )
            return await cursor.fetchall()

    async def get(self, funding_id: int):
        async with self.lock:
            cursor = await self.conn.execute(
                """
                SELECT id, wallet_id, coin, rub_kopecks, usdt_units, bought_units, bybit_debit,
                       kucoin_credit, kucoin_debit, wallet_credit, credited_cost_kopecks,
                       tx_hash, created_by, created_at
                FROM wallet_fundings WHERE id = ?
                """, (funding_id,),
            )
            row = await cursor.fetchone()
            return dict(zip((column[0] for column in cursor.description), row)) if row else None

    async def totals(self):
        async with self.lock:
            cursor = await self.conn.execute(
                """
                SELECT coin, SUM(wallet_credit), SUM(credited_cost_kopecks),
                       SUM(bybit_debit-kucoin_credit), SUM(kucoin_debit-wallet_credit)
                FROM wallet_fundings GROUP BY coin ORDER BY coin
                """
            )
            return await cursor.fetchall()
