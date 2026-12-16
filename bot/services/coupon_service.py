"""Personal loyalty awards. No backfill on startup or on profile views."""

import logging
from datetime import datetime, timedelta
from math import isfinite

from bot.services.db import db
from bot.services.db.operations_repository import one, config_value

logger = logging.getLogger(__name__)


def rule(data):
    """Ignore incomplete settings rather than granting an unintended discount."""
    if not isinstance(data, dict):
        return False
    value = data.get("discount_value")
    days = data.get("valid_days")
    kind = data.get("discount_type")
    return (
        kind in ("fixed", "percent")
        and data.get("discount_on") in ("commission", "order")
        and type(value) in (float, int)
        and 0 < value <= 10**12
        and isfinite(value)
        and (kind != "percent" or value <= 100)
        and type(days) is int
        and 0 < days <= 36500
    )


def thresholds(config):
    if (
        not isinstance(config, dict)
        or not config.get("enabled")
        or not isinstance(config.get("thresholds"), list)
    ):
        return []
    choices = {}
    for t in config["thresholds"]:
        if rule(t) and type(t.get("orders")) is int and t["orders"] > 0:
            choices.setdefault(t["orders"], t)
    return [choices[n] for n in sorted(choices)]


def interval(value):
    try:
        return max(0, int(value))
    except (ValueError, TypeError):
        return 0


async def issue(c, uid, t, n=None):
    kind = "activity" if n else "welcome"
    code = f"ACT{n}_{uid}_{t['discount_type']}{t['discount_value']}" if n else f"WELCOME{uid}"
    description = f"За {n} обменов" if n else t.get("description", "Приветственный купон")
    valid = (datetime.now() + timedelta(days=t["valid_days"])).isoformat()
    result = await c.execute(
        """INSERT INTO coupons
        (code,owner_id,coupon_type,discount_type,discount_value,discount_on,valid_to,
         description,max_uses_total,max_uses_per_user) VALUES (?,?,?,?,?,?,?,?,1,1)
         ON CONFLICT(code) DO NOTHING""",
        (
            code.upper(),
            uid,
            kind,
            t["discount_type"],
            t["discount_value"],
            t["discount_on"],
            valid,
            description,
        ),
    )
    if result.rowcount != 1:
        return False
    if n:
        await c.execute(
            """INSERT INTO activity_awards(user_id,award_type,threshold,coupon_id)
            VALUES(?,?,?,?)""",
            (uid, f"coupon_{n}_orders", n, result.lastrowid),
        )
    return True


class CouponService:
    async def give_welcome_coupon(self, user_id):
        t = await db.settings.get_json_setting("welcome_coupon_config")
        if not rule(t) or not t.get("enabled"):
            return False
        async with db.desk.write() as c:
            if await one(c, "SELECT 1 FROM coupons WHERE owner_id=? AND coupon_type='welcome'", (user_id,)):
                return False
            return await issue(c, user_id, t)

    async def check_and_give_activity_coupons(self, user_id, *, database=db):
        rules = thresholds(await database.settings.get_json_setting("activity_coupon_config"))
        if not rules:
            return False
        awarded = False
        async with database.desk.write() as c:
            count = (
                await one(
                    c,
                    """SELECT COUNT(*) FROM exchange_orders o
                WHERE o.user_id=? AND o.status='completed' AND NOT EXISTS
                (SELECT 1 FROM financial_records f WHERE f.order_id=o.id AND f.category='staff_payout')""",
                    (user_id,),
                )
            )[0]
            for t in rules:
                n = t["orders"]
                if n > count:
                    break
                if not await one(
                    c,
                    "SELECT 1 FROM activity_awards WHERE user_id=? AND award_type=?",
                    (user_id, f"coupon_{n}_orders"),
                ):
                    awarded = await issue(c, user_id, t, n) or awarded
        return awarded

    async def completed(self, database, order):
        """One exchange credit per completed order, independent of payout route."""
        try:
            async with database.desk.write() as c:
                uid = order.user_id
                current = await one(
                    c,
                    """SELECT u.total_exchanges FROM users u
                    JOIN exchange_orders o ON o.user_id=u.user_id
                    WHERE o.id=? AND o.status='completed' AND u.user_id=? AND NOT EXISTS
                    (SELECT 1 FROM financial_records WHERE order_id=o.id AND category='staff_payout')""",
                    (order.id, uid),
                )
                if not current:
                    return
                step = interval(await config_value(c, "spin_threshold", "5"))
                ticket = int(step > 0 and ((current[0] or 0) + 1) % step == 0)
                added = await c.execute(
                    """INSERT INTO loyalty_events(order_id,ticket)
                        VALUES(?,?) ON CONFLICT(order_id) DO NOTHING""",
                    (order.id, ticket),
                )
                if added.rowcount:
                    await c.execute(
                        """UPDATE users SET total_exchanges=COALESCE(total_exchanges,0)+1,
                        available_spins=COALESCE(available_spins,0)+? WHERE user_id=?""",
                        (ticket, uid),
                    )
            await self.check_and_give_activity_coupons(uid, database=database)
        except Exception:
            logger.exception("Ошибка начисления бонусов по заявке %s", order.id)

    async def get_user_coupons(self, user_id):
        return await db.coupons.get_user_coupons(user_id)


coupon_service = CouponService()
