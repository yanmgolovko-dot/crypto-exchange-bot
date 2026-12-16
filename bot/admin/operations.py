"""Grand715 owner desk and employee statements. No transfers from this module."""

import asyncio
from decimal import Decimal
from bot.services.db import db
from bot.services.db.operations_repository import bank_reference, cents, fingerprint
from bot.services.fulfillment import fulfillment_settings
from bot.services.wallet_funding import parse_units
from .access import case_lock
from .desk import HOME, amount, esc, pager

FIN = ("Мои деньги", "ops:report:1")
CONTROL = ("Управление", "ops:control")
STAFF = ("Смены и выплаты", "ops:shifts:0")
CAPITAL = ("Капитал и резервы", "ops:capital:0")
CHECK = ("Сверка", "ops:checks:0")
MODES = {"normal": "Обычный", "night": "Ночной", "closed": "Приём закрыт"}
PERIODS = {1: "Сегодня", 7: "7 дней", 30: "30 дней", 0: "Всё время"}


def rub(k):
    return amount(Decimal(str(k)) / 100)


def units(n):
    return f"{Decimal(int(n)).scaleb(-8):.8f}"


def money(text):
    return parse_units(text, 2, allow_zero=True)


def employee_text(values):
    single, limit, base, piece, share = values
    return (
        f"На заявку · {rub(single)}\nЗа смену и за 24 часа · {rub(limit)}\n"
        f"За смену с продажами · {rub(base)}\nЗа сделку · {rub(piece)}\n"
        f"Доля положительной прибыли · {share / 100:g}%"
    )


async def report(d, days):
    r = await db.ops.report(days)
    known = r["known"]
    lines = [
        f"<b>Мои деньги · {PERIODS[days]}</b> · МСК",
        f"BTC и LTC · выполнено {r['deals']} · отменено {r['cancelled']}",
        f"Оборот · {rub(r['turnover'])}",
    ]
    if r["deals"]:
        lines.append(f"Средний чек · {rub(r['turnover'] / r['deals'])}")
    lines.extend(
        [
            "",
            f"<b>С известной себестоимостью · {known} из {r['deals']}</b>",
            f"Выручка · {rub(r['matched'])}",
            f"Монеты · {rub(r['principal'])}",
            f"Сеть · {rub(r['network'])}",
            f"Другие затраты по сделкам · {rub(r['other'])}",
            f"Прибыль по этим сделкам · {rub(r['margin'])}",
            f"Убыточных · {r['losses']}",
            "",
            f"Вознаграждения за заказы и смены · {rub(r['wages'] + r['fixed'])}",
            f"Отдельные выплаты сотрудникам · {rub(r['legacy'])}",
            f"Общие расходы · {rub(r['expenses'])}",
            f"<b>Результат по учтённым данным · {rub(r['net'])}</b>",
        ]
    )
    if known < r["deals"]:
        lines.append(
            f"⚠ Без закупки · {r['deals'] - known}. Их выручка {rub(r['turnover'] - r['matched'])} исключена из прибыли."
        )
    lines.append("До налогов. Отдельно от P2P. Архив включает периоды до сброса отчётности.")
    rows = [
        [(("• " if n == days else "") + label, f"ops:report:{n}") for n, label in PERIODS.items()],
        [("Сделки", f"ops:sales:{days}:0"), ("Сотрудники", f"ops:team:{days}:0"), CHECK],
        [CAPITAL, STAFF],
        [("Касса", "ops:till:0"), CONTROL],
        [("Себестоимость", "ops:pricing"), ("Расходы и фонды", "=admin_finance_menu")],
        [HOME],
    ]
    return await d.show("\n".join(lines), rows)


async def deal(d, oid):
    data = await db.ops.query("SELECT * FROM ops_sales WHERE id=?", (oid,))
    if not data:
        return await d.show("Запись недоступна.", [[FIN]])
    v = data[0]
    lines = [f"<b>№{v['num']} · {v['coin']}</b>", f"Сумма заявки · {rub(v['revenue'])}"]
    if v["staff"]:
        lines.append("Учтена отдельно как выплата сотруднику.")
    elif v["margin"] is None:
        lines.append("Нет привязанной партии. Прибыль неизвестна.")
    else:
        status = "Итог" if v["status"] == "completed" else "Расчёт до завершения"
        lines.extend(
            [
                f"Партия №{v['funding_id']} · {rub(v['principal'])}",
                f"Отправка · {rub(v['network'])}",
                f"Другие расходы · {rub(v['other'])}",
                f"За работу · {rub(v['wage'])}",
                f"<b>{status} · {rub(v['margin'] - v['wage'])}</b>",
            ]
        )
        if v["status"] in ("expired", "cancelled"):
            lines.append("⚠ Отменена. Не входит в прибыль. Сверьте остаток партии и фактическую отправку.")
        if v["margin"] < int(await db.get_setting("ops_min_profit", "0")):
            lines.append("Ниже порога для оператора.")
    rows = []
    if not v["staff"] and v["status"] in ("completed", "processing", "paid"):
        rows.append([("Закупка и привязка", f"=funding_for_order_{oid}")])
    rows.extend([[("Заявка", f"o:{oid}"), CHECK], [FIN, HOME]])
    return await d.show("\n".join(lines), rows)


async def capital(d, page, refresh, services):
    from bot.services.crypto_api import crypto_api

    cash = await db.ops.rows("SELECT id,balance,recorded FROM ops_cash ORDER BY id DESC LIMIT 1")
    if refresh:
        wallets = await db.get_all_wallets(include_inactive=True)
        manager = services["wallet_manager"]
        await asyncio.gather(
            *(manager.refresh_confirmed_reserve(w) for w in wallets if w.crypto_type in ("BTC", "LTC")),
            return_exceptions=True,
        )
    wallets = await db.ops.reserves()
    lines = ["<b>Капитал · рабочие кошельки</b>"]
    if cash:
        _, balance, stamp = cash[0]
        lines.append(f"Рубли по ручной сверке · {rub(balance)}\nНа {stamp[:16]} UTC")
    else:
        lines.append("Рублёвый остаток ещё не указан.")
    rates = {}
    limits = {}
    for coin in {w["coin"] for w in wallets}:
        limits[coin] = (await fulfillment_settings(db.settings, coin))["minimum_left"]
        if any(w["fresh"] for w in wallets if w["coin"] == coin):
            rates[coin] = await (
                crypto_api.get_btc_price_rub() if coin == "BTC" else crypto_api.get_ltc_price_rub()
            )
    total = 0
    complete = bool(wallets)
    for index, w in enumerate(wallets):
        coin = w["coin"]
        qty = w["units"] or 0
        if w["fresh"] and rates.get(coin) and qty:
            total += cents(Decimal(qty).scaleb(-8) * Decimal(str(rates[coin])))
        else:
            complete = False
        if not page * 4 <= index < (page + 1) * 4:
            continue
        label = "активен" if w["is_active"] else "выключен"
        lines.extend(
            [
                "",
                f"<b>{coin} · №{w['id']} · {label}</b>",
                f"В резерве заявок · {units(w['held'])}",
                f"По журналу без привязки · {units(w['unallocated'])}",
            ]
        )
        if not w["fresh"]:
            lines.append("Баланс устарел. Обновите по сети.")
        elif not qty:
            lines.append("⚠ Нет подтверждённых монет или сеть недоступна.")
        else:
            available = max(0, qty - w["held"] - limits[coin]) if w["is_active"] else 0
            lines.append(f"В сети · {units(qty)} · свободно сверх минимума · {units(available)}")
            if available == 0 or qty < w["held"]:
                lines.append("⚠ Недостаточный резерв.")
            if w["unallocated"] != qty:
                lines.append("Объём по журналу отличается от кошелька. Проверьте незаписанные операции.")
    lines.append(
        f"\nОценка подтверждённых монет · {rub(total)}"
        if complete
        else "\nНет полной оценки. Сверьте кошельки."
    )
    if complete and cash:
        lines.append(f"Активы по последней сверке · {rub(total + cash[0][1])}")
    lines.append("Резерв уже входит в баланс. Учитываются только BTC, LTC и указанные рубли.")
    return await d.show(
        "\n".join(lines),
        [
            pager("ops:capital", page, len(wallets) > 4 * (page + 1)),
            [("Обновить по сети", f"ops:refresh:{page}"), ("Сверить рубли", "ops:cash")],
            [("Кошельки", "=admin_wallets_menu"), ("Закупки", "=funding_menu")],
            [("Порог BTC", "=fulfillment:BTC"), ("Порог LTC", "=fulfillment:LTC")],
            [FIN, HOME],
        ],
    )


async def control(d):
    mode = await db.get_setting("ops_mode", "normal")
    stop = await db.get_setting("ops_stop", "0")
    cap = await db.get_setting("ops_night_max", "0")
    floor = await db.get_setting("ops_min_profit", "0")
    text = (
        f"<b>Управление · {MODES[mode]}</b>\nНовые выплаты · {'остановлены' if stop == '1' else 'разрешены'}\n"
        f"Ночной лимит заявки · {rub(cap)}\nПорог прибыли оператора до зарплаты · {rub(floor)}\n\n"
        "Ночной режим оставляет только обмен из резерва. Переключение ручное. Закрытие приёма касается новых покупок BTC/LTC.\n"
        "Стоп блокирует новые покупки и запуск выплат. Уже переданные в сеть операции отменить нельзя."
    )
    rows = [
        [(label, f"ops:choose:ops_mode:{mode}:{key}") for key, label in MODES.items() if key != mode],
        [("Лимит ночью", "ops:limit:ops_night_max"), ("Мин. прибыль", "ops:limit:ops_min_profit")],
        [
            (
                "Возобновить выплаты" if stop == "1" else "⛔ Стоп выплат",
                f"ops:choose:ops_stop:{stop}:{1 - int(stop)}",
            )
        ],
        [("Лимиты сотрудников", "team:0"), ("Настройка закупки", "ops:pricing")],
        [FIN, HOME],
    ]
    await d.show(text, rows)


async def pricing(d):
    lines = ["<b>Себестоимость BTC и LTC</b>"]
    rows = []
    for coin in ("BTC", "LTC"):
        t = await db.settings.get_shop_tariff(coin)
        batch = await db.get_setting(f"ops_{coin.lower()}_batch", "0")
        lines.append(f"\n<b>{coin}</b> · {t['percent']}% · минимум {amount(float(t['minimum']))}")
        if batch == "0":
            lines.append("Рынок в ₽ и текущие расходы по тарифу.")
        else:
            cost, usdt, extra = map(int, batch.split(","))
            lines.append(f"Спот в USDT · {rub(cost)} за {usdt / 1e6:g} USDT · вывод {rub(extra)} на партию.")
        rows.append([(f"Партия {coin}", f"ops:batch:{coin}"), (f"Тариф {coin}", f"=shop_tariff:{coin}")])
    lines.append(
        "\nВ режиме USDT цена спота пересчитывается по введённой стоимости партии. Фиксированный расход заменяет расчёт двух переводов между биржами. Торговая комиссия и отправка клиенту остаются отдельно."
    )
    await d.show("\n".join(lines), rows + [[("Проверить расчёт", "ops:simulate")], [FIN, HOME]])


async def shifts(d, page):
    condition, args = ("", ()) if d.role == "owner" else ("WHERE uid=?", (d.uid,))
    rows = await db.ops.query(
        f"SELECT * FROM ops_payroll {condition} ORDER BY id DESC LIMIT 7 OFFSET ?", (*args, page * 6)
    )
    result = await db.ops.rows(
        f"SELECT COALESCE(SUM(fixed+variable-COALESCE(paid,0)),0),COALESCE(SUM(paid),0) FROM ops_payroll {condition}",
        args,
    )
    due, paid = result[0]
    text = f"<b>Смены операторов</b>\nНачислено к выплате · {rub(due)}\nОтмечено выплаченным · {rub(paid)}"
    buttons = []
    for r in rows[:6]:
        status = "Оплачена" if r["paid_at"] else "Закрыта" if r["closed"] else "Открыта"
        buttons.append(
            [
                (
                    f"№{r['id']} · {r['uid']} · {status} · {rub(r['fixed'] + r['variable'])}",
                    f"ops:shift:{r['id']}",
                )
            ]
        )
    if not rows:
        text += "\nНет смен с настроенными лимитами."
    if d.role == "owner":
        buttons.append([("Настроить через команду", "team:0"), FIN])
    else:
        text += "\n\n" + employee_text((await db.ops.terms(d.uid))[:5])
        buttons.append([("Моя смена", "shift")])
    await d.show(text, buttons + [pager("ops:shifts", page, len(rows) > 6), [HOME]])


async def statement(d, sid):
    rows = await db.ops.query("SELECT * FROM ops_payroll WHERE id=?", (sid,))
    if not rows or (d.role != "owner" and rows[0]["uid"] != d.uid):
        return await d.home()
    r = rows[0]
    due = r["variable"] + r["fixed"]
    text = (
        f"<b>Отчёт за смену №{sid}</b> · {r['uid']}\n{r['opened'][:16]} — {(r['closed'] or 'открыта')[:16]} UTC\n"
        f"Завершено · {r['completed']} · в обработке · {r['pending']}\nОборот · {rub(r['volume'])}\n"
        f"За сделки · {rub(r['variable'])}\nЗа смену · {rub(r['fixed'])}\nИтого · {rub(due)}"
    )
    buttons = []
    if d.role == "owner":
        text += f"\nРезультат после начислений · {rub(r['margin'] - due)}"
    if r["paid_at"]:
        text += f"\nОтмечено выплаченным · {rub(r['paid'])} · {r['paid_at'][:16]} UTC"
    elif d.role == "owner" and r["closed"] and not r["pending"] and due > 0:
        buttons.append([("Отметить внешнюю выплату", f"ops:pay:{sid}:{due}")])
    if not r["closed"]:
        text += "\nСтавка начислится при закрытии смены с завершёнными сделками."
    await d.show(text, buttons + [[STAFF, HOME]])


async def ops_action(d, parts, services):
    name, *args = parts
    owner = d.role == "owner"
    if (
        not owner
        and not (d.role == "operator" and name in ("shifts", "shift"))
        and not (d.full and name in ("till", "bank", "commit_bank"))
    ):
        return await d.home()
    if name.startswith("commit_") and not d.working:
        return await d.show("Сначала откройте смену.", [[HOME]])
    if name == "report":
        return await report(d, int(args[0]))
    if name == "team":
        days, page = map(int, args)
        start = (await db.ops.report(days))["start"]
        data = await db.ops.query(
            """SELECT COALESCE(uid,operator) person, COUNT(*) total,
            COUNT(margin) known,SUM(revenue) sales,SUM(margin) profit
            FROM ops_sales WHERE completed_at>=? AND status='completed' AND staff=0
            GROUP BY COALESCE(uid,operator) ORDER BY sales DESC,person LIMIT 7 OFFSET ?""",
            (start, page * 6),
        )
        lines = [
            f"<b>Кто завершал сделки · {PERIODS[days]}</b>",
            "Прибыль по заявкам с закупкой до зарплат и общих расходов.",
        ]
        for r in data[:6]:
            profit = rub(r["profit"]) if r["known"] else "нет данных"
            lines.append(
                f"\n{r['person'] or 'Без сотрудника'} · {r['total']} сделок · {rub(r['sales'])}\n"
                f"Прибыль по {r['known']} из {r['total']} · {profit}"
            )
        if not data:
            lines.append("За период продаж нет.")
        return await d.show(
            "\n".join(lines),
            [
                pager(f"ops:team:{days}", page, len(data) > 6),
                [("К отчёту", f"ops:report:{days}"), STAFF],
                [HOME],
            ],
        )
    if name == "sales":
        days, page = map(int, args)
        start = (await db.ops.report(days))["start"]
        data = await db.ops.query(
            """SELECT id,num,coin,margin,wage FROM ops_sales
            WHERE status='completed' AND staff=0 AND completed_at>=? ORDER BY completed_at DESC,id DESC
            LIMIT 7 OFFSET ?""",
            (start, page * 6),
        )
        rows = []
        for r in data[:6]:
            result = rub(r["margin"] - r["wage"]) if r["margin"] is not None else "нет закупки"
            rows.append([(f"№{r['num']} · {r['coin']} · {result}", f"ops:deal:{r['id']}")])
        return await d.show(
            f"<b>Сделки · {PERIODS[days]}</b>\nРезультат до общих расходов и ставки за смену.",
            rows
            + [pager(f"ops:sales:{days}", page, len(data) > 6), [("К отчёту", f"ops:report:{days}"), HOME]],
        )
    if name == "deal":
        return await deal(d, int(args[0]))
    if name == "checks":
        page = int(args[0])
        items = await db.ops.reconciliation()
        lines = [
            f"<b>Сверка · групп и заявок {len(items)}</b>",
            "Проверьте документы и сеть до корректировки учёта.",
        ]
        rows = []
        for ref, label in items[page * 6 : page * 6 + 6]:
            if ref:
                rows.append([(label, f"ops:deal:{ref}")])
            else:
                lines.append(esc(label))
        if not items:
            lines.append("Расхождений по проверенным признакам нет.")
        return await d.show(
            "\n".join(lines), rows + [pager("ops:checks", page, len(items) > page * 6 + 6), [FIN, HOME]]
        )
    if name == "till":
        page = int(args[0])
        data = await db.ops.query(
            """SELECT o.id,COALESCE(o.public_order_number,o.id) num,o.amount_rub,o.crypto_type,
            p.checker,d.dispute FROM exchange_orders o LEFT JOIN ops_receipts p ON p.order_id=o.id AND p.active=1
            LEFT JOIN desk_cases d ON d.kind='o' AND d.ref=o.id
            WHERE o.status='paid' AND COALESCE(o.order_type,'shop')='shop'
            ORDER BY p.checker IS NOT NULL,o.paid_at,o.id LIMIT 7 OFFSET ?""",
            (page * 6,),
        )
        rows = []
        for r in data[:6]:
            label = "спор" if r["dispute"] else "сверено" if r["checker"] else "сверить"
            rows.append([(f"№{r['num']} · {amount(r['amount_rub'])} · {label}", f"o:{r['id']}")])
        return await d.show(
            "<b>Касса · ручная сверка</b>\nСравните с выпиской в банке. Чек клиента не подтверждает зачисление."
            + ("\nЗаявок на проверке нет." if not rows else ""),
            rows + [pager("ops:till", page, len(data) > 6), [HOME]],
        )
    if name == "bank":
        oid = int(args[0])
        order = await db.get_order(oid)
        if not order or order.status != "paid" or not d.working:
            return await d.home()
        return await d.show(
            f"<b>Сверка №{order.public_order_number or oid} · {amount(order.amount_rub)}</b>\n"
            "Откройте выписку банка. Введите фактически поступившую сумму и уникальный номер операции через пробел.\n"
            "Например <code>12000 7719000182</code>\nНе указывайте карту, пароль или код. Сохранится только хеш номера.",
            [[("К заявке", f"o:{oid}")]],
            prompt=f"ops:bank:{oid}:{fingerprint(order)}",
        )
    if name == "commit_bank":
        oid, fp, value, ref = args
        async with case_lock("o", int(oid)):
            order = await db.get_order(int(oid))
            if not order or fingerprint(order) != fp:
                raise ValueError("Данные заявки изменились. Требуется повторная сверка.")
            await db.ops.verify_payment(d.uid, order, int(value), ref)
        return await d.show(
            "Поступление отмечено вручную. Выплата не запускалась.",
            [[("К заявке", f"o:{oid}"), ("Касса", "ops:till:0")]],
        )
    if name in ("capital", "refresh"):
        return await capital(d, int(args[0]), name == "refresh", services)
    if name == "cash":
        last = (await db.ops.rows("SELECT COALESCE(MAX(id),0) FROM ops_cash"))[0][0]
        return await d.show(
            "Введите фактический остаток в рублях на всех рабочих счетах. Это снимок для оценки капитала, без начисления дохода.",
            [[CAPITAL]],
            prompt=f"ops:cash:{last}",
        )
    if name == "commit_cash":
        await db.ops.save_cash(d.uid, int(args[1]), int(args[0]))
        return await capital(d, 0, False, services)
    if name == "control":
        return await control(d)
    if name == "choose":
        key, old, new = args
        label = (
            MODES[new]
            if key == "ops_mode"
            else ("Остановить новые выплаты и покупки" if new == "1" else "Снять аварийную остановку")
        )
        return await d.show(
            f"<b>{label}</b>\nИзменение действует на основном боте. Продолжить?",
            [[("Подтвердить", f"ops:commit_option:{key}:{old}:{new}")], [CONTROL]],
        )
    if name == "limit":
        key = args[0]
        what = (
            "Максимальная сумма одной ночной заявки с доплатой"
            if key == "ops_night_max"
            else "Минимум прибыли до зарплаты для отправки оператором"
        )
        old = await db.get_setting(key, "0")
        return await d.show(f"{what}. Введите рубли.", [[CONTROL]], prompt=f"ops:limit:{key}:{old}")
    if name == "pricing":
        return await pricing(d)
    if name == "batch":
        coin = args[0]
        key = f"ops_{coin.lower()}_batch"
        old = await db.get_setting(key, "0")
        return await d.show(
            f"<b>Параметры закупки {coin}</b>\nВведите три числа через пробел.\n"
            "Рубли на USDT · получено USDT · расходы на вывод в ₽ за партию.\n"
            "Например <code>10000 114,59 1000</code>\nУкажите только затраты до рабочего кошелька. "
            "Курс USDT останется введённым до ручного обновления, цена монеты обновляется на споте.\n"
            "Для возврата к рыночному тарифу введите 0.",
            [[("К тарифам", "ops:pricing")]],
            prompt=f"ops:batch:{key}:{old}",
        )
    if name == "simulate":
        return await d.show(
            "Введите сумму покупки в рублях без надбавок. Бот покажет расчёт без создания заявок.",
            [[("К тарифам", "ops:pricing")]],
            prompt="ops:simulate",
        )
    if name == "commit_option":
        key, old, new = args
        if key.endswith("_batch") and new != "0":
            from bot.services.crypto_api import crypto_api

            if not await crypto_api.get_spot_usdt(key.split("_")[1].upper()):
                raise ValueError("Спотовая цена недоступна. Настройка не применена.")
        await db.ops.configure(d.uid, key, old, new)
        return await pricing(d) if key.endswith("_batch") else await control(d)
    if name == "terms":
        uid = int(args[0])
        values = await db.ops.terms(uid)
        return await d.show(
            f"<b>Оператор {uid}</b>\n{employee_text(values[:5])}\n\nВведите пять чисел через пробел в том же порядке. "
            "Первые четыре в рублях, последнее в процентах. Для отключения разрешения введите 0.\n"
            "Лимиты действуют сразу. Оплата фиксируется при открытии следующей смены.",
            [[("К команде", "team:0")]],
            prompt=f"ops:terms:{uid}:{values[5]}",
        )
    if name == "commit_terms":
        uid, revision, *values = map(int, args)
        await db.ops.set_terms(d.uid, uid, revision, values)
        return await d.show(
            "Условия сохранены. Для первого допуска сотрудник должен открыть смену.",
            [[("Команда", "team:0"), STAFF]],
        )
    if name == "shifts":
        return await shifts(d, int(args[0]))
    if name == "shift":
        return await statement(d, int(args[0]))
    if name == "pay":
        sid, value = args
        return await d.show(
            f"Отметить уже выплаченные {rub(value)} за смену №{sid}? Перевод денег не выполняется.",
            [[("Да, уже выплачено", f"ops:commit_pay:{sid}:{value}")], [STAFF]],
        )
    if name == "commit_pay":
        await db.ops.pay_shift(d.uid, int(args[0]), int(args[1]))
        return await statement(d, int(args[0]))
    return await d.home()


async def ops_input(d, prompt, text):
    _, name, *args = prompt.split(":")
    if not d.working or (d.role != "owner" and not (name == "bank" and d.full)):
        return await d.home()
    try:
        if name == "bank":
            oid, fp = args
            order = await db.get_order(int(oid))
            values = text.split()
            if (
                len(values) != 2
                or not order
                or cents(order.amount_rub) != money(values[0])
                or fingerprint(order) != fp
            ):
                raise ValueError("Нужны точная сумма и номер операции из выписки.")
            ref = bank_reference(values[1])
            msg = f"Вручную подтвердить поступление {amount(order.amount_rub)} по заявке №{order.public_order_number or oid}? Проверьте сумму в банке."
            action = f"bank:{oid}:{fp}:{cents(order.amount_rub)}:{ref}"
        elif name == "cash":
            value = money(text)
            msg = f"Записать остаток {rub(value)} на текущий момент?"
            action = f"cash:{args[0]}:{value}"
        elif name == "terms":
            values = ["0"] * 5 if text == "0" else text.split()
            if len(values) != 5:
                raise ValueError("Нужно пять чисел.")
            parsed = [money(v) for v in values]
            msg = f"Условия оператора {args[0]}\n{employee_text(parsed)}\nПрименить?"
            action = "terms:" + ":".join([*args, *map(str, parsed)])
        elif name == "limit":
            value = money(text)
            msg = (
                "Ночной лимит" if args[0] == "ops_night_max" else "Минимальная прибыль"
            ) + f" · {rub(value)}. Применить?"
            action = f"option:{args[0]}:{args[1]}:{value}"
        elif name == "batch":
            key, old = args
            coin = key.split("_")[1].upper()
            new = "0"
            msg = f"Вернуть {coin} к рублёвому рынку и тарифу?"
            if text != "0":
                if len(text.split()) != 3:
                    raise ValueError("Нужны рубли, USDT и затраты на вывод.")
                x, y, z = text.split()
                cost, usdt, extra = parse_units(x, 2), parse_units(y, 6), money(z)
                new = f"{cost},{usdt},{extra}"
                from bot.services.crypto_api import crypto_api

                spot = await crypto_api.get_spot_usdt(coin)
                if not spot:
                    raise ValueError("Сейчас нет свежей котировки.")
                from bot.services.shop_tariff import batch_rate

                t = await db.settings.get_shop_tariff(coin)
                shown = batch_rate(spot, new, t)
                market = await (
                    crypto_api.get_btc_price_rub() if coin == "BTC" else crypto_api.get_ltc_price_rub()
                )
                if not market or not 0.7 * market <= float(shown) <= 1.5 * market:
                    raise ValueError("Значительное отклонение от рынка. Проверьте стоимость и объём партии.")
                msg = (
                    f"Применить для {coin}?\nКурс USDT · {rub(cost * 10**6 / usdt)}\n"
                    f"Вывод · {rub(extra)} за партию\nОценка за монету до наценки · {amount(shown)}\n"
                    "Вместо прежних затрат на промежуточные переводы."
                )
            action = f"option:{key}:{old}:{new}"
        elif name == "simulate":
            value = parse_units(text, 2) / 100
            from bot.services.order_service import OrderService
            from bot.services.crypto_api import crypto_api

            order_service = OrderService(db, crypto_api)
            lines = [f"<b>Расчёт на {amount(value)}</b>"]
            for coin in ("BTC", "LTC"):
                q = await order_service.calculate_order(coin, "rub", value)
                if not q:
                    lines.append(f"{coin} · нет котировки")
                    continue
                lines.append(
                    f"<b>{coin}</b> · {q['amount_crypto']:.8f}\nЗакупка за монету · {amount(q['rate'])}\n"
                    f"Наценка · {amount(q['commission_rub'])} · сеть · {amount(q['network_fee_rub'])}\n"
                    f"Итого с округлением · {amount(q['gross_amount'])}"
                )
            return await d.show("\n\n".join(lines), [[("К тарифам", "ops:pricing"), FIN]])
        else:
            return await d.home()
    except ValueError as exc:
        return await d.show(f"{esc(str(exc), 200)}\nПовторите ввод.", [[HOME]], prompt=prompt)
    return await d.show(msg, [[("Подтвердить", f"ops:commit_{action}")], [("Отмена", "home")]])
