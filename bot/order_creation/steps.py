# bot/order_creation/steps.py
"""
Модуль содержит классы, реализующие каждый шаг процесса создания заявки.
"""

import asyncio
import logging
from secrets import token_hex
from time import monotonic
from datetime import datetime
from abc import ABC, abstractmethod
from typing import Optional, Dict, Any
from aiogram.types import Message, CallbackQuery
from aiogram.fsm.context import FSMContext
from aiogram.utils.keyboard import InlineKeyboardBuilder

from .dto import OrderCreationData
from .exceptions import ValidationError, StepError
from .validators import validate_amount_rub, validate_crypto_address_for_type, validate_promo_code_format
from bot.keyboards import (
    crypto_select_keyboard,
    currency_choice_keyboard,
    amount_select_keyboard,
    cancel_creation_keyboard,
    receipt_keyboard,
    order_info_keyboard,
    admin_order_keyboard,
    manual_pending_keyboard,
    auto_pending_keyboard,
    receipt_received_keyboard,
    main_menu_keyboard,
    coupons_selection_keyboard
)
from bot.config.settings import config
from bot.services.fulfillment import fulfillment_settings
from bot.services.db.order_repository import ReserveUnavailable
from bot.admin.main import notify_admins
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
        text += "\nВыберите криптовалюту для покупки:"
        await message.answer(text, reply_markup=crypto_select_keyboard())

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
            await callback.message.delete()
            await callback.message.answer("Главное меню:", reply_markup=main_menu_keyboard())
            await callback.answer()
            return True
        return False

    async def get_next_step(self) -> Optional[OrderCreationStep]:
        if self.data.crypto_type:
            return SelectCurrencyStep(self.data, self.state)
        return None


class SelectCurrencyStep(OrderCreationStep):
    def _prompt(self) -> str:
        return f"<b>Покупка {self.data.crypto_type}</b>\n\nВ какой валюте указать сумму?"

    async def send_prompt(self, message: Message):
        await message.answer(self._prompt(), reply_markup=currency_choice_keyboard(self.data.crypto_type))

    async def display(self, message: Message, services: Dict[str, Any]):
        await message.edit_text(self._prompt(), reply_markup=currency_choice_keyboard(self.data.crypto_type))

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
            raise StepError("Не удалось получить курс. Попробуйте позже.")
        rate = await order_service.get_shop_rate(self.data.crypto_type, self.data.market_rate)
        if rate is None:
            raise StepError("Не удалось получить курс. Попробуйте позже.")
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
            f"Выберите сумму покупки без комиссии. Итог к переводу покажем на следующем шаге."
        )
        await message.edit_text(text, reply_markup=amount_select_keyboard(self.data.crypto_type, amounts))

    async def process_message(self, message: Message, services: Dict[str, Any]) -> bool:
        try:
            amount = float(message.text.replace(",", "."))
            if amount <= 0: raise ValueError
        except ValueError:
            await message.answer("❌ Введите корректное положительное число.")
            return False
        is_valid, error_msg = await validate_amount_rub(amount, services['db'])
        if not is_valid:
            await message.answer(f"❌ {error_msg}")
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
            self.data.amount = amount
            await callback.answer()
            return True
        elif callback.data.startswith("custom_amount_"):
            min_net = float(await services['db'].get_setting('min_amount', str(config.MIN_AMOUNT)))
            max_net = float(await services['db'].get_setting('max_amount', str(config.MAX_AMOUNT)))
            text = f"✏️ Введите желаемую сумму получения в рублях\n\nМинимум: {min_net:,.0f} ₽\nМаксимум: {max_net:,.0f} ₽\n\nВведите целое число:"
            await callback.message.edit_text(text)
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
            raise StepError("Не удалось получить курс. Попробуйте позже.")
        rate = await order_service.get_shop_rate(self.data.crypto_type, self.data.market_rate)
        if rate is None:
            raise StepError("Не удалось получить курс. Попробуйте позже.")
        self.data.rate = rate
        text = f"💰 Покупка {self.data.crypto_type}\n\nКурс покупки: {rate:,.0f} ₽\n\nВведите количество {self.data.crypto_type}, которое хотите получить (например, 0.001):"
        await message.edit_text(text)

    async def process_message(self, message: Message, services: Dict[str, Any]) -> bool:
        try:
            crypto_amount = float(message.text.replace(",", "."))
            if crypto_amount <= 0: raise ValueError
        except ValueError:
            await message.answer("❌ Введите корректное положительное число.")
            return False
        net_equivalent = round(crypto_amount * self.data.rate, 2)
        is_valid, error_msg = await validate_amount_rub(net_equivalent, services['db'])
        if not is_valid:
            await message.answer(f"❌ Сумма в рублях эквивалентна {net_equivalent:,.0f} ₽. {error_msg}")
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
            raise StepError("Не удалось получить расчёт. Попробуйте ещё раз.")
        preview = (
            "<b>Предварительный расчёт</b>\n\n"
            f"К переводу  <b>{quote['gross_amount']:,.0f} ₽</b>\n"
            f"Получаете  <b>{quote['amount_crypto']:.8f} {self.data.crypto_type}</b>\n\n"
        )
        coupons = await db.get_user_coupons(self.data.user_id)
        valid_coupons = []
        for c in coupons:
            ok, _, _ = await db.validate_coupon(c.code, self.data.user_id, order_amount)
            if ok: valid_coupons.append(c)
        if valid_coupons:
            text = f"🎁 <b>У вас есть купоны!</b>\n\nВыберите купон для скидки или пропустите этот шаг.\n\nСумма покупки без комиссии: {order_amount:,.0f} ₽"
            keyboard = coupons_selection_keyboard(valid_coupons, skip_cb="skip_promo_or_coupon")
            await message.answer(preview + text, reply_markup=keyboard, parse_mode="HTML")
        else:
            text = f"🎁 <b>Промокод или купон</b>\n\nЕсли у вас есть промокод или купон, введите его ниже.\nИли нажмите «Пропустить», чтобы продолжить без скидки."
            keyboard = InlineKeyboardBuilder().button(text="⏩ Пропустить", callback_data="skip_promo_or_coupon").button(text="🔙 Назад", callback_data="back_to_amount").as_markup()
            await message.answer(preview + text, reply_markup=keyboard, parse_mode="HTML")
        await db.users.record_acquisition_step(self.data.user_id, "quote")

    async def process_message(self, message: Message, services: Dict[str, Any]) -> bool:
        code = message.text.strip()
        db = services['db']
        is_valid_promo, promo_msg, discount = await db.validate_promo_code(code, self.data.user_id)
        if is_valid_promo:
            self.data.promo_code = code
            self.data.discount_percent = discount
            await message.answer(f"✅ {html.escape(promo_msg)} Скидка: {discount}%")
            return True
        order_amount = await self._get_order_amount()
        is_valid_coupon, coupon_msg, coupon = await db.coupons.validate_coupon(code, self.data.user_id, order_amount)
        if is_valid_coupon and coupon:
            self.data.coupon_id = coupon.id
            self.data.coupon_code = coupon.code
            self.data.coupon_discount_type = coupon.discount_type
            self.data.coupon_discount_value = coupon.discount_value
            self.data.coupon_discount_on = coupon.discount_on
            await message.answer(f"✅ {coupon_msg}\nСкидка: {coupon.discount_value}{'%' if coupon.discount_type == 'percent' else '₽'} на {'всю сумму' if coupon.discount_on == 'order' else 'комиссию'}")
            return True
        await message.answer("❌ Код не найден или не может быть применён. Попробуйте ещё раз или нажмите «Пропустить».")
        return False

    async def process_callback(self, callback: CallbackQuery, services: Dict[str, Any]) -> bool:
        if callback.data == "skip_promo_or_coupon":
            await callback.answer()
            return True
        elif callback.data == "back_to_amount":
            self.data.back_to_amount = True
            await callback.answer()
            return True
        elif callback.data.startswith("apply_coupon_"):
            code = callback.data.split("_")[2]
            order_amount = await self._get_order_amount()
            is_valid, msg, coupon = await services['db'].validate_coupon(code, self.data.user_id, order_amount)
            if is_valid:
                self.data.coupon_id = coupon.id
                self.data.coupon_code = coupon.code
                self.data.coupon_discount_type = coupon.discount_type
                self.data.coupon_discount_value = coupon.discount_value
                self.data.coupon_discount_on = coupon.discount_on
                await callback.message.answer(f"✅ Купон {code} применён!\nСкидка: {coupon.discount_value}{'%' if coupon.discount_type == 'percent' else '₽'} на {'всю сумму' if coupon.discount_on == 'order' else 'комиссию'}")
                await callback.answer()
                return True
            else:
                await callback.answer(f"❌ {msg}", show_alert=True)
                return False
        elif callback.data == "promo_manual":
            await callback.message.answer("🎁 <b>Промокод</b>\n\nВведите код промокода или нажмите «Пропустить»:", reply_markup=InlineKeyboardBuilder().button(text="⏩ Пропустить", callback_data="skip_promo_or_coupon").as_markup())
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
        keyboard = InlineKeyboardBuilder().button(text="❌ Отменить", callback_data="cancel_order_creation").button(text="🔙 Назад", callback_data="back_to_promo").adjust(1)
        await message.answer(f"Введите адрес вашего {self.data.crypto_type}-кошелька:", reply_markup=keyboard.as_markup())

    async def process_message(self, message: Message, services: Dict[str, Any]) -> bool:
        address = message.text.strip()
        is_valid, error_msg = await validate_crypto_address_for_type(address, self.data.crypto_type)
        if not is_valid:
            await message.answer(f"❌ {error_msg}. Попробуйте ещё раз:")
            return False
        self.data.wallet_address = address
        return True

    async def process_callback(self, callback: CallbackQuery, services: Dict[str, Any]) -> bool:
        if callback.data == "back_to_promo":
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
            raise StepError("Не удалось обновить курс. Попробуйте позже.")
        calc_result = await order_service.calculate_order(
            crypto_type=self.data.crypto_type,
            input_type=self.data.input_type,
            amount=self.data.amount,
            discount_percent=self.data.discount_percent,
            rate=self.data.market_rate,
            coupon_data={'discount_type': self.data.coupon_discount_type, 'discount_value': self.data.coupon_discount_value, 'discount_on': self.data.coupon_discount_on} if self.data.coupon_id else None
        )
        if not calc_result:
            raise StepError("Не удалось рассчитать заявку. Попробуйте позже.")

        self.data.rate = calc_result['rate']
        self.data.gross_amount = calc_result['gross_amount']
        self.data.net_amount = calc_result['net_amount']
        self.data.amount_crypto = calc_result['amount_crypto']
        self.data.fee_percent = calc_result['fee_percent']
        self.data.commission_rub = calc_result.get('commission_rub', 0)
        self.data.network_fee_rub = calc_result.get('network_fee_rub', 0)
        self.data.network_fee_crypto = calc_result.get('network_fee_crypto', 0)

        text = (
            "<b>Проверьте заявку</b>\n\n"
            f"Отдаёте  <b>{self.data.gross_amount:,.0f} ₽</b>\n"
            f"Получаете  <b>{self.data.amount_crypto:.8f} {self.data.crypto_type}</b>\n\n"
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
        self._quote_token = token_hex(5)
        self._quote_until = monotonic() + 300
        self._express_available = False
        instant_details = await db.get_payment_mode() == "auto" or await db.get_manual_payment_source() == "auto"
        if self._offer["enabled"] and instant_details:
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
                f"\n<b>Из резерва</b> · {fast_price:,.0f} ₽ "
                f"(доплата {self._offer['surcharge']:,} ₽)\n"
                f"Ориентир отправки: {self._offer['express_minutes']} мин после проверки оплаты.\n"
                f"На оплату и чек: {self._offer['reserve_minutes']} мин после получения заявки.\n"
            )
            keyboard.button(text=f"⚡ Из резерва · {fast_price:,.0f} ₽", callback_data=f"shop_buy_fast_{self._quote_token}")
        elif self._offer["enabled"]:
            text += "\nБыстрый обмен на эту сумму сейчас недоступен.\n"
        keyboard.button(text=f"Под закупку · {self.data.gross_amount:,.0f} ₽", callback_data=f"shop_buy_standard_{self._quote_token}")
        keyboard.button(text="Отзывы по обменам", callback_data="quote_verified_reviews")
        keyboard.button(text="Отмена", callback_data="cancel_order_creation")
        text += f"\nПод закупку: ориентир {self._offer['standard_minutes']} мин после проверки оплаты.\n"
        text += "\nРасчёт действует 5 минут."
        await message.answer(text, reply_markup=keyboard.adjust(1).as_markup(), parse_mode="HTML")

    async def process_callback(self, callback: CallbackQuery, services: Dict[str, Any]) -> bool:
        async with self._confirmation_lock:
            return await self._confirm(callback, services)

    async def _confirm(self, callback: CallbackQuery, services: Dict[str, Any]) -> bool:
        if callback.data.startswith("shop_buy_"):
            if not hasattr(self, "_quote_token") or callback.data.rsplit("_", 1)[-1] != self._quote_token:
                await callback.answer("Откройте актуальный расчёт покупки.", show_alert=True)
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
                await callback.answer("Быстрый вариант недоступен. Выберите другой способ.", show_alert=True)
                await self.display(callback.message, services)
                return False
            if self.data.order_id:
                await callback.answer("Заявка уже создана.", show_alert=True)
                return True

            user_service = services.get('user_service')
            if user_service:
                try:
                    await user_service.register_or_update(self.data.user_id, self.data.username, None, None, bot=callback.bot)
                except Exception as e:
                    await callback.answer("Ошибка регистрации пользователя.", show_alert=True)
                    return True

            surcharge = self._offer["surcharge"] if express else 0
            try:
                order_id = await services['order_service'].create_order(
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
            except ReserveUnavailable:
                await callback.answer("Резерв закончился. Выберите доступный вариант.", show_alert=True)
                await self.display(callback.message, services)
                return False
            self.data.gross_amount += surcharge
            self.data.commission_rub += surcharge
            db = services['db']
            order = await db.get_order(order_id)
            self.data.public_order_number = order.public_order_number if order and order.public_order_number else order_id
            self.data.order_id = order_id
            if self.data.coupon_id:
                await db.coupons.use_coupon(self.data.coupon_id, self.data.user_id, order_id)
            await self._send_payment_info(callback, services, express)
            await callback.answer()
            return True
        elif callback.data.startswith("cancel_order_"):
            await callback.message.edit_text("❌ Создание заявки отменено.")
            await callback.answer()
            return True
        return False

    async def process_message(self, message: Message, services: Dict[str, Any]) -> bool:
        return False

    async def get_next_step(self) -> Optional[OrderCreationStep]:
        return None

    async def _send_payment_info(self, callback: CallbackQuery, services: Dict[str, Any], express: bool):
        bot = services['bot']
        db = services['db']
        payment_service = services['payment_service']

        payment_mode = await db.get_payment_mode()
        payment_source = await db.get_manual_payment_source()
        payment_info = await payment_service.get_bank_details_for_order(payment_mode, payment_source)

        fulfillment_note = (
            f"⚡ Из резерва. Оплатите и отправьте чек в течение {self._offer['reserve_minutes']} мин. "
            "После истечения срока свяжитесь с поддержкой перед оплатой.\n"
            f"Ориентир отправки после проверки оплаты: {self._offer['express_minutes']} мин."
            if express else
            f"Под закупку. Ориентир отправки после проверки оплаты: {self._offer['standard_minutes']} мин."
        )

        if not payment_info['success'] or (express and not payment_info['auto']):
            await db.orders.update_order_status(self.data.order_id, "cancelled", expected_status="pending")
            await callback.message.answer(f"❌ {payment_info.get('error', 'Реквизиты для быстрого обмена недоступны.')}")
            return

        display_order_number = self.data.public_order_number or self.data.order_id

        if payment_info['auto']:
            safe_card = html.escape(payment_info['card_number'])
            safe_holder = html.escape(payment_info['holder_name'])
            text = (
                f"✅ <b>Заявка #{display_order_number} создана!</b>\n\n"
                f"💳 <b>Реквизиты для оплаты:</b>\n"
                f"Банк: {payment_info['bank_name']}\n"
                f"Карта: <code>{safe_card}</code>\n"
                f"Получатель: {safe_holder}\n\n"
                f"💰 <b>Сумма к переводу:</b> {self.data.gross_amount:,.0f} ₽\n"
                f"💵 <b>Вы получите:</b> {self.data.amount_crypto:.8f} {self.data.crypto_type} "
                f"(эквивалент {self.data.net_amount:,.0f} ₽)\n\n"
                f"⚠️ <b>Важно!</b> После оплаты нажмите кнопку «Прикрепить чек» и отправьте PDF-файл с чеком.\n\n"
                + fulfillment_note
            )
            await callback.message.answer(text, reply_markup=receipt_keyboard(self.data.order_id), parse_mode="HTML")

            safe_username = html.escape(self.data.username) if self.data.username else 'N/A'
            safe_address = html.escape(self.data.wallet_address)
            admin_text = (
                f"🔔 <b>Новая заявка #{display_order_number}!</b>\n\n"
                f"Пользователь: @{safe_username} (ID: {self.data.user_id})\n"
                f"Крипта: {self.data.crypto_type}\n"
                f"Сумма к оплате: {self.data.gross_amount:,.0f} ₽\n"
                f"Сумма к получению: {self.data.net_amount:,.0f} ₽ → {self.data.amount_crypto:.8f} {self.data.crypto_type}\n"
                f"Кошелек: <code>{safe_address}</code>\n"
                f"Время: {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}"
            )
            if self.data.promo_code: admin_text += f"\nПромокод: {self.data.promo_code} (-{self.data.discount_percent}%)"
            if express:
                admin_text += "\n⚡ Быстрый обмен из резерва"
            await notify_admins(bot, admin_text, reply_markup=auto_pending_keyboard(self.data.order_id))

        else:
            text = (
                f"✅ <b>Заявка #{display_order_number} создана!</b>\n\n"
                f"Ожидайте, администратор отправит вам реквизиты для оплаты в ближайшее время.\n\n"
                f"💰 <b>Сумма к переводу:</b> {self.data.gross_amount:,.0f} ₽\n"
                f"💵 <b>Вы получите:</b> {self.data.amount_crypto:.8f} {self.data.crypto_type} "
                f"(эквивалент {self.data.net_amount:,.0f} ₽)\n\n"
                + fulfillment_note
            )
            await callback.message.answer(text, reply_markup=order_info_keyboard(self.data.order_id), parse_mode="HTML")

            safe_username = html.escape(self.data.username) if self.data.username else 'N/A'
            safe_address = html.escape(self.data.wallet_address)
            admin_text = (
                f"🔔 <b>Новая заявка #{display_order_number} (ручной режим)!</b>\n\n"
                f"Пользователь: @{safe_username} (ID: {self.data.user_id})\n"
                f"Крипта: {self.data.crypto_type}\n"
                f"Сумма к оплате: {self.data.gross_amount:,.0f} ₽\n"
                f"Сумма к получению: {self.data.net_amount:,.0f} ₽ → {self.data.amount_crypto:.8f} {self.data.crypto_type}\n"
                f"Кошелек: <code>{safe_address}</code>\n"
                f"Требуется ввести реквизиты вручную.\n"
                f"Время: {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}"
            )
            await notify_admins(bot, admin_text, reply_markup=manual_pending_keyboard(self.data.order_id))