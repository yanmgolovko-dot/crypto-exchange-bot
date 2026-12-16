"""Opt-in campaigns with a frozen preview and single-use dispatch."""

import asyncio
import secrets
from time import monotonic

from aiogram import Router, F
from aiogram.exceptions import TelegramAPIError, TelegramBadRequest
from aiogram.types import CallbackQuery
from bot.services.db import db
from bot.config.settings import config
from .desk import Desk, HOME, pager
from bot.services.coupon_service import thresholds, rule

router = Router()
MARKET = ("Маркетинг", "market:home")
GROUPS = {
    "all": ("Подписчики", "1"),
    "new": ("Без обменов", "n=0"),
    "once": ("Первый обмен", "n=1"),
    "repeat": ("Повторные", "n>=2"),
    "inactive": ("Без обменов 30 дней", "n>0 AND last_trade<datetime('now','-30 days')"),
}
PEOPLE = """WITH clients AS (
    SELECT u.user_id uid, COUNT(o.id) n,MAX(datetime(o.completed_at)) last_trade,
           m.uid IS NOT NULL AND u.is_banned=0 AND u.notifications_enabled=1 AS opted
    FROM users u LEFT JOIN marketing_opt_in m ON m.uid=u.user_id
    LEFT JOIN exchange_orders o ON o.user_id=u.user_id AND o.status='completed'
        AND NOT EXISTS (SELECT 1 FROM financial_records f WHERE f.order_id=o.id AND f.category='staff_payout')
    GROUP BY u.user_id
) """


async def recipients(group):
    return [
        r[0]
        for r in await db.desk.rows(
            PEOPLE + f"SELECT uid FROM clients WHERE opted AND ({GROUPS[group][1]}) ORDER BY uid"
        )
    ]


async def dashboard(d):
    total, buyers, repeat, inactive, subscribers = (
        await db.desk.rows(
            PEOPLE
            + """SELECT COUNT(*),
        COUNT(CASE WHEN n>0 THEN 1 END),COUNT(CASE WHEN n>=2 THEN 1 END),
        COUNT(CASE WHEN n>0 AND last_trade<datetime('now','-30 days') THEN 1 END),
        COUNT(CASE WHEN opted THEN 1 END) FROM clients"""
        )
    )[0]
    welcome = await db.settings.get_json_setting("welcome_coupon_config")
    rules = thresholds(await db.settings.get_json_setting("activity_coupon_config"))
    issued, used = (
        await db.desk.rows("""SELECT count(*),count(CASE WHEN used_count>0 THEN 1 END)
        FROM coupons WHERE coupon_type IN ('welcome','activity','spin')""")
    )[0]
    text = (
        f"<b>Маркетинг и лояльность</b>\nКлиенты · {total}\nЗавершили обмен · {buyers} ({100 * buyers / max(1, total):.1f}%)\n"
        f"Вернулись за следующим · {repeat} из {buyers}\nБез обменов более 30 дней · {inactive}\n"
        f"Доступны для рассылки · {subscribers}\n\n"
        f"Приветственный купон · {'включён' if rule(welcome) and welcome.get('enabled') else 'не активен'}\n"
        f"Пороги за обмены · {', '.join(str(t['orders']) for t in rules) or 'нет'}\n"
        f"Бонусные купоны · выдано {issued}, применено {used}\n\n"
        "Считаются завершённые клиентские сделки за всё время. Категории могут пересекаться."
    )
    await d.show(
        text,
        [
            [("Рассылка", "market:audience"), ("История", "market:history:0")],
            [("Источники", "=admin_acquisition"), ("Ссылки", "=admin_ref_links_menu")],
            [("За первый вход", "=admin_edit_welcome_coupon"), ("За обмены", "=admin_edit_activity_coupon")],
            [("Купоны, промокоды и отзывы", "=admin_marketing_menu")],
            [HOME],
        ],
    )


@router.callback_query(F.data == "admin_broadcast")
async def legacy(callback: CallbackQuery, state):
    await callback.answer()
    await market(await Desk(callback, state).load(), ["audience"])


async def preview(d, group, text):
    if not d.working or not d.full or group not in GROUPS:
        return await d.home()
    audience = await recipients(group)
    if not audience:
        return await d.show("Нет доступных получателей. Рассылка не создана.", [[MARKET]])
    token = secrets.token_hex(12)
    try:
        await d.show(
            f"<b>Предпросмотр · {GROUPS[group][0]} · {len(audience)}</b>\n\n{text}\n\n"
            "Подтверждение действует 5 минут. Новые подписчики в список не добавятся.",
            [
                [(f"Отправить · {len(audience)}", f"market:send:{token}")],
                [("Изменить", f"market:compose:{group}"), ("Отмена", "market:home")],
            ],
        )
    except TelegramBadRequest:
        return await d.show("Проверьте HTML и пришлите текст заново.", [[MARKET]], prompt=f"market:{group}")
    await d.state.set_data(
        {
            "campaign": dict(
                token=token,
                group=group,
                text=text,
                recipients=audience,
                expires=monotonic() + 300,
                actor=d.uid,
                role=d.role,
            )
        }
    )


async def publish(d, token):
    draft = (await d.state.get_data()).get("campaign")
    if (
        not draft
        or draft["actor"] != d.uid
        or draft["role"] != d.role
        or draft["token"] != token
        or draft["expires"] <= monotonic()
    ):
        return await d.show("Предпросмотр устарел. Создайте новый.", [[MARKET]])
    group = draft["group"]
    audience = draft["recipients"]
    async with db.desk.write() as c:
        started = await c.execute(
            """INSERT INTO campaigns(token,actor,audience,total)
            VALUES(?,?,?,?) ON CONFLICT(token) DO NOTHING""",
            (token, d.uid, group, len(audience)),
        )
        if started.rowcount:
            await db.desk._record(d.uid, "settings", 0, f"Рассылка · {GROUPS[group][0]} · {len(audience)}")
    if not started.rowcount:
        return await d.show("Эта рассылка уже запускалась.", [[MARKET]])
    await d.show("Рассылка запущена. Повторный запуск заблокирован.", [])
    sent = failed = skipped = 0
    eligible = set(await recipients(group))
    for uid in audience:
        role, on, _ = await db.desk.staff(d.uid, config.ADMIN_IDS)
        if role != d.role or not on:
            skipped = len(audience) - sent - failed
            break
        if uid not in eligible or not await db.desk.rows(
            """SELECT 1 FROM marketing_opt_in m
               JOIN users u ON u.user_id=m.uid WHERE m.uid=? AND u.notifications_enabled=1 AND u.is_banned=0""",
            (uid,),
        ):
            skipped += 1
        else:
            try:
                await d.bot.send_message(uid, draft["text"], parse_mode="HTML", disable_web_page_preview=True)
                sent += 1
            except (TelegramAPIError, asyncio.TimeoutError):
                failed += 1
            await asyncio.sleep(0.06)
        if (sent + failed + skipped) % 20 == 0:
            await record_progress(token, sent, failed, skipped, False)
    await record_progress(token, sent, failed, skipped, True)
    await d.show(
        f"Рассылка завершена.\nПринято Telegram · {sent}\nОшибок · {failed}\nПропущено · {skipped}",
        [[MARKET, HOME]],
    )


async def record_progress(token, sent, failed, skipped, done):
    async with db.desk.write() as c:
        await c.execute(
            """UPDATE campaigns SET sent=?,failed=?,skipped=?,
             finished=CASE WHEN ? THEN CURRENT_TIMESTAMP END WHERE token=?""",
            (sent, failed, skipped, done, token),
        )


async def market(d, parts):
    if not d.full or not d.working:
        return await d.home()
    name, *args = parts
    if name == "audience":
        counts = await db.desk.rows(
            PEOPLE
            + "SELECT "
            + ",".join(f"COUNT(CASE WHEN {condition} THEN 1 END)" for _, condition in GROUPS.values())
            + " FROM clients WHERE opted"
        )
        rows = [
            [(f"{GROUPS[key][0]} · {n}", f"market:compose:{key}")] for key, n in zip(GROUPS, counts[0]) if n
        ]
        return await d.show(
            "<b>Рассылка</b>\nТолько с подпиской на акции и включёнными уведомлениями. "
            "Заблокированные клиенты исключены.\n"
            + ("Выберите аудиторию." if rows else "Получателей пока нет."),
            rows + [[MARKET, HOME]],
        )
    if name == "compose" and args[0] in GROUPS:
        return await d.show(
            f"<b>{GROUPS[args[0]][0]}</b>\nВведите до 800 символов. Поддерживается HTML. "
            "Сначала покажу предпросмотр.",
            [[("Отмена", "market:home")]],
            prompt=f"market:{args[0]}",
        )
    if name == "send":
        return await publish(d, args[0])
    if name == "history":
        page = int(args[0])
        rows = await db.desk.rows(
            """SELECT audience,total,sent,failed,skipped,started,finished
           FROM campaigns ORDER BY started DESC,rowid DESC LIMIT 7 OFFSET ?""",
            (page * 6,),
        )
        lines = ["<b>История рассылок · UTC</b>", "Получатели / отправлено / ошибки / пропущено"]
        for key, n, s, f, x, stamp, finish in rows[:6]:
            lines.append(
                f"\n{stamp[:16]} · {GROUPS[key][0]}\n{n} / {s} / {f} / {x}"
                + ("" if finish else " · нет итога")
            )
        return await d.show(
            "\n".join(lines) if rows else "Рассылок ещё нет.",
            [pager("market:history", page, len(rows) > 6), [MARKET, HOME]],
        )
    return await dashboard(d)
