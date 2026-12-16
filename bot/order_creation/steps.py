# bot/order_creation/steps.py
"""
Модуль содержит классы, реализующие каждый шаг процесса создания заявки.
"""

import asyncio
from bot.keyboards.digits import number_pad, valid_number
from bot.utils.panel import current, keyboard as inline_rows
import logging
from secrets import token_hex
from time import monotonic
from abc import ABC, abstractmethod
from typing import Optional, Dict, Any
from aiogram.types import Message, CallbackQuery
from aiogram.fsm.context import FSMContext
from aiogram.utils.keyboard import InlineKeyboardBuilder

from .dto import OrderCreationData
from .exceptions import StepError
from .validators import validate_amount_rub, validate_crypto_address_for_type
from bot.utils.cards import card, replace_card
from bot.services.customer_queue import customer_queue_note
from bot.keyboards import (
    crypto_select_keyboard,
    currency_choice_keyboard,
    amount_select_keyboard,
    receipt_keyboard,
    order_info_keyboard,
    coupons_selection_keyboard
)
from bot.config.settings import config
from bot.services.fulfillment import fulfillment_settings
from bot.services.db.order_repository import ReserveUnavailable, ShopUnavailable
import html

logger = logging.getLogger(__name__)


class OrderCreationStep(ABC):
    def __init__(self, data: OrderCreationData, state: FSMContext):
        self.data = data
        self.state = state

    @abstractmethod
    async def process_message(self, message: Message, services: Dict[str, Any]) -> bool:
        pass

    @abstractmethod
    async def process_callback(self, callback: CallbackQuery, services: Dict[str, Any]) -> bool:
        pass

    @abstractmethod
    async def get_next_step(self) -> Optional['OrderCreationStep']:
        pass

    async def display(self, message: Message, services: Dict[str, Any]):
        pass


class SelectCryptoStep(OrderCreationStep):
    async def display(self, message: Message, services: Dict[str, Any]):
        logger.info(f"[{self.data.user_id}] Отображение шага SelectCryptoStep")
        crypto_api = services['crypto_api']
        prices = await crypto_api.get_all_prices()
        text = "📊 Актуальные курсы:\n"
        if prices["BTC"]:
            text += f"• ₿ BTC: {prices['BTC']:,.0f} ₽\n"
        if prices["LTC"]:
            text += f"• Ł LTC: {prices['LTC']:,.0f} ₽\n"
        text += "\nВыбери криптовалюту для покупки:"
        await card(message, "coin", text, reply_markup=crypto_select_keyboard())

    async def process_message(self, message: Message, services: Dict[str, Any]) -> bool:
        return False

    async def process_callback(self, callback: CallbackQuery, services: Dict[str, Any]) -> bool:
        logger.info(f"[{self.data.user_id}] Обработка callback {callback.data} на шаге SelectCryptoStep")
        if callback.data.startswith("buy_"):
            crypto_type = callback.data.split("_")[1]
            self.data.crypto_type = crypto_type
            await callback.answer()
            return True
        elif callback.data == "back_to_main":
            from bot.handlers.start import show_home
            self.data.crypto_type = None
            await show_home(callback.message, callback.from_user.first_name, edit=True)
            await callback.answer()
            return True
        return False

    async def get_next_step(self) -> Optional[OrderCreationStep]:
        if self.data.crypto_type:
            return SelectCurrencyStep(self.data, self.state)
        return None


class SelectCurrencyStep(OrderCreationStep):
    def _prompt(self) -> str:
        return f"<b>1/4 · Покупка {self.data.crypto_type}</b>\n\nВ чём хочешь указать сумму?"

    async def send_prompt(self, message: Message):
        await card(message, "amount", self._prompt(), reply_markup=currency_choice_keyboard(self.data.crypto_type))

    async def display(self, message: Message, services: Dict[str, Any]):
        await replace_card(message, "amount", self._prompt(), reply_markup=currency_choice_keyboard(self.data.crypto_type))

    async def process_message(self, message: Message, services: Dict[str, Any]) -> bool:
        return False

    async def process_callback(self, callback: CallbackQuery, services: Dict[str, Any]) -> bool:
        if callback.data.startswith("currency_rub_"):
            self.data.input_type = 'rub'
            await callback.answer()
            return True
        elif callback.data.startswith("currency_crypto_"):
            self.data.input_type = 'crypto'
            await callback.answer()
            return True
        elif callback.data == "back_to_crypto":
            self.data.back_to_crypto = True
            await callback.answer()
            return True
        return False

    async def get_next_step(self) -> Optional[OrderCreationStep]:
        if self.data.back_to_crypto:
            self.data.back_to_crypto = False
            return SelectCryptoStep(self.data, self.state)
        if self.data.input_type == 'rub':
            return EnterAmountRubStep(self.data, self.state)
        elif self.data.input_type == 'crypto':
            return EnterAmountCryptoStep(self.data, self.state)
        return None


class EnterAmountRubStep(OrderCreationStep):
    async def display(self, message: Message, services: Dict[str, Any]):
        db = services['db']
        order_service = services['order_service']
        self.data.market_rate = await order_service.get_shop_market_rate(self.data.crypto_type)
        if self.data.market_rate is None:
            raise StepError("Не удалось получить курс. Попробуй позже.")
        rate = await order_service.get_shop_rate(self.data.crypto_type, self.data.market_rate)
        if rate is None:
            raise StepError("Не удалось получить курс. Попробуй позже.")
        self.data.rate = rate
        min_net = float(await db.get_setting('min_amount', str(config.MIN_AMOUNT)))
        max_net = float(await db.get_setting('max_amount', str(config.MAX_AMOUNT)))
        standard_amounts = [1000, 3000, 5000, 10000, 20000, 50000, 100000, 200000, 500000]
        amounts = [a for a in standard_amounts if min_net <= a <= max_net]
        if not amounts:
            amounts = [int(min_net), int(max_net)]
            amounts = sorted(set(amounts))
        text = (
            f"💰 Покупка {self.data.crypto_type}\n\n"
            f"Курс покупки: {rate:,.0f} ₽\n\n"
            f"Выбери сумму без комиссии. Итог к оплате покажу на следующем шаге."
        )
        await replace_card(message, "amount", text, reply_markup=amount_select_keyboard(self.data.crypto_type, amounts))

    async def process_message(self, message: Message, services: Dict[str, Any]) -> bool:
        try:
            if current.get():
                current.get().data.pop("digits", None)
            raw = message.text.replace(",", ".").replace(" ", "")
            if not valid_number(raw, 2):
                raise ValueError
            amount = float(raw)
            if amount <= 0: raise ValueError
        except ValueError:
            await card(message, "amount", "Введи корректное положительное число.", reply_markup=number_pad("back_to_currency"))
            return False
        is_valid, error_msg = await validate_amount_rub(amount, services['db'])
        if not is_valid:
            await card(message, "amount", html.escape(error_msg), reply_markup=number_pad("back_to_currency"))
            return False
        self.data.amount = amount
        return True

    async def process_callback(self, callback: CallbackQuery, services: Dict[str, Any]) -> bool:
        if callback.data.startswith("amount_"):
            amount = int(callback.data.split("_")[2])
            is_valid, error_msg = await validate_amount_rub(amount, services['db'])
            if not is_valid:
                await callback.answer(f"❌ {error_msg}", show_alert=True)
                return False
            if current.get():
                current.get().data.pop("digits", None)
            self.data.amount = amount
            await callback.answer()
            return True
        elif callback.data.startswith("custom_amount_"):
            min_net = float(await services['db'].get_setting('min_amount', str(config.MIN_AMOUNT)))
            max_net = float(await services['db'].get_setting('max_amount', str(config.MAX_AMOUNT)))
            text = f"✏️ Введи желаемую сумму получения в рублях\n\nМинимум: {min_net:,.0f} ₽\nМаксимум: {max_net:,.0f} ₽\n\nМожно указать копейки."
            if current.get():
                current.get().data["digits"] = ""
            await replace_card(callback.message, "amount", text, reply_markup=number_pad("back_to_currency"))
            await callback.answer()
            return False
        elif callback.data == "back_to_currency":
            self.data.back_to_currency = True
            await callback.answer()
            return True
        return False

    async def get_next_step(self) -> Optional[OrderCreationStep]:
        if self.data.back_to_currency:
            self.data.back_to_currency = False
            return SelectCurrencyStep(self.data, self.state)
        if self.data.amount is not None:
            return PromoOrCouponStep(self.data, self.state)
        return None


class EnterAmountCryptoStep(OrderCreationStep):
    async def display(self, message: Message, services: Dict[str, Any]):
        order_service = services['order_service']
        self.data.market_rate = await order_service.get_shop_market_rate(self.data.crypto_type)
        if self.data.market_rate is None:
            raise StepError("Не удалось получить курс. Попробуй позже.")
        rate = await order_service.get_shop_rate(self.data.crypto_type, self.data.market_rate)
        if rate is None:
            raise StepError("Не удалось получить курс. Попробуй позже.")
        self.data.rate = rate
        text = f"💰 Покупка {self.data.crypto_type}\n\nКурс покупки: {rate:,.0f} ₽\n\nВведи количество {self.data.crypto_type}, которое хочешь получить (например, 0.001):"
        if current.get():
            current.get().data["digits"] = ""
        await replace_card(message, "amount", text, reply_markup=number_pad("back_to_currency"))

    async def process_message(self, message: Message, services: Dict[str, Any]) -> bool:
        try:
            if current.get():
                current.get().data.pop("digits", None)
            raw = message.text.replace(",", ".").replace(" ", "")
            if not valid_number(raw, 8):
                raise ValueError
            crypto_amount = float(raw)
            if crypto_amount <= 0: raise ValueError
        except ValueError:
            await card(message, "amount", "Введи корректное положительное число.", reply_markup=number_pad("back_to_currency"))
            return False
        net_equivalent = round(crypto_amount * self.data.rate, 2)
        is_valid, error_msg = await validate_amount_rub(net_equivalent, services['db'])
        if not is_valid:
            await card(message, "amount", html.escape(error_msg), reply_markup=number_pad("back_to_currency"))
            return False
        self.data.amount = crypto_amount
        self.data.net_equivalent = net_equivalent
        return True

    async def process_callback(self, callback: CallbackQuery, services: Dict[str, Any]) -> bool:
        if callback.data == "back_to_currency":
            self.data.back_to_currency = True
            await callback.answer()
            return True
        return False

    async def get_next_step(self) -> Optional[OrderCreationStep]:
        if self.data.back_to_currency:
            self.data.back_to_currency = False
            return SelectCurrencyStep(self.data, self.state)
        if self.data.amount is not None:
            return PromoOrCouponStep(self.data, self.state)
        return None


def _quote_number(value: float, places: int) -> str:
    return f"{value:,.{places}f}".rstrip("0").rstrip(".").replace(",", " ").replace(".", ",")


def _discount_buttons(coupons=()):
    return coupons_selection_keyboard(
        coupons, skip_cb="skip_promo_or_coupon", back_cb="back_to_amount"
    )


class PromoOrCouponStep(OrderCreationStep):
    async def _get_order_amount(self) -> float:
        if self.data.input_type == 'rub': return self.data.amount or 0
        elif self.data.input_type == 'crypto': return (self.data.amount or 0) * (self.data.rate or 0)
        return 0

    async def display(self, message: Message, services: Dict[str, Any]):
        db = services['db']
        order_amount = await self._get_order_amount()
        quote = await services['order_service'].calculate_order(
            crypto_type=self.data.crypto_type, input_type=self.data.input_type,
            amount=self.data.amount, rate=self.data.market_rate,
        )
        if not quote:
            raise StepError("Не удалось получить расчёт. Попробуй ещё раз.")
        if self.data.input_type == "rub":
            entered = f"{_quote_number(self.data.amount, 2)} ₽"
        else:
            entered = f"{_quote_number(self.data.amount, 8)} {self.data.crypto_type}"
        preview = (
            "<b>2/4 · Предварительный расчёт</b>\n\n"
            f"Введённая сумма · <b>{entered}</b>\n"
            f"Получишь · {_quote_number(quote['amount_crypto'], 8)} {self.data.crypto_type}\n"
            f"Итого без скидки · {_quote_number(quote['gross_amount'], 2)} ₽\n\n"
            "Заявка не создана. Пока ничего не переводи.\n\n"
        )
        coupons = await db.get_user_coupons(self.data.user_id)
        valid_coupons = []
        for c in coupons:
            ok, _, _ = await db.validate_coupon(c.code, self.data.user_id, order_amount)
            if ok: valid_coupons.append(c)
        if valid_coupons:
            prompt = "Выбери купон, введи код или нажми «Пропустить»."
        else:
            prompt = "Пришли промокод или нажми «Пропустить»."
        await card(message, "bonus", preview + prompt, reply_markup=_discount_buttons(valid_coupons))
        await db.users.record_acquisition_step(self.data.user_id, "quote")

    async def process_message(self, message: Message, services: Dict[str, Any]) -> bool:
        code = message.text.strip()
        db = services['db']
        is_valid_promo, promo_msg, discount = await db.validate_promo_code(code, self.data.user_id)
        if is_valid_promo:
            self.data.clear_discount()
            self.data.promo_code = code
            self.data.discount_percent = discount
            return True
        order_amount = await self._get_order_amount()
        is_valid_coupon, coupon_msg, coupon = await db.coupons.validate_coupon(code, self.data.user_id, order_amount)
        if is_valid_coupon and coupon:
            self.data.coupon_id = coupon.id
            self.data.coupon_code = coupon.code
            self.data.coupon_discount_type = coupon.discount_type
            self.data.coupon_discount_value = coupon.discount_value
            self.data.coupon_discount_on = coupon.discount_on
            return True
        await card(message, "bonus", "Код недоступен. Попробуй снова.", reply_markup=_discount_buttons())
        return False

    async def process_callback(self, callback: CallbackQuery, services: Dict[str, Any]) -> bool:
        if callback.data == "skip_promo_or_coupon":
            await callback.answer()
            return True
        elif callback.data == "back_to_amount":
            self.data.clear_discount()
            self.data.amount = self.data.net_equivalent = None
            self.data.back_to_amount = True
            await callback.answer()
            return True
        elif callback.data.startswith("apply_coupon_"):
            code = callback.data.split("_", 2)[2]
            order_amount = await self._get_order_amount()
            is_valid, msg, coupon = await services['db'].validate_coupon(code, self.data.user_id, order_amount)
            if is_valid:
                self.data.coupon_id = coupon.id
                self.data.coupon_code = coupon.code
                self.data.coupon_discount_type = coupon.discount_type
                self.data.coupon_discount_value = coupon.discount_value
                self.data.coupon_discount_on = coupon.discount_on
                await callback.answer()
                return True
            else:
                await callback.answer(f"❌ {msg}", show_alert=True)
                return False
        elif callback.data == "promo_manual":
            await card(callback.message, "bonus", "Пришли код или нажми «Пропустить».", reply_markup=_discount_buttons())
            await callback.answer()
            return False
        return False

    async def get_next_step(self) -> Optional[OrderCreationStep]:
        if self.data.back_to_amount:
            self.data.back_to_amount = False
            return EnterAmountRubStep(self.data, self.state) if self.data.input_type == 'rub' else EnterAmountCryptoStep(self.data, self.state)
        return EnterWalletStep(self.data, self.state)


class EnterWalletStep(OrderCreationStep):
    async def display(self, message: Message, services: Dict[str, Any]):
        kb = InlineKeyboardBuilder()
        if self.data.wallet_address:
            kb.button(text=f"Прежний · …{self.data.wallet_address[-6:]}", callback_data="choose:previous")
        if current.get():
            rows = await services["db"].clients.addresses(self.data.user_id, self.data.crypto_type)
            for key, (_, addr) in rows.items():
                kb.button(text=f"{addr[:6]}…{addr[-6:]}", callback_data=f"choose:{key}")
        kb.button(text="‹ Назад", callback_data="back_to_promo")
        kb.button(text="Отменить", callback_data="cancel_order_creation")
        await card(message, "wallet", f"<b>3/4 · Адрес {self.data.crypto_type}</b>\n\nПришли публичный адрес кошелька. Проверь сеть у получателя.",
                   reply_markup=kb.adjust(1).as_markup())

    async def process_message(self, message: Message, services: Dict[str, Any]) -> bool:
        address = message.text.strip()
        is_valid, error_msg = await validate_crypto_address_for_type(address, self.data.crypto_type)
        if not is_valid:
            await card(message, "wallet", f"{error_msg}. Попробуй ещё раз.", reply_markup=inline_rows([("‹ Назад","back_to_promo")]))
            return False
        self.data.wallet_address = address
        return True

    async def process_callback(self, callback: CallbackQuery, services: Dict[str, Any]) -> bool:
        if callback.data == "back_to_promo":
            self.data.clear_discount()
            self.data.back_to_promo = True
            await callback.answer()
            return True
        return False

    async def get_next_step(self) -> Optional[OrderCreationStep]:
        if self.data.back_to_promo:
            self.data.back_to_promo = False
            return PromoOrCouponStep(self.data, self.state)
        if self.data.wallet_address:
            return ConfirmationStep(self.data, self.state)
        return None


class ConfirmationStep(OrderCreationStep):
    def __init__(self, data: OrderCreationData, state: FSMContext):
        super().__init__(data, state)
        self._confirmation_lock = asyncio.Lock()

    async def display(self, message: Message, services: Dict[str, Any]):
        order_service = services['order_service']
        self.data.market_rate = await order_service.get_shop_market_rate(self.data.crypto_type)
        if self.data.market_rate is None:
            raise StepError("Не удалось обновить курс. Попробуй позже.")
        calc_result = await order_service.calculate_order(
            crypto_type=self.data.crypto_type,
            input_type=self.data.input_type,
            amount=self.data.amount,
            discount_percent=self.data.discount_percent,
            rate=self.data.market_rate,
            coupon_data={'discount_type': self.data.coupon_discount_type, 'discount_value': self.data.coupon_discount_value, 'discount_on': self.data.coupon_discount_on} if self.data.coupon_id else None
        )
        if not calc_result:
            raise StepError("Не удалось рассчитать заявку. Попробуй позже.")

        self.data.rate = calc_result['rate']
        self.data.gross_amount = calc_result['gross_amount']
        self.data.net_amount = calc_result['net_amount']
        self.data.amount_crypto = calc_result['amount_crypto']
        self.data.fee_percent = calc_result['fee_percent']
        self.data.commission_rub = calc_result.get('commission_rub', 0)
        self.data.network_fee_rub = calc_result.get('network_fee_rub', 0)
        self.data.network_fee_crypto = calc_result.get('network_fee_crypto', 0)

        text = (
            "<b>4/4 · Проверь данные перед оплатой</b>\n\n"
            f"Отдашь  <b>{self.data.gross_amount:,.2f} ₽</b>\n"
            f"Получишь  <b>{self.data.amount_crypto:.8f} {self.data.crypto_type}</b>\n\n"
            f"Курс  {self.data.rate:,.0f} ₽ за 1 {self.data.crypto_type}\n"
            f"Кошелёк  <code>{html.escape(self.data.wallet_address)}</code>\n"
        )
        if self.data.discount_percent:
            text += f"Промокод  {self.data.discount_percent}%\n"
        if self.data.coupon_code:
            text += f"Купон  {html.escape(self.data.coupon_code)}\n"

        if calc_result['markup_floor_applied'] and (self.data.discount_percent or self.data.coupon_code):
            text += f"Минимальная надценка за покупку — {calc_result['minimum_markup_rub']:,.2f} ₽.\n"

        db = services['db']
        self._offer = await fulfillment_settings(db.settings, self.data.crypto_type)
        mode = await db.get_setting("ops_mode","normal")
        stopped = mode=="closed" or await db.get_setting("ops_stop","0")=="1"
        night_limit = int(await db.get_setting("ops_night_max","0"))
        self._quote_token = token_hex(5)
        self._quote_until = monotonic() + 300
        self._express_available = False
        instant_details = await db.get_payment_mode() == "auto" or await db.get_manual_payment_source() == "auto"
        if stopped:
            text += "\nНовые покупки временно приостановлены. Не переводите деньги."
        elif mode=="night" and round((self.data.gross_amount+self._offer["surcharge"])*100)>night_limit:
            text += f"\nНочной лимит с доплатой · {night_limit/100:,.2f} ₽."
        elif self._offer["enabled"] and instant_details:
            has_fresh_balance = False
            for wallet in await db.get_all_wallets(crypto_type=self.data.crypto_type):
                has_fresh_balance |= await services["wallet_manager"].refresh_confirmed_reserve(wallet)
            reserve_units = round(self.data.amount_crypto * 100_000_000) + calc_result["network_fee_sat"]
            self._express_available = has_fresh_balance and await db.orders.has_express_reserve(
                self.data.crypto_type, reserve_units, self._offer["minimum_left"],
            )

        keyboard = InlineKeyboardBuilder()
        if self._express_available:
            fast_price = self.data.gross_amount + self._offer["surcharge"]
            text += (
                f"\n<b>Из резерва</b> · {fast_price:,.2f} ₽ "
                f"(доплата {self._offer['surcharge']:,} ₽)\n"
                f"Ориентир отправки: {self._offer['express_minutes']} мин после проверки оплаты.\n"
                f"На оплату и чек: {self._offer['reserve_minutes']} мин после получения заявки.\n"
            )
            keyboard.button(text=f"⚡ Из резерва · {fast_price:,.2f} ₽", callback_data=f"shop_buy_fast_{self._quote_token}")
        elif self._offer["enabled"]:
            text += "\nБыстрый обмен на эту сумму сейчас недоступен.\n"
        if mode=="normal" and not stopped:
            keyboard.button(text=f"Под закупку · {self.data.gross_amount:,.2f} ₽", callback_data=f"shop_buy_standard_{self._quote_token}")
        elif mode=="night" and not stopped:
            text += "\nНочью доступна только покупка из резерва."
        keyboard.button(text="Изменить сумму", callback_data="edit:amount")
        keyboard.button(text="Изменить адрес", callback_data="edit:wallet")
        keyboard.button(text="Отзывы по обменам", callback_data="quote_verified_reviews")
        keyboard.button(text="Отмена", callback_data="cancel_order_creation")
        if mode=="normal" and not stopped:
            text += f"\nПод закупку: ориентир {self._offer['standard_minutes']} мин после проверки оплаты.\n"
        text += "\nРасчёт действует 5 минут."
        await card(message, "check", text, reply_markup=keyboard.adjust(1).as_markup(), parse_mode="HTML")

    async def process_callback(self, callback: CallbackQuery, services: Dict[str, Any]) -> bool:
        async with self._confirmation_lock:
            return await self._confirm(callback, services)

    async def _confirm(self, callback: CallbackQuery, services: Dict[str, Any]) -> bool:
        if callback.data.startswith("shop_buy_"):
            if not hasattr(self, "_quote_token") or callback.data.rsplit("_", 1)[-1] != self._quote_token:
                await callback.answer("Обновляю расчёт. Проверь цену ещё раз.", show_alert=True)
                await self.display(callback.message, services)
                return False
            if monotonic() >= self._quote_until:
                await callback.answer("Расчёт устарел. Показываю новую цену.", show_alert=True)
                await self.display(callback.message, services)
                return False
            express = callback.data == f"shop_buy_fast_{self._quote_token}"
            db = services["db"]
            instant_details = await db.get_payment_mode() == "auto" or await db.get_manual_payment_source() == "auto"
            if express and (
                not instant_details or not self._express_available
                or not (await fulfillment_settings(services["db"].settings, self.data.crypto_type))["enabled"]
            ):
                await callback.answer("Быстрый вариант недоступен. Выбери другой способ.", show_alert=True)
                await self.display(callback.message, services)
                return False
            if self.data.order_id:
                await callback.answer("Заявка уже создана.", show_alert=True)
                return True

            user_service = services.get('user_service')
            if user_service:
                try:
                    await user_service.register_or_update(self.data.user_id, self.data.username, None, None, bot=callback.bot)
                except Exception:
                    await callback.answer("Ошибка регистрации пользователя.", show_alert=True)
                    return True

            surcharge = self._offer["surcharge"] if express else 0
            try:
                order_id = await services['order_service'].create_order(
                    request_id=self.data.request_id,
                    user_id=self.data.user_id,
                    username=self.data.username,
                    crypto_type=self.data.crypto_type,
                    amount_rub=self.data.gross_amount + surcharge,
                    amount_crypto=self.data.amount_crypto,
                    rate=self.data.rate,
                    fee_percent=self.data.fee_percent,
                    crypto_address=self.data.wallet_address,
                    promo_code=self.data.promo_code,
                    discount_percent=self.data.discount_percent,
                    coupon_id=self.data.coupon_id,
                    commission_rub=self.data.commission_rub + surcharge,
                    network_fee_rub=self.data.network_fee_rub,
                    network_fee_crypto=self.data.network_fee_crypto,
                    speed_surcharge_rub=surcharge,
                    reserve_minutes=self._offer["reserve_minutes"] if express else 0,
                    minimum_reserve_units=self._offer["minimum_left"] if express else 0,
                )
            except ShopUnavailable as error:
                await callback.answer(str(error), show_alert=True)
                await self.display(callback.message, services)
                return False
            except ReserveUnavailable:
                await callback.answer("Резерв закончился. Выбери доступный вариант.", show_alert=True)
                await self.display(callback.message, services)
                return False
            self.data.gross_amount += surcharge
            self.data.commission_rub += surcharge
            db = services['db']
            order = await db.get_order(order_id)
            self.data.public_order_number = order.public_order_number if order and order.public_order_number else order_id
            self.data.order_id = order_id
            if current.get():
                current.get().watch = order_id
            await self._send_payment_info(callback, services, express)
            await callback.answer()
            return True
        elif callback.data.startswith("cancel_order_"):
            await replace_card(callback.message, "home", "❌ Создание заявки отменено.")
            await callback.answer()
            return True
        return False

    async def process_message(self, message: Message, services: Dict[str, Any]) -> bool:
        return False

    async def get_next_step(self) -> Optional[OrderCreationStep]:
        return None

    async def _send_payment_info(self, callback: CallbackQuery, services: Dict[str, Any], express: bool):
        db = services['db']
        payment_service = services['payment_service']

        payment_mode = await db.get_payment_mode()
        payment_source = await db.get_manual_payment_source()
        payment_info = await payment_service.get_bank_details_for_order(payment_mode, payment_source)

        fulfillment_note = (
            f"⚡ Из резерва. Оплати и отправь чек в течение {self._offer['reserve_minutes']} мин. "
            "После истечения срока свяжись с поддержкой перед оплатой.\n"
            f"Ориентир отправки после проверки оплаты: {self._offer['express_minutes']} мин."
            if express else
            f"Под закупку. Ориентир отправки после проверки оплаты: {self._offer['standard_minutes']} мин."
        )

        if not payment_info['success'] or (express and not payment_info['auto']):
            await db.orders.update_order_status(self.data.order_id, "cancelled", expected_status="pending")
            if current.get():
                current.get().watch = None
            await card(callback.message, "orders", "Заявка отменена. Реквизиты недоступны. Ничего не переводи.")
            return

        display_order_number = self.data.public_order_number or self.data.order_id

        if payment_info['auto']:
            await db.set_order_manual_payment_details(self.data.order_id,
                "\n".join(payment_info[k] for k in ("bank_name", "card_number", "holder_name")))
            safe_card = html.escape(payment_info['card_number'])
            safe_holder = html.escape(payment_info['holder_name'])
            text = (
                f"✅ <b>Заявка #{display_order_number} создана!</b>\n\n"
                f"💳 <b>Реквизиты для оплаты:</b>\n"
                f"Банк: {html.escape(payment_info['bank_name'])}\n"
                f"Карта: <code>{safe_card}</code>\n"
                f"Получатель: {safe_holder}\n\n"
                f"💰 <b>Сумма к переводу:</b> {self.data.gross_amount:,.2f} ₽\n"
                f"💵 <b>Получишь:</b> {self.data.amount_crypto:.8f} {self.data.crypto_type} "
                f"(эквивалент {self.data.net_amount:,.0f} ₽)\n\n"
                f"⚠️ <b>Важно!</b> После оплаты нажми «Прикрепить чек» и отправь PDF из банка.\n\n"
                + fulfillment_note
            )
            await card(callback.message, "pay", text, reply_markup=receipt_keyboard(self.data.order_id), parse_mode="HTML")

        else:
            text = (
                f"✅ <b>Заявка #{display_order_number} создана!</b>\n\n"
                f"Дождись реквизитов в этом чате. До их получения ничего не переводи.\n\n"
                f"💰 <b>Сумма к переводу:</b> {self.data.gross_amount:,.2f} ₽\n"
                f"💵 <b>Получишь:</b> {self.data.amount_crypto:.8f} {self.data.crypto_type} "
                f"(эквивалент {self.data.net_amount:,.0f} ₽)\n\n"
                + fulfillment_note
            )
            await db.admin_queue.enqueue_details(self.data.order_id)
            text += await customer_queue_note(db, self.data.user_id, self.data.order_id)
            await card(callback.message, "orders", text, reply_markup=order_info_keyboard(self.data.order_id), parse_mode="HTML")
