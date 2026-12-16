"""On-demand diagnostics. No transaction, wallet refresh or customer notification."""

import asyncio
import time
from bot.services.db import db
from .desk import HOME, esc, pager
from .health import _check_disk, _human_size, _human_duration

STATUS = ("Обновить", "monitor:status")
WAITING = """SELECT 'o' kind,o.id ref,COALESCE(o.public_order_number,o.id) num,
    CASE WHEN d.dispute=1 THEN 'спор' WHEN o.status='paid' THEN 'проверка' ELSE 'обработка' END reason,
    datetime(COALESCE(o.paid_at,o.created_at)) since
    FROM exchange_orders o LEFT JOIN desk_cases d ON d.kind='o' AND d.ref=o.id
    WHERE o.status IN ('paid','processing')
    UNION ALL
    SELECT 't',t.id,t.id,'без ответа',datetime(m.created_at)
    FROM tickets t JOIN ticket_messages m ON m.id=(SELECT MAX(id) FROM ticket_messages WHERE ticket_id=t.id)
    WHERE t.status='open' AND m.is_admin=0"""
STALE = " WHERE since<=datetime('now','-15 minutes')"


async def overdue():
    return (await db.desk.rows("SELECT COUNT(*) FROM (" + WAITING + ")" + STALE))[0][0]


async def price(service, coin):
    try:
        rate = await asyncio.wait_for(service.get_shop_rate(coin), timeout=12)
        return f"{rate:,.2f} ₽" if rate else "нет расчёта"
    except Exception:
        return "недоступно"


async def monitor(d, parts, services):
    if not d.full:
        return await d.home()
    if parts[0] == "waiting":
        page = int(parts[1])
        rows = await db.desk.rows(
            "SELECT *,CAST((strftime('%s','now')-strftime('%s',since))/60 AS INTEGER) FROM ("
            + WAITING
            + ")"
            + STALE
            + " ORDER BY since,kind,ref LIMIT 7 OFFSET ?",
            (page * 6,),
        )
        buttons = [
            [
                (
                    f"{'Заявка' if kind == 'o' else 'Обращение'} №{num} · {reason} · {minutes} мин",
                    f"{kind}:{ref}",
                )
            ]
            for kind, ref, num, reason, _, minutes in rows[:6]
        ]
        return await d.show(
            "<b>Требуют внимания</b>\nС момента получения оплаты на проверку или последнего сообщения клиента прошло 15 минут."
            if rows
            else "Долгого ожидания нет.",
            buttons + [pager("monitor:waiting", page, len(rows) > 6), [STATUS, HOME]],
        )
    disk = _check_disk()
    stats = (
        await db.desk.rows("""SELECT
         (SELECT COUNT(*) FROM exchange_orders WHERE status='paid'),
         (SELECT COUNT(*) FROM exchange_orders WHERE status='processing'),
         (SELECT COUNT(*) FROM desk_cases WHERE dispute=1),
         (SELECT COUNT(*) FROM tickets WHERE status='open'),
         (SELECT COUNT(*) FROM ops_shifts WHERE closed IS NULL),
         (SELECT COUNT(*) FROM campaigns WHERE finished IS NULL),
         (SELECT COUNT(*) FROM order_prompts)""")
    )[0]
    workers = services.get("workers", {})
    stopped = [name for name, task in workers.items() if task.done()]
    slow = await overdue()
    label = (
        "нет данных"
        if not workers
        else (", ".join(stopped) + " остановлены" if stopped else f"работают · {len(workers)}")
    )
    lines = [
        f"<b>Мониторинг Grand715</b> · {esc(await db.get_setting('bot_version', '—'))}",
        f"Время работы · {_human_duration(time.monotonic() - services['started'])}",
        f"Фоновые задачи · {label}",
        f"Диск · {_human_size(disk['free'])} свободно" + ("" if disk["ok"] else " ⚠ проверьте диск"),
        f"База отвечает · незаконченных форм {stats[6]}",
        f"Рассылки без итоговой отметки · {stats[5]}",
        "",
        f"Проверка · {stats[0]} · обработка · {stats[1]}",
        f"Споры · {stats[2]} · обращения · {stats[3]}",
        f"Смены с лимитами · {stats[4]}",
        f"Ожидание от 15 минут · {slow}",
        "Запуск выплат остановлен"
        if await db.get_setting("ops_stop", "0") == "1"
        else "Стоп выплат выключен",
    ]
    if parts[0] == "check":
        integrity = (await db.desk.rows("PRAGMA quick_check(1)"))[0][0]
        fk = len(await db.desk.rows("PRAGMA foreign_key_check"))
        btc, ltc = await asyncio.gather(*(price(services["order_service"], coin) for coin in ("BTC", "LTC")))
        lines.extend(
            [
                "",
                "SQLite · " + ("в порядке" if integrity == "ok" else "нужна проверка"),
                f"Нарушения связей · {fk}",
                "Оценка закупки по тарифу",
                f"BTC · {btc}",
                f"LTC · {ltc}",
            ]
        )
    rows = [
        [("Долгое ожидание", "monitor:waiting:0"), ("Без ответа", "queue:waiting:0")],
        [("Проверить БД и курсы", "monitor:check"), STATUS],
    ]
    if d.role == "owner":
        rows.append([("Капитал", "ops:capital:0"), ("Сверка", "ops:checks:0")])
    await d.show("\n".join(lines), rows + [[HOME]])
