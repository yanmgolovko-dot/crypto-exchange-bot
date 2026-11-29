# bot/services/order_service.py
"""Сервис для работы с заявками на обмен"""

import math
import logging
from decimal import Decimal, ROUND_CEILING
from typing import Optional, Dict, Any

from bot.services.db import Database
from bot.services.wallet_funding import estimate_restock_rate

logger = logging.getLogger(__name__)


def _ceil_crypto(value: float) -> float:
    """Округление количества крипты ВВЕРХ до 1e-8 (satoshi/litoshi).

    Гарантирует, что пользователь не получит меньше запрошенного
    из-за потерь на округлении float или banker's rounding.
    """
    return float(
        Decimal(str(value)).quantize(Decimal('0.00000001'), rounding=ROUND_CEILING)
    )


class OrderService:
    """Сервис для расчёта и создания заявок."""

    MIN_FEE_USD = {
        'BTC': 9.0,
        'LTC': 4.5
    }

    DEFAULT_NETWORK_FEE_SAT = {
        'BTC': 800,
        'LTC': 2000
    }

    def __init__(self, db: Database, crypto_api):
        self.db = db
        self.crypto_api = crypto_api

    async def get_network_fee_sat(self, crypto_type: str) -> int:
        """Читает фиксированную комиссию сети из настроек (в satoshi)."""
        key = f'network_fee_{crypto_type.lower()}_sat'
        default = self.DEFAULT_NETWORK_FEE_SAT.get(crypto_type, 0)
        try:
            value = await self.db.get_setting(key, str(default))
            return int(value)
        except (ValueError, TypeError):
            return default

    async def get_shop_market_rate(self, crypto_type: str) -> Optional[float]:
        if crypto_type == "BTC":
            return await self.crypto_api.get_btc_price_rub()
        if crypto_type == "LTC":
            return await self.crypto_api.get_ltc_price_rub()
        return None

    async def get_shop_rate(self, crypto_type: str, market_rate: Optional[float] = None) -> Optional[float]:
        if crypto_type not in self.MIN_FEE_USD:
            return None
        if market_rate is None:
            market_rate = await self.get_shop_market_rate(crypto_type)
        if not market_rate or not math.isfinite(market_rate) or market_rate <= 0:
            return None
        actual_cost = await self.db.wallet_fundings.latest_unit_cost_rub(crypto_type)
        restock_cost = estimate_restock_rate(crypto_type, market_rate)
        return float(max(restock_cost, actual_cost or Decimal(0)))

    async def calculate_order(
        self,
        crypto_type: str,
        input_type: str,
        amount: float,
        discount_percent: float = 0,
        rate: Optional[float] = None,
        coupon_data: Optional[Dict] = None
    ) -> Optional[Dict[str, Any]]:
        logger.info(
            f"Расчёт заявки: {crypto_type}, {input_type}, "
            f"amount={amount}, discount={discount_percent}%, coupon={coupon_data}"
        )

        rate = await self.get_shop_rate(crypto_type, market_rate=rate)
        if rate is None:
            logger.error("Не удалось получить курс криптовалюты")
            return None

        usd_rub = await self.crypto_api.get_usdt_rub()
        if not usd_rub:
            logger.error("Не удалось получить курс USD/RUB")
            return None
        logger.debug(f"Курс USD/RUB: {usd_rub}")

        fee_percent_config = await self.db.get_exchange_fee()
        logger.debug(f"Базовая комиссия (процент): {fee_percent_config}%")

        min_fee_usd = self.MIN_FEE_USD.get(crypto_type, 0)
        if min_fee_usd == 0:
            logger.error(f"Неизвестный тип криптовалюты: {crypto_type}")
            return None

        if input_type == 'rub':
            net_amount_initial = amount
        elif input_type == 'crypto':
            net_amount_initial = amount * rate
        else:
            logger.error(f"Неизвестный input_type: {input_type}")
            return None

        net_amount = net_amount_initial
        if coupon_data and coupon_data.get('discount_on') == 'order':
            if coupon_data['discount_type'] == 'percent':
                net_amount = net_amount_initial * (1 - coupon_data['discount_value'] / 100)
            else:
                net_amount = max(0, net_amount_initial - coupon_data['discount_value'])
            logger.debug(f"После купона на заказ: net_amount = {net_amount:.2f}")

        fee_rub_percent = net_amount * fee_percent_config / 100
        fee_usd_percent = fee_rub_percent / usd_rub
        fee_usd = max(min_fee_usd, fee_usd_percent)
        fee_usd_discounted = fee_usd * (1 - discount_percent / 100)

        target_fee_usd = fee_usd_discounted
        if coupon_data and coupon_data.get('discount_on') == 'commission':
            if coupon_data['discount_type'] == 'percent':
                target_fee_usd = fee_usd_discounted * (1 - coupon_data['discount_value'] / 100)
            else:
                target_fee_rub_initial = fee_usd_discounted * usd_rub
                target_fee_rub = max(0, target_fee_rub_initial - coupon_data['discount_value'])
                target_fee_usd = target_fee_rub / usd_rub
            logger.debug(f"После купона на комиссию: target_fee_usd = {target_fee_usd:.2f}")

        target_fee_rub = target_fee_usd * usd_rub
        logger.debug(
            f"Комиссия по проценту: {fee_usd_percent:.2f} USD, "
            f"финальная: {target_fee_usd:.2f} USD, в рублях: {target_fee_rub:.2f}"
        )

        # Скрытая сетевая комиссия: закладывается в gross_amount, клиент её не видит
        # отдельной строкой, но платит. Платит её обменник из gross_amount в сеть.
        network_fee_sat = await self.get_network_fee_sat(crypto_type)
        network_fee_crypto = network_fee_sat / 1e8
        network_fee_rub = network_fee_crypto * rate
        logger.debug(
            f"Скрытая сетевая комиссия: {network_fee_sat} sat = "
            f"{network_fee_crypto:.8f} {crypto_type} = {network_fee_rub:.2f} ₽"
        )

        if input_type == 'crypto':
            amount_crypto = _ceil_crypto(amount)
        else:
            amount_crypto = _ceil_crypto(net_amount / rate)

        # A discount or quantity rounding must not push the quote below the coin and network cost.
        cost_floor = (Decimal(str(amount_crypto)) + Decimal(str(network_fee_crypto))) * Decimal(str(rate))
        gross_raw = max(
            cost_floor,
            Decimal(str(net_amount)) + Decimal(str(target_fee_rub)) + Decimal(str(network_fee_rub)),
        )
        gross_rounded = int((gross_raw / 100).to_integral_value(rounding=ROUND_CEILING)) * 100

        total_markup = gross_rounded - net_amount
        total_markup_percent = (total_markup / net_amount) * 100 if net_amount > 0 else 0

        result = {
            'net_amount': net_amount,
            'gross_amount': gross_rounded,
            'amount_crypto': amount_crypto,
            'crypto_type': crypto_type,
            'rate': round(rate, 2),
            'fee_percent': round(total_markup_percent, 2),
            'fee_amount': round(total_markup, 2),
            'discount_percent': discount_percent,
            'input_type': input_type,
            'fee_usd': round(target_fee_usd, 2),
            'usd_rub': round(usd_rub, 2),
            'commission_rub': round(target_fee_rub, 2),
            'network_fee_rub': round(network_fee_rub, 2),
            'network_fee_crypto': round(network_fee_crypto, 8),
            'network_fee_sat': network_fee_sat,
        }
        logger.info(f"Результат расчёта: {result}")
        return result

    async def create_order(
        self,
        user_id: int,
        username: Optional[str],
        crypto_type: str,
        amount_rub: float,
        amount_crypto: float,
        rate: float,
        fee_percent: float,
        crypto_address: str,
        promo_code: Optional[str] = None,
        discount_percent: float = 0,
        coupon_id: Optional[int] = None,
        order_type: str = 'shop',
        network: Optional[str] = None,
        user_payment_details: Optional[str] = None,
        commission_rub: float = 0,
        network_fee_rub: float = 0,
        network_fee_crypto: float = 0
    ) -> int:
        logger.info(
            f"Создание заявки ({order_type}) для пользователя {user_id}, "
            f"{crypto_type}, сумма {amount_rub} ₽"
        )

        if not coupon_id:
            coupon_id = None

        async with self.db.uow() as uow:
            order_id = await uow.orders.create_order(
                user_id=user_id,
                username=username,
                crypto_type=crypto_type,
                amount_rub=amount_rub,
                amount_crypto=amount_crypto,
                rate=rate,
                fee_percent=fee_percent,
                crypto_address=crypto_address,
                promo_code=promo_code,
                discount_percent=discount_percent,
                coupon_id=coupon_id,
                order_type=order_type,
                network=network,
                user_payment_details=user_payment_details,
                commission_rub=commission_rub,
                network_fee_rub=network_fee_rub,
                network_fee_crypto=network_fee_crypto
            )
            logger.info(f"Заявка #{order_id} создана в БД")
            if promo_code:
                promo = await uow.promo.get_promo_code(promo_code)
                if promo:
                    await uow.promo.use_promo_code(promo.id, user_id, order_id)
                    logger.info(f"Промокод {promo_code} применён к заявке #{order_id}")
            await uow.commit()
        return order_id