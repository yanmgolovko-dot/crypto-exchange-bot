"""Ledger for distributing realized exchange margin among designated funds."""

from decimal import Decimal, ROUND_HALF_UP

from .base import BaseRepository
from bot.services.validator import validate_crypto_address
from bot.utils.tx_validator import validate_tx_hash

FUNDS = {
    "hosting": ("Хостинг", 20),
    "growth": ("Развитие", 30),
    "operators": ("Выплаты операторам", 30),
    "reserve": ("Резерв", 20),
}


def _kopecks(rubles):
    return int((Decimal(str(rubles)) * 100).quantize(Decimal("1"), rounding=ROUND_HALF_UP))


def split_kopecks(amount: int, shares: list[int]) -> list[int]:
    quotients = [divmod(amount * share, 100) for share in shares]
    result = [quotient for quotient, _ in quotients]
    by_remainder = sorted(range(len(result)), key=lambda i: -quotients[i][1])
    for i in by_remainder[:amount - sum(result)]:
        result[i] += 1
    return result


class FundsRepository(BaseRepository):
    async def set_shares(self, shares: list[int]) -> None:
        if len(shares) != len(FUNDS) or any(not 0 <= share <= 100 for share in shares) or sum(shares) != 100:
            raise ValueError("Введите четыре целых процента. Сумма должна быть 100%.")
        async with self.lock:
            try:
                await self.conn.executemany(
                    "UPDATE treasury_funds SET share = ? WHERE code = ?",
                    zip(shares, FUNDS),
                )
                await self.conn.commit()
            except BaseException:
                await self.conn.rollback()
                raise

    async def set_wallet(self, code: str, coin: str, address: str) -> None:
        if code not in FUNDS or coin not in {"BTC", "LTC"} or not validate_crypto_address(address, coin):
            raise ValueError("Проверьте валюту и адрес кошелька.")
        async with self.lock:
            try:
                cursor = await self.conn.execute("""
                    UPDATE treasury_funds SET coin = ?, address = ?
                    WHERE code = ?
                      AND NOT EXISTS (SELECT 1 FROM treasury_funds WHERE code != ? AND address = ?)
                      AND NOT EXISTS (SELECT 1 FROM exchange_wallets WHERE address = ?)
                """, (coin, address, code, code, address, address))
                if cursor.rowcount != 1:
                    raise ValueError("Этот адрес уже используется другим фондом или рабочим кошельком.")
                await self.conn.commit()
            except BaseException:
                await self.conn.rollback()
                raise

    async def enable(self) -> bool:
        async with self.lock:
            cursor = await self.conn.execute("""
                INSERT OR IGNORE INTO system_settings (key, value)
                SELECT 'treasury_started_after_order', COALESCE(MAX(id), 0) FROM exchange_orders
            """)
            await self.conn.commit()
            return cursor.rowcount == 1

    async def overview(self):
        async with self.lock:
            enabled = await self.conn.execute(
                "SELECT value FROM system_settings WHERE key = 'treasury_started_after_order'"
            )
            setting = await enabled.fetchone()
            missing = await self._reconcile(int(setting[0])) if setting else 0
            rows = await self._balances()
            return setting is not None, rows, missing

    async def _balances(self):
        cursor = await self.conn.execute("""
            SELECT f.code, f.share, f.coin, f.address,
              COALESCE((SELECT SUM(a.kopecks) FROM treasury_accruals a WHERE a.fund_code = f.code
                AND NOT EXISTS (SELECT 1 FROM financial_records x
                    WHERE x.order_id = a.order_id AND x.category = 'staff_payout')), 0),
              COALESCE((SELECT SUM(p.kopecks) FROM treasury_payouts p WHERE p.fund_code = f.code), 0)
            FROM treasury_funds f
        """)
        return {row[0]: tuple(row[1:]) for row in await cursor.fetchall()}

    async def _reconcile(self, after_order: int):
        try:
            shares_cursor = await self.conn.execute("SELECT code, share FROM treasury_funds")
            shares = dict((row[0], row[1]) for row in await shares_cursor.fetchall())
            cursor = await self.conn.execute("""
                SELECT o.id, o.amount_rub, a.coin_cost_kopecks, a.network_cost_kopecks,
                       COALESCE((SELECT SUM(f.amount) FROM financial_records f
                          WHERE f.order_id = o.id AND f.record_type = 'expense' AND f.currency = 'RUB'
                            AND f.category NOT IN ('network_fee_expense', 'staff_payout')), 0)
                FROM exchange_orders o
                LEFT JOIN order_funding_allocations a ON a.order_id = o.id
                WHERE o.id > ? AND o.status = 'completed'
                  AND NOT EXISTS (SELECT 1 FROM treasury_accruals t WHERE t.order_id = o.id)
                  AND NOT EXISTS (SELECT 1 FROM financial_records f WHERE f.order_id = o.id AND f.category = 'staff_payout')
                ORDER BY o.id
            """, (after_order,))
            missing = 0
            for order_id, paid_rub, coin_cost, network_cost, expenses in await cursor.fetchall():
                if coin_cost is None:
                    missing += 1
                    continue
                profit = max(0, _kopecks(paid_rub) - coin_cost - network_cost - _kopecks(expenses))
                parts = split_kopecks(profit, [shares[code] for code in FUNDS])
                await self.conn.executemany("""
                    INSERT OR IGNORE INTO treasury_accruals (order_id, fund_code, kopecks) VALUES (?, ?, ?)
                """, ((order_id, code, amount) for code, amount in zip(FUNDS, parts)))
            await self.conn.commit()
            return missing
        except BaseException:
            await self.conn.rollback()
            raise

    async def record_payout(self, code, coin, address, kopecks, coin_units, tx_hash, admin_id):
        tx_hash = tx_hash.strip().lower()
        if code not in FUNDS or kopecks <= 0 or coin_units <= 0 or not validate_tx_hash(coin, tx_hash)[0]:
            raise ValueError("Проверьте сумму и хеш перевода.")
        async with self.lock:
            try:
                await self.conn.execute("BEGIN IMMEDIATE")
                _, configured_coin, configured_address, accrued, spent = (await self._balances())[code]
                if (coin, address) != (configured_coin, configured_address) or not configured_address:
                    raise ValueError("Адрес фонда изменился. Откройте карточку заново.")
                if kopecks > accrued - spent:
                    raise ValueError("Сумма превышает учётный остаток фонда.")
                cursor = await self.conn.execute("""
                    INSERT INTO treasury_payouts (fund_code, coin, address, kopecks, coin_units, tx_hash, admin_id)
                    VALUES (?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(coin, tx_hash) DO NOTHING
                """, (code, coin, address, kopecks, coin_units, tx_hash, admin_id))
                if cursor.rowcount != 1:
                    raise ValueError("Перевод с таким хешем уже учтён.")
                await self.conn.commit()
            except BaseException:
                await self.conn.rollback()
                raise
