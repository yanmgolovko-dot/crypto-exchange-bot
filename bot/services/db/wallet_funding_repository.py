"""Подтверждённые закупки и пополнения кошельков."""

from dataclasses import dataclass
from decimal import Decimal, ROUND_HALF_UP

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
    net_only: bool = False

    @property
    def credited_cost(self) -> int:
        return received_cost_kopecks(
            self.rub_kopecks, self.bought_units, self.bybit_debit,
            self.kucoin_credit, self.kucoin_debit, self.wallet_credit,
        )


class WalletFundingRepository(BaseRepository):
    @db_retry()
    async def record(self, funding: WalletFunding, admin_id: int, *, order_id: int | None = None,
                     expected_procurement_stage: int | None = None) -> int | None:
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
                        tx_hash, created_by, net_only
                    )
                    SELECT id, crypto_type, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?
                    FROM exchange_wallets WHERE id = ? AND crypto_type = ? AND is_active = 1
                    ON CONFLICT(wallet_id, tx_hash) DO NOTHING
                    RETURNING id
                    """,
                    (
                        funding.rub_kopecks, funding.usdt_units, funding.bought_units,
                        funding.bybit_debit, funding.kucoin_credit, funding.kucoin_debit,
                        funding.wallet_credit, cost, tx_hash, admin_id, funding.net_only, funding.wallet_id, funding.coin,
                    ),
                )
                row = await cursor.fetchone()
                await cursor.close()
                if row and order_id is not None:
                    await self._allocate(row[0], order_id, admin_id)
                if row and expected_procurement_stage is not None:
                    completed = await self.conn.execute(
                        """
                        UPDATE order_procurements SET stage = stage + 1
                        WHERE order_id = ? AND stage = ? AND operator_id = ?
                          AND EXISTS (SELECT 1 FROM exchange_orders WHERE id = ? AND status = 'paid')
                        """, (order_id, expected_procurement_stage, admin_id, order_id),
                    )
                    if completed.rowcount != 1:
                        raise ValueError("Этап закупки изменился. Откройте актуальную форму.")
                await self.conn.commit()
            except BaseException:
                await self.conn.rollback()
                raise
        return row[0] if row else None

    async def _allocate(self, funding_id: int, order_id: int, admin_id: int) -> None:
        cursor = await self.conn.execute(
            """
            SELECT o.amount_crypto, o.network_fee_crypto, f.wallet_credit, f.credited_cost_kopecks,
                   COALESCE(SUM(a.coin_units + a.network_units), 0),
                   COALESCE(SUM(a.coin_cost_kopecks + a.network_cost_kopecks), 0)
            FROM exchange_orders AS o
            JOIN wallet_fundings AS f ON f.id = ? AND f.coin = o.crypto_type
            LEFT JOIN order_funding_allocations AS a ON a.funding_id = f.id
            WHERE o.id = ? AND COALESCE(o.order_type, 'shop') = 'shop'
              AND (o.fulfillment_mode = 'standard' OR (o.fulfillment_mode='express' AND f.wallet_id=o.reserve_wallet_id))
              AND (o.payout_wallet_id IS NULL OR o.payout_wallet_id=f.wallet_id)
              AND o.status IN ('paid', 'processing', 'completed')
              AND NOT EXISTS (SELECT 1 FROM order_funding_allocations WHERE order_id = o.id)
              AND NOT EXISTS (SELECT 1 FROM financial_records WHERE order_id = o.id AND category = 'staff_payout')
            GROUP BY o.id, f.id
            """, (funding_id, order_id),
        )
        row = await cursor.fetchone()
        if row is None:
            raise ValueError("Закупка и заявка должны быть одной валюты. Проверьте статус и наличие привязки.")

        amount, network_fee, credited, batch_cost, used, used_cost = row
        coin_units = round(amount * 100_000_000)
        network_units = round((network_fee or 0) * 100_000_000)
        total_units = coin_units + network_units
        if total_units <= 0 or used + total_units > credited:
            raise ValueError("В этой партии не хватает свободного объёма на заявку и сетевой сбор.")

        cumulative = Decimal(batch_cost) * (used + total_units) / credited
        total_cost = int(cumulative.quantize(Decimal("1"), rounding=ROUND_HALF_UP)) - used_cost
        network_cost = int((Decimal(total_cost) * network_units / total_units).quantize(Decimal("1"), rounding=ROUND_HALF_UP))
        await self.conn.execute(
            """
            INSERT INTO order_funding_allocations
                (order_id, funding_id, coin_units, network_units, coin_cost_kopecks, network_cost_kopecks, created_by)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """, (order_id, funding_id, coin_units, network_units, total_cost - network_cost, network_cost, admin_id),
        )

    @db_retry()
    async def allocate(self, funding_id: int, order_id: int, admin_id: int) -> None:
        async with self.lock:
            await self.conn.execute("BEGIN IMMEDIATE")
            try:
                await self._allocate(funding_id, order_id, admin_id)
                await self.conn.commit()
            except BaseException:
                await self.conn.rollback()
                raise

    async def available_for_order(self, order_id: int):
        async with self.lock:
            cursor = await self.conn.execute(
                """
                SELECT f.id, f.wallet_credit - COALESCE(SUM(a.coin_units + a.network_units), 0)
                FROM wallet_fundings AS f
                JOIN exchange_orders AS o ON o.id = ? AND o.crypto_type = f.coin
                LEFT JOIN order_funding_allocations AS a ON a.funding_id = f.id
                WHERE (o.fulfillment_mode='standard' OR f.wallet_id=o.reserve_wallet_id)
                  AND (o.payout_wallet_id IS NULL OR f.wallet_id=o.payout_wallet_id)
                GROUP BY f.id
                HAVING f.wallet_credit - COALESCE(SUM(a.coin_units + a.network_units), 0) >=
                    ROUND(o.amount_crypto * 100000000) + ROUND(COALESCE(o.network_fee_crypto, 0) * 100000000)
                ORDER BY f.id DESC LIMIT 8
                """, (order_id,),
            )
            return await cursor.fetchall()

    async def get_order_cost(self, order_id: int):
        async with self.lock:
            cursor = await self.conn.execute(
                """
                SELECT a.funding_id, a.coin_cost_kopecks, a.network_cost_kopecks,
                       COALESCE((SELECT SUM(amount) FROM financial_records
                                 WHERE order_id = a.order_id AND category = 'referral_payment'), 0)
                FROM order_funding_allocations AS a WHERE a.order_id = ?
                """, (order_id,),
            )
            return await cursor.fetchone()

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
                       tx_hash, created_by, created_at, net_only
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
