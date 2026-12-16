"""Owner reports, independent bank verification and bounded operator execution.

Money is stored in kopecks, crypto in 1e-8 units. Historical sales without
allocation have NULL cost and cannot contribute fictitious realized profit.
"""

import hashlib
import json
import re
from decimal import Decimal, ROUND_HALF_UP

from bot.config.settings import config
from .desk_repository import DeskRepository


def create_operations_tables(c):
    c.execute("""CREATE TABLE IF NOT EXISTS ops_receipts (
        order_id INTEGER PRIMARY KEY REFERENCES exchange_orders(id), checker INTEGER NOT NULL,
        reference TEXT NOT NULL UNIQUE, active INTEGER NOT NULL DEFAULT 1, amount INTEGER NOT NULL CHECK(amount>0),
        fingerprint TEXT NOT NULL, verified_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP)""")
    c.execute("""CREATE TABLE IF NOT EXISTS ops_terms (
        uid INTEGER PRIMARY KEY, single_cap INTEGER NOT NULL, shift_cap INTEGER NOT NULL,
        base INTEGER NOT NULL, piece INTEGER NOT NULL, share INTEGER NOT NULL, revision INTEGER NOT NULL)""")
    c.execute("""CREATE TABLE IF NOT EXISTS ops_shifts (
        id INTEGER PRIMARY KEY, uid INTEGER NOT NULL, opened TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
        closed TEXT, base INTEGER NOT NULL, piece INTEGER NOT NULL, share INTEGER NOT NULL,
        paid INTEGER, paid_at TEXT, paid_by INTEGER)""")
    c.execute("CREATE UNIQUE INDEX IF NOT EXISTS ops_active ON ops_shifts(uid) WHERE closed IS NULL")
    c.execute("""CREATE TABLE IF NOT EXISTS ops_runs (
        order_id INTEGER PRIMARY KEY REFERENCES exchange_orders(id),
        shift_id INTEGER NOT NULL REFERENCES ops_shifts(id),
        started TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP, wallet_id INTEGER NOT NULL,
        amount INTEGER NOT NULL, fingerprint TEXT NOT NULL)""")
    c.execute("""CREATE TABLE IF NOT EXISTS ops_cash (
        id INTEGER PRIMARY KEY, balance INTEGER NOT NULL CHECK(balance>=0),
        actor INTEGER NOT NULL, recorded TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP)""")
    c.execute("""CREATE VIEW IF NOT EXISTS ops_sales AS
        WITH costs AS (
          SELECT order_id,
            SUM(CASE WHEN category='staff_payout' THEN 1 ELSE 0 END) staff,
            SUM(CASE WHEN category NOT IN ('staff_payout','network_fee_expense')
                THEN CAST(ROUND(amount*100) AS INTEGER) ELSE 0 END) other
          FROM financial_records WHERE currency='RUB' AND record_type='expense' AND order_id IS NOT NULL
          GROUP BY order_id
        ), details AS (
          SELECT o.id,COALESCE(o.public_order_number,o.id) num,o.crypto_type coin,o.status,
                 o.created_at,o.completed_at,o.admin_checked_by operator,
                 CAST(ROUND(o.amount_rub*100) AS INTEGER) revenue,
                 a.funding_id,a.coin_cost_kopecks principal,a.network_cost_kopecks network,
                 COALESCE(c.other,0) other, COALESCE(c.staff,0) staff,
                 r.shift_id,s.uid,s.piece,s.share
          FROM exchange_orders o
          LEFT JOIN order_funding_allocations a ON a.order_id=o.id
          LEFT JOIN costs c ON c.order_id=o.id
          LEFT JOIN ops_runs r ON r.order_id=o.id LEFT JOIN ops_shifts s ON s.id=r.shift_id
          WHERE COALESCE(o.order_type,'shop')='shop' AND o.crypto_type IN ('BTC','LTC')
        ), margins AS (
          SELECT *, revenue-principal-network-other AS margin FROM details
        )
        SELECT *,CASE WHEN shift_id IS NOT NULL AND status='completed' AND staff=0
                       THEN piece+CAST(ROUND(MAX(0,COALESCE(margin,0))*share/10000.0) AS INTEGER)
                       ELSE 0 END wage FROM margins""")
    c.execute("""CREATE VIEW IF NOT EXISTS ops_payroll AS
        SELECT s.id,s.uid,s.opened,s.closed,s.paid,s.paid_at,
            COUNT(CASE WHEN v.status='completed' THEN 1 END) completed,
            COALESCE(SUM(CASE WHEN v.status='completed' THEN v.revenue ELSE 0 END),0) volume,
            COALESCE(SUM(CASE WHEN v.status='completed' THEN v.margin ELSE 0 END),0) margin,
            COALESCE(SUM(v.wage),0) variable,
            CASE WHEN s.closed IS NOT NULL AND COUNT(CASE WHEN v.status='completed' THEN 1 END)>0
                 THEN s.base ELSE 0 END fixed,
            COUNT(CASE WHEN v.status='processing' THEN 1 END) pending
        FROM ops_shifts s LEFT JOIN ops_sales v ON v.shift_id=s.id GROUP BY s.id""")


def cents(value):
    return int((Decimal(str(value)) * 100).quantize(Decimal(1), rounding=ROUND_HALF_UP))


def fingerprint(order):
    data = (
        order.id,
        order.user_id,
        order.amount_rub,
        order.amount_crypto,
        order.crypto_type,
        order.crypto_address,
        order.network,
        order.network_fee_crypto,
        order.fulfillment_mode,
        order.reserve_wallet_id,
        order.manual_payment_details,
        order.bank_receipt,
    )
    return hashlib.sha256(json.dumps(data).encode()).hexdigest()


def bank_reference(text):
    value = re.sub(r"\s+", "", text).casefold()
    if not re.fullmatch(r"[\w./:-]{5,96}", value):
        raise ValueError("Нужен уникальный номер операции из выписки, от 5 до 96 знаков.")
    return hashlib.sha256(value.encode()).hexdigest()


async def one(c, sql, args=()):
    return await (await c.execute(sql, args)).fetchone()


async def config_value(c, key, default="0"):
    row = await one(c, "SELECT value FROM system_settings WHERE key=?", (key,))
    return row[0] if row else default


async def shift_change(c, uid, on):
    if on:
        await c.execute(
            """INSERT OR IGNORE INTO ops_shifts(uid,base,piece,share)
            SELECT t.uid,t.base,t.piece,t.share FROM ops_terms t
            JOIN desk_staff s ON s.uid=t.uid JOIN admins a ON a.user_id=t.uid
            WHERE t.uid=? AND s.role='operator' AND t.single_cap>0""",
            (uid,),
        )
    else:
        await c.execute(
            "UPDATE ops_shifts SET closed=CURRENT_TIMESTAMP WHERE closed IS NULL AND uid=?", (uid,)
        )


class OperationsRepository(DeskRepository):
    async def query(self, sql, args=()):
        async with self.lock:
            cursor = await self.conn.execute(sql, args)
            fields = [f[0] for f in cursor.description]
            return [dict(zip(fields, row)) for row in await cursor.fetchall()]

    async def report(self, days):
        if days not in (0, 1, 7, 30):
            raise ValueError("Неизвестный период.")
        # Calendar dates in Moscow. Day 1 is today.
        start = (
            "0001-01-01"
            if not days
            else (
                await self.rows(
                    "SELECT datetime(date('now','+3 hours',?),'-3 hours')", (f"-{days - 1} days",)
                )
            )[0][0]
        )
        result = (
            await self.query(
                """SELECT COUNT(*) deals,COUNT(funding_id) known,
                COALESCE(SUM(revenue),0) turnover,
                COALESCE(SUM(CASE WHEN funding_id IS NOT NULL THEN revenue END),0) matched,
                COALESCE(SUM(principal),0) principal,COALESCE(SUM(network),0) network,
                COALESCE(SUM(CASE WHEN funding_id IS NOT NULL THEN other END),0) other,
                COALESCE(SUM(margin),0) margin,COALESCE(SUM(wage),0) wages,
                COUNT(CASE WHEN margin<0 THEN 1 END) losses
            FROM ops_sales WHERE completed_at>=? AND status='completed' AND staff=0""",
                (start,),
            )
        )[0]
        extra = (
            await self.query(
                """SELECT
            COALESCE(SUM(CASE WHEN category='staff_payout' THEN ROUND(amount*100) END),0) legacy,
            COALESCE(SUM(CASE WHEN order_id IS NULL AND category NOT IN
              ('staff_payout','network_fee_expense') THEN ROUND(amount*100) END),0) expenses
            FROM financial_records WHERE record_type='expense' AND currency='RUB' AND created_at>=?""",
                (start,),
            )
        )[0]
        result.update(extra)
        result["fixed"] = (
            await self.rows("SELECT COALESCE(SUM(fixed),0) FROM ops_payroll WHERE closed>=?", (start,))
        )[0][0]
        result["net"] = result["margin"] - sum(result[k] for k in ("wages", "fixed", "expenses", "legacy"))
        result["start"] = start
        result["cancelled"] = (
            await self.rows(
                """SELECT count(*) FROM ops_sales
            WHERE status IN ('cancelled','expired') AND created_at>=?""",
                (start,),
            )
        )[0][0]
        return result

    async def reconciliation(self):
        findings = []
        for (
            table,
            _,
            target,
            total,
        ) in await self.rows("""SELECT "table",0,parent,COUNT(*) FROM pragma_foreign_key_check
                                                        GROUP BY "table",parent"""):
            findings.append((0, f"{table} → {target} · отсутствуют связи ({total})"))
        checks = [
            ("Закупка у отменённой заявки", "status IN ('expired','cancelled') AND funding_id IS NOT NULL"),
            ("Убыток", "status='completed' AND margin<0 AND staff=0"),
            ("Нужна сверка отправки", "status='processing'"),
            ("Нет себестоимости", "status='completed' AND funding_id IS NULL AND staff=0"),
        ]
        for label, condition in checks:
            for oid, num, coin in await self.rows(
                f"SELECT id,num,coin FROM ops_sales WHERE {condition} ORDER BY id DESC"
            ):
                findings.append((oid, f"№{num} · {coin} · {label}"))
        for oid, num in await self.rows("""SELECT id,COALESCE(public_order_number,id) FROM exchange_orders
                 WHERE status='completed' AND COALESCE(order_type,'shop')='shop' AND (COALESCE(tx_hash,'')=''
                  OR LOWER(tx_hash) IN (SELECT LOWER(tx_hash) FROM exchange_orders
                     WHERE status='completed' AND tx_hash IS NOT NULL GROUP BY LOWER(tx_hash) HAVING COUNT(*)>1))"""):
            findings.append((oid, f"№{num} · отсутствует или повторяется хеш"))
        return findings

    async def reserves(self):
        return await self.query("""SELECT w.id,w.crypto_type coin,w.is_active,
            w.confirmed_reserve_units units,w.confirmed_reserve_at checked,
            w.confirmed_reserve_at>=datetime('now','-2 minutes') fresh,
            COALESCE((SELECT SUM(CASE WHEN o.reserve_wallet_id=w.id THEN o.reserve_units
              ELSE ROUND((o.amount_crypto+COALESCE(o.network_fee_crypto,0))*100000000) END)
              FROM exchange_orders o WHERE o.status IN ('pending','paid','processing')
              AND (o.reserve_wallet_id=w.id OR (o.payout_wallet_id=w.id AND o.status='processing'))),0) held,
            COALESCE((SELECT SUM(f.wallet_credit-COALESCE((SELECT SUM(a.coin_units+a.network_units)
              FROM order_funding_allocations a WHERE a.funding_id=f.id),0))
              FROM wallet_fundings f WHERE f.wallet_id=w.id),0) unallocated
            FROM exchange_wallets w WHERE w.crypto_type IN ('BTC','LTC') ORDER BY w.crypto_type,w.id""")

    async def save_cash(self, uid, amount, previous):
        async with self.write() as c:
            await self._owner(c, uid)
            last = (await one(c, "SELECT COALESCE(MAX(id),0) FROM ops_cash"))[0]
            if last != previous or not 0 <= amount <= 10**14:
                raise ValueError("Остаток изменился или сумма недопустима.")
            await c.execute("INSERT INTO ops_cash(actor,balance) VALUES(?,?)", (uid, amount))
            await self._record(uid, "settings", 0, "Сверен рублёвый остаток")

    async def _owner(self, c, uid):
        if uid not in config.ADMIN_IDS or await one(
            c, "SELECT 1 FROM desk_staff WHERE uid=? AND working=0", (uid,)
        ):
            raise ValueError("Нужен владелец на смене.")

    async def configure(self, uid, key, old, new):
        options = {"ops_mode": {"normal", "night", "closed"}, "ops_stop": {"0", "1"}}
        if key in options:
            if new not in options[key]:
                raise ValueError("Недопустимый режим.")
        elif key in ("ops_night_max", "ops_min_profit"):
            if not new.isdecimal() or int(new) > 10**12:
                raise ValueError("Проверьте сумму.")
        elif key in ("ops_btc_batch", "ops_ltc_batch"):
            if new != "0":
                rub, usdt, extra = map(int, new.split(","))
                if not (0 < rub <= 10**12 and 0 < usdt <= 10**16 and 0 <= extra <= rub):
                    raise ValueError("Проверьте стоимость партии.")
        else:
            raise ValueError("Неизвестная настройка.")
        async with self.write() as c:
            await self._owner(c, uid)
            if await config_value(c, key, "normal" if key == "ops_mode" else "0") != old:
                raise ValueError("Значение изменилось. Обновите панель.")
            if key == "ops_mode" and new == "night" and not int(await config_value(c, "ops_night_max")):
                raise ValueError("Сначала укажите ночной лимит заявки.")
            await c.execute(
                """INSERT INTO system_settings(key,value,updated_by,updated_at) VALUES(?,?,?,CURRENT_TIMESTAMP)
                ON CONFLICT(key) DO UPDATE SET value=excluded.value,updated_by=excluded.updated_by,
                updated_at=CURRENT_TIMESTAMP""",
                (key, new, uid),
            )
            await self._record(uid, "settings", 0, f"{key} · {old} → {new}")

    async def terms(self, uid):
        rows = await self.rows(
            "SELECT single_cap,shift_cap,base,piece,share,revision FROM ops_terms WHERE uid=?", (uid,)
        )
        return tuple(rows[0]) if rows else (0, 0, 0, 0, 0, 0)

    async def set_terms(self, owner, uid, revision, values):
        single, limit, base, piece, share = values
        if not (
            0 <= single <= limit <= 10**12
            and 0 <= base <= 10**10
            and 0 <= piece <= 10**10
            and 0 <= share <= 10000
        ):
            raise ValueError("Проверьте лимиты, суммы и процент.")
        async with self.write() as c:
            await self._owner(c, owner)
            if uid in config.ADMIN_IDS or not await one(
                c,
                """SELECT 1 FROM desk_staff s JOIN admins a
                ON a.user_id=s.uid WHERE s.uid=? AND s.role='operator'""",
                (uid,),
            ):
                raise ValueError("Сначала назначьте роль оператора.")
            row = await one(c, "SELECT revision FROM ops_terms WHERE uid=?", (uid,))
            if (row[0] if row else 0) != revision:
                raise ValueError("Условия уже изменились.")
            await c.execute(
                """INSERT INTO ops_terms VALUES(?,?,?,?,?,?,?) ON CONFLICT(uid) DO UPDATE SET
                single_cap=excluded.single_cap,shift_cap=excluded.shift_cap,base=excluded.base,
                piece=excluded.piece,share=excluded.share,revision=excluded.revision""",
                (uid, *values, revision + 1),
            )
            await c.execute("UPDATE desk_panels SET buttons='{}' WHERE uid=?", (uid,))
            await self._record(owner, "staff", uid, "Лимиты и оплата оператора изменены")

    async def pay_shift(self, owner, sid, expected):
        async with self.write() as c:
            await self._owner(c, owner)
            row = await one(
                c,
                """SELECT uid,fixed+variable FROM ops_payroll
                WHERE id=? AND closed IS NOT NULL AND paid IS NULL AND pending=0""",
                (sid,),
            )
            if not row or expected <= 0 or row[1] != expected:
                raise ValueError("Смена уже оплачена или сумма изменилась.")
            await c.execute(
                "UPDATE ops_shifts SET paid=?,paid_at=CURRENT_TIMESTAMP,paid_by=? WHERE id=?",
                (expected, owner, sid),
            )
            await self._record(
                owner, "staff", row[0], f"Отмечена выплата за смену №{sid} · {expected / 100:.2f} ₽"
            )

    async def verify_payment(self, actor, order, amount, digest):
        from .order_repository import Order

        async with self.write() as c:
            checker = await one(
                c,
                """SELECT COALESCE(s.role,'admin'),COALESCE(s.working,1),a.user_id
                 FROM (SELECT ? uid) me LEFT JOIN desk_staff s ON s.uid=me.uid
                 LEFT JOIN admins a ON a.user_id=me.uid""",
                (actor,),
            )
            if not checker[1] or (
                actor not in config.ADMIN_IDS and (not checker[2] or checker[0] != "admin")
            ):
                raise ValueError("Подтверждать поступление может владелец или администратор на смене.")
            cursor = await c.execute("SELECT * FROM exchange_orders WHERE id=?", (order.id,))
            row = await cursor.fetchone()
            if not row:
                raise ValueError("Заявка не найдена.")
            current = Order(**dict(zip([k[0] for k in cursor.description], row)))
            if (
                current.status != "paid"
                or current.order_type not in ("shop", None)
                or current.user_id == actor
                or amount != cents(current.amount_rub)
                or fingerprint(order) != fingerprint(current)
                or await one(
                    c, "SELECT 1 FROM desk_cases WHERE kind='o' AND ref=? AND dispute=1", (order.id,)
                )
            ):
                raise ValueError(
                    "Сверьте сумму, статус и данные заявки. Нельзя подтвердить собственную покупку."
                )
            result = await c.execute(
                """INSERT OR IGNORE INTO ops_receipts
                 (order_id,checker,reference,amount,fingerprint) VALUES(?,?,?,?,?)
                 ON CONFLICT(order_id) DO UPDATE SET active=1,verified_at=CURRENT_TIMESTAMP,
                    fingerprint=excluded.fingerprint,checker=excluded.checker
                 WHERE ops_receipts.active=0 AND ops_receipts.reference=excluded.reference
                    AND ops_receipts.amount=excluded.amount""",
                (order.id, actor, digest, amount, fingerprint(current)),
            )
            if result.rowcount != 1:
                raise ValueError(
                    "Заявка или операция уже зарегистрирована. После спора укажите тот же номер операции из банка."
                )
            await self._record(actor, "o", order.id, "Вручную сверено зачисление в банке")

    async def operator_check(self, uid, order, *, claim=False, final=False):
        """Check eligibility and charge both limits in the same write transaction."""
        from .order_repository import Order
        from bot.services.procurement import READY_STAGE

        async with self.write() as c:
            oid = order.id
            cursor = await c.execute("SELECT * FROM exchange_orders WHERE id=?", (oid,))
            row = await cursor.fetchone()
            if not row:
                raise ValueError("Заявка не найдена.")
            live = Order(**dict(zip([k[0] for k in cursor.description], row)))
            if (
                live.status != ("processing" if final else "paid")
                or live.order_type not in ("shop", None)
                or live.crypto_type not in ("BTC", "LTC")
                or live.user_id == uid
                or live.tx_hash
                or not live.network_fee_crypto
                or fingerprint(live) != fingerprint(order)
                or await config_value(c, "ops_stop") != "0"
            ):
                raise ValueError("Выплата недоступна. Сверьте статус и получателя.")
            if not await one(
                c,
                "SELECT 1 FROM desk_cases WHERE kind='o' AND ref=? AND assignee=? AND dispute=0",
                (oid, uid),
            ):
                raise ValueError("Возьмите свободную заявку без спора.")
            rule = await one(
                c,
                """SELECT h.id,t.single_cap,t.shift_cap FROM ops_terms t
                JOIN admins a ON a.user_id=t.uid JOIN desk_staff s ON s.uid=t.uid
                JOIN ops_shifts h ON h.uid=t.uid AND h.closed IS NULL
                WHERE s.uid=? AND s.role='operator' AND s.working=1 AND t.single_cap>0""",
                (uid,),
            )
            if not rule:
                raise ValueError("Нужны лимиты владельца и открытая смена.")
            sid, cap, limit = rule
            amount = cents(live.amount_rub)
            verified = await one(
                c,
                """SELECT checker FROM ops_receipts WHERE order_id=? AND amount=?
                AND active=1 AND fingerprint=? AND checker!=?""",
                (oid, amount, fingerprint(live), uid),
            )
            if not verified:
                raise ValueError("Нужна независимая сверка поступления в кассе.")
            if live.fulfillment_mode != "express" and (
                await config_value(c, "payment_mode", "auto") != "auto"
                or not await one(
                    c, "SELECT 1 FROM order_procurements WHERE order_id=? AND stage=?", (oid, READY_STAGE)
                )
            ):
                raise ValueError("Администратор должен завершить закупку в автоматическом режиме.")
            allocation = await one(
                c,
                """SELECT f.wallet_id,v.margin FROM ops_sales v
                JOIN wallet_fundings f ON f.id=v.funding_id JOIN exchange_wallets w ON w.id=f.wallet_id
                JOIN order_funding_allocations a ON a.order_id=v.id
                WHERE v.id=? AND f.coin=? AND w.is_active=1 AND w.crypto_type=f.coin
                AND a.coin_units=? AND a.network_units=? AND v.staff=0""",
                (
                    oid,
                    live.crypto_type,
                    round(live.amount_crypto * 10**8),
                    round(live.network_fee_crypto * 10**8),
                ),
            )
            if not allocation or (live.reserve_wallet_id and allocation[0] != live.reserve_wallet_id):
                raise ValueError("Нужна привязка партии к кошельку выплаты.")
            if allocation[1] < int(await config_value(c, "ops_min_profit")):
                raise ValueError("Результат ниже минимума. Передайте владельцу.")
            used = await one(
                c,
                """SELECT COALESCE(SUM(r.amount),0) FROM ops_runs r
                JOIN ops_shifts s ON s.id=r.shift_id JOIN exchange_orders o ON o.id=r.order_id
                WHERE s.uid=? AND r.order_id!=? AND o.status IN ('processing','completed')
                AND (s.id=? OR r.started>=datetime('now','-24 hours'))""",
                (uid, oid, sid),
            )
            if amount <= 0 or amount > cap or amount + used[0] > limit:
                raise ValueError("Превышен лимит заявки, смены или последних 24 часов.")
            if claim:
                if live.payout_wallet_id is not None:
                    raise ValueError("Кошелёк уже закреплён. Нужна сверка.")
                await c.execute(
                    """UPDATE exchange_orders SET status='processing'
                               WHERE id=? AND status='paid'""",
                    (oid,),
                )
                await c.execute(
                    """INSERT INTO ops_runs(order_id,shift_id,wallet_id,amount,fingerprint)
                    VALUES(?,?,?,?,?)""",
                    (oid, sid, allocation[0], amount, fingerprint(live)),
                )
                await self._record(uid, "o", oid, f"Разрешение на отправку · смена №{sid}")
            if final and (
                live.payout_wallet_id != allocation[0]
                or not await one(
                    c,
                    "SELECT 1 FROM ops_runs WHERE order_id=? AND shift_id=? AND wallet_id=? AND fingerprint=?",
                    (oid, sid, allocation[0], fingerprint(live)),
                )
            ):
                raise ValueError("Назначение или кошелёк изменились.")
            return allocation[0]

    async def cancel_before_broadcast(self, oid, reason):
        """Only for failures before the first send call. Never retry an uncertain broadcast."""
        async with self.write() as c:
            changed = await c.execute(
                """UPDATE exchange_orders SET status='paid',payout_wallet_id=NULL,
                admin_comment=? WHERE id=? AND status='processing' AND tx_hash IS NULL""",
                (reason, oid),
            )
            if changed.rowcount:
                await c.execute("DELETE FROM ops_runs WHERE order_id=?", (oid,))
