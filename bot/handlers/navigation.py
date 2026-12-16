"""Private inline navigation and explicit, opt-in address storage."""

import html

from aiogram import F, Router
from aiogram.types import CallbackQuery, Message
from aiogram.fsm.state import State, StatesGroup
from aiogram.utils.keyboard import InlineKeyboardBuilder

from bot.services.db import db
from bot.utils.panel import current, keyboard
from bot.utils.cards import card
from bot.middlewares.client import reset
from bot.order_creation.steps import EnterWalletStep, ConfirmationStep, EnterAmountRubStep
from . import start, exchange, help, reviews, spin, p2p

router = Router()
router.callback_query.filter(F.message.chat.type == "private")
router.message.filter(F.chat.type == "private")


class AddressInput(StatesGroup):
    address = State()


def as_customer(callback, text=""):
    return callback.message.model_copy(update={"from_user": callback.from_user, "text": text}).as_(
        callback.bot
    )


@router.callback_query(F.data.regexp(r"^shop:(BTC|LTC)$"))
async def direct_buy(callback: CallbackQuery, state, **services):
    await callback.answer()
    await exchange.start_shop_purchase(as_customer(callback), state, services, callback.data.split(":")[1])


@router.callback_query(F.data.in_({"nav:help", "nav:reviews", "spin:go"}))
async def extra(callback: CallbackQuery):
    await callback.answer()
    fn = {"nav:help": help.help_menu, "nav:reviews": reviews.reviews_public, "spin:go": spin.spin_wheel}
    await fn[callback.data](as_customer(callback))


@router.callback_query(F.data.in_({"side:buy", "side:sell"}))
async def choose_side(callback: CallbackQuery, state):
    await reset(state, callback.from_user.id)
    await callback.answer()
    fn = start.exchange_buy_start if callback.data == "side:buy" else start.exchange_sell_start
    await fn(as_customer(callback))


@router.callback_query(F.data.startswith("fav:"))
async def favorite(callback: CallbackQuery):
    panel = current.get()
    key = callback.data.split(":")[1]
    if key in ("BTC", "LTC", "P2P", "none"):
        panel.data["favorite"] = key
    await callback.answer()
    await start.show_home(callback.message, callback.from_user.first_name, edit=True)


@router.callback_query(F.data == "nav:favorites")
async def favorites(callback: CallbackQuery):
    await callback.answer()
    await card(
        callback.message,
        "profile",
        "<b>Быстрый доступ</b>\n\nКакое направление поставить первым?",
        reply_markup=keyboard(
            [("BTC", "fav:BTC"), ("LTC", "fav:LTC"), ("P2P", "fav:P2P")],
            [("Обычный порядок", "fav:none")],
            [("‹ Кабинет", "user_back_profile")],
        ),
    )


@router.callback_query(F.data.startswith("book:"))
async def address_book(callback: CallbackQuery, state):
    uid = callback.from_user.id
    action = callback.data.split(":")[1:]
    if action[0] == "add":
        coin = action[1]
        await state.set_state(AddressInput.address)
        await state.set_data({"asset": coin})
        await callback.answer()
        return await card(
            callback.message,
            "wallet",
            f"<b>Новый адрес · {coin}</b>\n\nПришли публичный адрес. Никогда не отправляй приватный ключ.",
            reply_markup=keyboard([("‹ Адреса", "book:list")]),
        )
    await state.clear()
    rows = await db.clients.addresses(uid)
    if action[0] == "view" and int(action[1]) in rows:
        key = int(action[1])
        coin, addr = rows[key]
        await callback.answer()
        return await card(
            callback.message,
            "wallet",
            f"<b>{coin}</b>\n<code>{html.escape(addr)}</code>",
            reply_markup=keyboard([("Удалить из книги", f"book:delete:{key}")], [("‹ Адреса", "book:list")]),
        )
    if action[0] == "delete":
        await db.clients.forget(uid, int(action[1]))
        rows = await db.clients.addresses(uid)
    await callback.answer()
    kb = InlineKeyboardBuilder()
    for key, (coin, address) in rows.items():
        kb.button(text=f"{coin} · {address[:6]}…{address[-6:]}", callback_data=f"book:view:{key}")
    kb.adjust(1)
    kb.attach(
        InlineKeyboardBuilder.from_markup(
            keyboard(
                [("+ BTC", "book:add:BTC"), ("+ LTC", "book:add:LTC")], [("‹ Кабинет", "user_back_profile")]
            )
        )
    )
    await card(
        callback.message,
        "wallet",
        "<b>Мои адреса</b>\n\nСохраняются только добавленные тобой адреса.",
        reply_markup=kb.as_markup(),
    )


@router.message(AddressInput.address)
async def remember_address(message: Message, state):
    addr = (message.text or "").strip()
    coin = (await state.get_data())["asset"]
    if not p2p._validate_address(addr, coin):
        text = f"Проверь адрес и сеть {coin}. Попробуй ещё раз."
    else:
        saved = await db.clients.add_address(message.from_user.id, coin, addr)
        text = "Адрес сохранён." if saved else "Адрес уже добавлен или достигнут лимит в 12 адресов."
        await state.clear()
    await card(message, "wallet", text, reply_markup=keyboard([("‹ Адреса", "book:list")]))


@router.callback_query(F.data.startswith("choose:"))
async def choose_address(callback: CallbackQuery, state, **services):
    manager = exchange.user_managers.get(callback.from_user.id)
    if not manager or not isinstance(manager.current_step, EnterWalletStep):
        return await callback.answer("Начни покупку заново.", show_alert=True)
    key = callback.data.split(":")[1]
    if key == "previous":
        addr = manager.data.wallet_address
    else:
        rows = await db.clients.addresses(callback.from_user.id, manager.data.crypto_type)
        addr = rows.get(int(key), ("", None))[1]
    if not addr:
        return await callback.answer("Адрес недоступен.")
    await callback.answer()
    await manager.handle_message(as_customer(callback, addr), services)


@router.callback_query(F.data.in_({"edit:wallet", "edit:amount", "edit:quote"}))
async def edit_quote(callback: CallbackQuery, **services):
    manager = exchange.user_managers.get(callback.from_user.id)
    if not manager or not isinstance(manager.current_step, ConfirmationStep):
        return await callback.answer("Расчёт закрыт. Начни заново.", show_alert=True)
    await callback.answer()
    if callback.data == "edit:amount":
        from bot.order_creation.steps import EnterAmountCryptoStep

        manager.data.clear_discount()
        step = EnterAmountRubStep if manager.data.input_type == "rub" else EnterAmountCryptoStep
    else:
        step = EnterWalletStep if callback.data == "edit:wallet" else ConfirmationStep
    manager.current_step = step(manager.data, manager.state)
    await manager.current_step.display(callback.message, services)


@router.callback_query(F.data.startswith("repeat:"))
async def repeat_order(callback: CallbackQuery, state, **services):
    uid = callback.from_user.id
    order = await db.get_order(int(callback.data.split(":")[1]))
    if not order or order.user_id != uid or order.status != "completed":
        return await callback.answer("Обмен недоступен.")
    await reset(state, uid)
    if order.order_type in ("p2p_buy", "p2p_sell"):
        return await p2p.show_p2p_direction(callback, state, order.order_type[4:], order.crypto_type)
    await callback.answer()
    # Reprice the requested coin quantity. Never reuse the previous bank details or discount.
    from bot.order_creation.steps import EnterAmountCryptoStep

    manager = exchange.OrderCreationManager(state, uid, callback.from_user.username)
    exchange.user_managers[uid] = manager
    manager.data.crypto_type = order.crypto_type
    manager.data.input_type = "crypto"
    manager.data.wallet_address = order.crypto_address
    manager.current_step = EnterAmountCryptoStep(manager.data, state)
    await manager.current_step.display(callback.message, services)
    await manager.handle_message(as_customer(callback, f"{order.amount_crypto:.8f}"), services)


@router.callback_query(F.data.startswith("keypad:"))
async def keypad(callback: CallbackQuery, state, **services):
    from bot.keyboards.digits import number_pad, valid_number
    from bot.order_creation.steps import EnterAmountCryptoStep

    panel = current.get()
    manager = exchange.user_managers.get(callback.from_user.id)
    if manager and isinstance(manager.current_step, (EnterAmountRubStep, EnterAmountCryptoStep)):
        unit = "₽" if manager.data.input_type == "rub" else manager.data.crypto_type
        back = "back_to_currency"
    elif await state.get_state() == p2p.P2PStates.entering_amount.state:
        data = await state.get_data()
        unit = "₽" if data["p2p_input_type"] == "rub" else data["p2p_coin"]
        back = f"exch_{data['p2p_action']}_{data['p2p_coin']}"
        manager = None
    else:
        return await callback.answer("Расчёт закрыт. Начни заново.")
    digits = panel.data.get("digits", "")
    key = callback.data.split(":")[1]
    places = 2 if unit == "₽" else 8
    if key == "ok":
        if not valid_number(digits, places) or float(digits) <= 0:
            return await callback.answer("Введи положительную сумму.")
        await callback.answer()
        msg = as_customer(callback, digits)
        if manager:
            await exchange.handle_order_message(msg, **services)
        else:
            await p2p.p2p_amount_received(msg, state)
        return
    if key == "del":
        digits = digits[:-1]
    elif key == "clear":
        digits = ""
    else:
        digits = ("0" if key == "." and not digits else digits) + key
        if not valid_number(digits.removesuffix("."), places) or digits.count(".") > 1:
            return await callback.answer("Проверь количество цифр.")
    panel.data["digits"] = digits
    await callback.answer()
    await card(
        callback.message,
        "amount",
        f"<b>Сумма · {unit}</b>\n\n{digits or '0'} {unit}\n\nМожно ввести числом в чате.",
        reply_markup=number_pad(back),
    )


@router.callback_query(F.data.regexp(r"^page:[0-9]+$"))
async def read_page(callback: CallbackQuery):
    panel = current.get()
    page = int(callback.data.split(":")[1])
    if not panel.data.get("pages") or page >= len(panel.data["pages"][1]):
        return await callback.answer("Открой раздел заново.")
    await callback.answer()
    await panel.show_page(page)
