"""Team, availability and guarded shortcuts to configuration."""

from bot.config.settings import config
from bot.services.db import db
from bot.services.db.desk_repository import ROLES
from .desk import HOME, esc, pager

PREFERENCES = {
    "exchange_enabled": ("P2P", "1", {"0": "Выключен", "1": "Включён"}),
    "payment_mode": ("Режим оплаты", "auto", {"manual": "Ручной", "auto": "Авто"}),
    "manual_payment_source": ("Реквизиты", "manual", {"manual": "От оператора", "auto": "Из базы"}),
    "reminders_enabled": ("Напоминания", "1", {"0": "Выкл", "1": "Вкл"}),
    "notify_new_users": ("Новые клиенты", "1", {"0": "Выкл", "1": "Вкл"}),
}
LEGACY = {
    "admin_toggle_exchange": "exchange_enabled",
    "admin_toggle_payment_mode": "payment_mode",
    "admin_toggle_payment_source": "manual_payment_source",
    "admin_toggle_reminders": "reminders_enabled",
    "admin_toggle_user_notify": "notify_new_users",
}


async def staff_action(d, name, parts):
    if name == "duty":
        await db.desk.shift(d.uid, parts[0] == "on")
        await d.load()
        return await d.home()
    if name == "shift":
        count = await db.desk.work("mine", d.uid, support=d.support)
        since = f" с {d.since[:16]} UTC" if d.since else ""
        label = "На смене" if d.working else "Вне смены"
        text = (
            f"<b>{ROLES[d.role]} · {label}</b>{since}\n\n"
            "При завершении смены открытые дела возвращаются в общую очередь. Споры сохраняются. "
            "Рабочие уведомления возобновятся при выходе на смену."
        )
        rows = [[("Мои дела", "queue:mine:0")]]
        if d.role == "operator":
            active = await db.ops.rows("SELECT id FROM ops_shifts WHERE uid=? AND closed IS NULL", (d.uid,))
            rows.append([("Мои начисления", "ops:shifts:0")])
            if not active and (await db.ops.terms(d.uid))[0]:
                text += "\nОткройте смену, чтобы активировать лимиты."
                if d.working and d.since:
                    rows.append([("Открыть смену с лимитами", "duty:on")])
        if d.working:
            rows.append([("Завершить смену и передать дела" if count else "Завершить смену", "duty:off")])
        if not d.working or not d.since:
            rows.append([("Начать смену", "duty:on")])
        return await d.show(text, rows + [[HOME]])
    if not d.full:
        return await d.home()
    if name == "tools":
        return await d.show(
            "<b>Инструменты</b>",
            [
                [("Закупка", "=funding_start"), ("Пополнения", "=funding_menu")],
                [("Финансы", "=admin_finance_menu"), ("Дашборд", "=admin_dashboard")],
                [("Кошельки", "=admin_wallets_menu"), ("Реквизиты", "=admin_bank_menu")],
                [("Курсы", "=admin_rates_menu"), ("Маркетинг", "=admin_marketing_menu")],
                [("Реф. ссылки", "=admin_ref_links_menu"), ("Мини-игра", "=admin_spin_menu")],
                [("Рассылка", "=admin_broadcast"), ("Диагностика", "=admin_diagnostic")],
                [
                    ("Фейк-менеджер", "=admin_fake_menu"),
                    ("Другие действия с заявками", "=admin_orders_legacy"),
                ],
                [HOME],
            ],
        )
    if name == "settings":
        rows = []
        for key, (title, default, options) in PREFERENCES.items():
            value = await db.get_setting(key, default)
            rows.append([(f"{title} · {options.get(value, 'Проверить')}", f"toggle:{key}")])
        rows.extend(
            [
                [("Тарифы BTC/LTC", "=shop_tariffs"), ("Курсы P2P", "=admin_rates_menu")],
                [("Все настройки", "=admin_settings_menu")],
                [HOME],
            ]
        )
        return await d.show("<b>Настройки обменника</b>\nВыберите параметр, чтобы проверить изменение.", rows)
    if name in ("toggle", "apply") and d.working:
        key = parts[0]
        title, default, options = PREFERENCES[key]
        old = await db.get_setting(key, default)
        back = ("‹ Настройки", "settings")
        if old not in options:
            return await d.show("Неизвестное значение. Проверьте конфигурацию.", [[back]])
        new = next(v for v in options if v != old)
        if name == "toggle":
            return await d.show(
                f"<b>{title}</b>\n{options[old]} → {options[new]}\nИзменение затронет рабочий бот.",
                [[("Применить", f"apply:{key}:{old}")], [back]],
            )
        if old != parts[1] or not await db.desk.set_option(
            d.uid, key, old, new, default, f"{title} · {options[old]} → {options[new]}"
        ):
            return await d.show("Параметр уже изменился. Проверьте заново.", [[back]])
        return await staff_action(d, "settings", [])
    if d.role != "owner" or not d.working:
        return await d.show("Для изменения прав нужен владелец на смене.", [[HOME]])
    if name == "purge":
        count, last = (await db.desk.rows("SELECT COUNT(*),COALESCE(MAX(id),0) FROM exchange_orders"))[0]
        if not count:
            return await d.show("Архив пуст.", [[HOME]])
        return await d.show(
            f"<b>Удалить все заявки ({count})?</b>\nБудут удалены транзакции и связанные реферальные начисления. Финансовые записи потеряют связь с заявками. При открытых заявках очистка запрещена.",
            [[("Отмена", "home")], [("Удалить всё", f"purge_confirm:{count}:{last}")]],
        )
    if name == "purge_confirm":
        await db.desk.save_panel(d.bot.id, d.uid, d.mid, {}, d.origin)
        if not await db.clear_all_orders(expected=tuple(map(int, parts))):
            return await d.show("Есть активные заявки или список изменился. Удаление отменено.", [[HOME]])
        await db.desk.log(d.uid, "settings", 0, "Очистка архива заявок")
        return await d.show("Архив очищен.", [[HOME]])
    if name == "team":
        page = int(parts[0])
        ids = sorted(set(config.ADMIN_IDS) | {a.user_id for a in await db.admins.get_all_admins()})
        rows = []
        for uid in ids[page * 8 : page * 8 + 8]:
            role, active, _ = await db.desk.staff(uid, config.ADMIN_IDS)
            user = await db.get_user(uid)
            display = f"@{user.username}" if user and user.username else str(uid)
            rows.append([(f"{'🟢' if active else '⚪'} {display} · {ROLES[role]}", f"staff:{uid}")])
        rows.extend(
            [pager("team", page, len(ids) > (page + 1) * 8), [("Добавить через поиск", "find")], [HOME]]
        )
        return await d.show("<b>Команда и права</b>\nНайдите клиента и выберите «Права сотрудника».", rows)
    uid = int(parts[0])
    role, _, _ = await db.desk.staff(uid, config.ADMIN_IDS)
    back = ("‹ Команда", "team:0")
    if uid in config.ADMIN_IDS:
        return await d.show("Права владельца защищены настройками сервера.", [[back]])
    user = await db.get_user(uid)
    person = f"{esc(user.username if user else None)} · {uid}"
    if name == "staff":
        rows = [
            [(label, f"role:{uid}:{role or 'none'}:{code}")]
            for code, label in ROLES.items()
            if code not in ("owner", role)
        ]
        if role == "operator":
            rows.insert(0, [("Лимиты и оплата", f"ops:terms:{uid}")])
        if role:
            rows.append([("Отозвать доступ", f"role:{uid}:{role}:remove")])
        return await d.show(
            f"<b>{person}</b> · {ROLES.get(role, 'Клиент')}\n\n"
            "Администратор управляет обменами, выплатами и настройками.\n"
            "Оператор проверяет чеки, открывает споры и отвечает в поддержке. Отправка требует лимитов, смены и независимой сверки.\n"
            "Поддержка видит обращения и базовые данные клиента.",
            rows + [[back]],
        )
    expected, target = parts[1:]
    label = ROLES.get(target, "Отозвать доступ")
    if name == "role":
        return await d.show(
            f"Изменить права {person}?\n<b>{label}</b>\nНазначенные дела вернутся в очередь.",
            [[("Подтвердить", f"grant:{uid}:{expected}:{target}")], [back]],
        )
    ok = await db.desk.change_role(d.uid, uid, expected, target, config.ADMIN_IDS)
    return await d.show(
        "Права обновлены." if ok else "Состав команды изменился или доступ недоступен.", [[back]]
    )
