"""Resolve buttons before user router filters. Scope cleanup to successful form input."""

import logging
from dataclasses import asdict
from time import time

from aiogram.exceptions import TelegramAPIError
from aiogram.types import CallbackQuery, Message

from bot.keyboards.reply import HOME_BUTTON, home_input, home_keyboard

from bot.services.db import db
from bot.services.db.order_repository import AlreadySubmitted, DiscountUnavailable
from bot.utils.panel import Panel, current, panel_lock, keyboard

log = logging.getLogger(__name__)
_FORM_STATES = (
    "P2PStates:",
    "AddressInput:",
    "TicketStates:",
    "WithdrawStates:",
    "ReviewStates:",
    "ExchangeStates:uploading_receipt",
)
_HOME = {"user_back_main", "reviews_back_main", "ticket_back_main", "cancel_order_creation", "p2p_cancel"}
_SENSITIVE = (
    "withdraw_",
    "partner_withdraw",
    "shop_buy_",
    "apply_coupon_",
    "amount_",
    "custom_amount_",
    "currency_",
    "buy_",
    "p2p_submit",
    "keypad:",
    "book:",
    "choose:",
    "repeat:",
    "shop:",
    "fox:",
    "news:",
    "fav:",
    "spin:",
    "cancel_order_",
    "grand_cancel_",
    "grand_keep_",
    "exch_input_",
    "draft:",
    "p2p_edit",
    "p2p_confirm",
)


async def reset(state, uid):
    from bot.handlers.exchange import user_managers

    user_managers.pop(uid, None)
    await state.clear()
    panel = current.get()
    for name in ("shop", "form", "digits", "repeat", "details", "order_focus", "pages"):
        panel.data.pop(name, None)


async def _restore(panel, state, data):
    from bot.handlers.exchange import user_managers
    from bot.order_creation.manager import OrderCreationManager
    from bot.order_creation import steps
    from bot.order_creation.dto import OrderCreationData

    stored = panel.data
    active = await state.get_state()
    if active and not active.startswith(_FORM_STATES):
        return False
    if stored.get("expires", 0) <= time():
        if stored.get("shop") or stored.get("form"):
            await reset(state, panel.uid)
            return True
        return False
    if await state.get_state() is None and stored.get("form"):
        name, fields = stored["form"]
        if name.startswith(_FORM_STATES):
            await state.set_data(fields)
            await state.set_state(name)
            data["raw_state"] = name
    if panel.uid not in user_managers and stored.get("shop"):
        name, fields = stored["shop"]
        kinds = (
            steps.SelectCryptoStep,
            steps.SelectCurrencyStep,
            steps.EnterAmountRubStep,
            steps.EnterAmountCryptoStep,
            steps.PromoOrCouponStep,
            steps.EnterWalletStep,
            steps.ConfirmationStep,
        )
        step = next((cls for cls in kinds if cls.__name__ == name), None)
        if step and fields["user_id"] == panel.uid:
            manager = OrderCreationManager(state, panel.uid, fields["username"])
            manager.data = OrderCreationData(**fields)
            manager.current_step = step(manager.data, state)
            user_managers[panel.uid] = manager


async def _checkpoint(panel, state):
    from bot.handlers.exchange import user_managers

    stored = panel.data
    manager = user_managers.get(panel.uid)
    if manager and manager.current_step and not manager.data.order_id:
        stored["shop"] = [type(manager.current_step).__name__, asdict(manager.data)]
    else:
        stored.pop("shop", None)
    name = await state.get_state()
    if name and name.startswith(_FORM_STATES):
        stored["form"] = [name, await state.get_data()]
    else:
        stored.pop("form", None)
    stored["expires"] = time() + 1800
    await panel.save()


async def _remove(message):
    try:
        await message.delete()
    except TelegramAPIError:
        log.info("Telegram kept a client input")


async def client_panel(handler, event, data):
    cb = isinstance(event, CallbackQuery)
    message = event.message if cb else event
    if not isinstance(message, Message) or message.chat.type != "private" or not event.from_user:
        return await handler(event, data)
    uid = event.from_user.id
    if message.chat.id != uid:
        return
    bot, state = data["bot"], data["state"]
    async with panel_lock(bot.id, uid):
        panel = await Panel.load(bot, uid, db.clients)
        action = event.data if cb else ""
        if cb and action and action.startswith("g:"):
            action = panel.decode(event)
            if not action:
                return await event.answer("Экран обновился. Используй последние кнопки или /start.")
            event = event.model_copy(update={"data": action}).as_(bot)
        elif cb and (
            message.message_id == panel.data.get("message") or (action or "").startswith(_SENSITIVE)
        ):
            return await event.answer("Кнопка устарела. Открой /start.")
        token = current.set(panel)
        try:
            from bot.handlers.exchange import user_managers

            home = not cb and home_input(message)
            start = home or (not cb and (message.text or "").split(" ", 1)[0].split("@")[0] == "/cancel")
            expired = False if start else await _restore(panel, state, data)
            panel.move_to_bottom = start or (cb and message.message_id != panel.data.get("message"))
            if expired and not start and action not in _HOME:
                await panel.draw(
                    "orders",
                    "Время ввода истекло. Открой активную заявку или начни заново.",
                    keyboard([("Мои заявки", "user_order_history")]),
                )
                if cb:
                    await event.answer()
                return
            if (
                start
                or action in _HOME
                or action
                in ("mode_exchange", "mode_shop", "shop:BTC", "shop:LTC", "grand_help", "user_back_profile")
                or (
                    cb
                    and action
                    and action.startswith(
                        (
                            "user_order_details_",
                            "user_order_status_",
                            "upload_receipt_",
                            "p2p_client_confirm_tx_",
                            "review_rate_",
                        )
                    )
                )
            ):
                await reset(state, uid)
            if (
                cb
                and action in ("ticket_list", "ticket_faq", "support_entry")
                and (await state.get_state() or "").startswith("TicketStates:")
            ):
                await state.clear()
            data["raw_state"] = await state.get_state()
            form = data["raw_state"] or ""
            cleanup = (
                not cb
                and message.text
                and (
                    start
                    or (
                        not message.text.startswith("/")
                        and (
                            uid in user_managers
                            or form.startswith(("P2PStates:", "AddressInput:", "WithdrawStates:"))
                        )
                    )
                )
            )
            # Telegram cannot attach a reply keyboard and inline buttons to one message.
            # Keep its host alive. Only /start reinstalls it after the chat was cleared.
            previous_host = panel.data.get("home_keyboard")
            if (home and message.text != HOME_BUTTON) or (action == "user_back_main" and not previous_host):
                panel.move_to_bottom = True
                host = await message.answer(
                    "🏠 Кнопка внизу чата вернёт меню к последним сообщениям.",
                    reply_markup=home_keyboard(), disable_notification=True,
                )
                panel.data["home_keyboard"] = host.message_id
                panel.data.pop("keyboard_removed", None)
            try:
                result = await handler(event, data)
            except DiscountUnavailable:
                await reset(state, uid)
                result = await panel.draw(
                    "bonus", "Скидка больше недоступна. Заявка не создана. Начни расчёт заново."
                )
            except AlreadySubmitted as duplicate:
                await reset(state, uid)
                result = await panel.draw(
                    "orders",
                    "Заявка уже принята. Проверь её статус.",
                    keyboard([("Открыть заявку", f"user_order_details_{duplicate.order_id}")]),
                )
                if cb:
                    await event.answer()
            await _checkpoint(panel, state)
            if panel.rendered and previous_host and previous_host != panel.data.get("home_keyboard"):
                try:
                    await bot.delete_message(chat_id=uid, message_id=previous_host)
                except TelegramAPIError:
                    log.info("Previous keyboard message could not be removed")
            if cleanup and panel.rendered:
                await _remove(message)
            return result
        finally:
            current.reset(token)
