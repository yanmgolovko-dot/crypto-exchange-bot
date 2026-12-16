# bot/services/order_service.py
"""Сервис для работы с заявками на обмен"""

import math
import logging
from decimal import Decimal, ROUND_CEILING, ROUND_HALF_UP
from typing import Optional, Dict, Any

from bot.services.db import Database
from bot.services.shop_tariff import SHOP_TARIFF_DEFAULTS, estimate_restock_rate, batch_rate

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

    def __init__(self, db: Database, crypto_api):
        self.db = db
        self.crypto_api = crypto_api

    async def get_shop_market_rate(self, crypto_type: str) -> Optional[float]:
        if crypto_type == "BTC":
            return await self.crypto_api.get_btc_price_rub()
        if crypto_type == "LTC":
            return await self.crypto_api.get_ltc_price_rub()
        return None

    async def get_shop_rate(
        self, crypto_type: str, market_rate: Optional[float] = None,
        *, tariff: Optional[dict[str, str]] = None,
    ) -> Optional[float]:
        if crypto_type not in SHOP_TARIFF_DEFAULTS:
            return None
        if market_rate is None:
            market_rate = await self.get_shop_market_rate(crypto_type)
        if not market_rate or not math.isfinite(market_rate) or market_rate <= 0:
            return None
        tariff = tariff if tariff is not None else await self.db.settings.get_shop_tariff(crypto_type)
        batch = tariff.get("cost_batch", "0")
        if batch != "0":
            spot = await self.crypto_api.get_spot_usdt(crypto_type)
            if not spot:
                return None
            result = float(batch_rate(spot, batch, tariff))
            if not math.isfinite(result) or not 0.7 * market_rate <= result <= 1.5 * market_rate:
                logger.warning("Проверьте параметры партии %s и котировки", crypto_type)
                return None
            return result
        # A previous deposit (especially a small one) is an accounting cost,
        # not a lower bound for the next purchase at today's market price.
        return float(estimate_restock_rate(market_rate, tariff))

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

        if crypto_type not in SHOP_TARIFF_DEFAULTS:
            return None
        tariff = await self.db.settings.get_shop_tariff(crypto_type)
        rate = await self.get_shop_rate(crypto_type, market_rate=rate, tariff=tariff)
        if rate is None:
            logger.error("Не удалось получить курс криптовалюты")
            return None

        fee_percent_config = Decimal(tariff['percent'])
        if not fee_percent_config.is_finite() or fee_percent_config < 0:
            logger.error("Некорректная процентная надценка")
            return None
        if not math.isfinite(amount) or amount <= 0:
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

        if net_amount <= 0:
            return None
        markup = Decimal(str(net_amount)) * fee_percent_config / 100
        markup *= 1 - Decimal(str(discount_percent)) / 100
        if coupon_data and coupon_data.get('discount_on') == 'commission':
            discount = Decimal(str(coupon_data['discount_value']))
            if coupon_data['discount_type'] == 'percent':
                markup *= 1 - discount / 100
            else:
                markup -= discount
        minimum_markup = Decimal(tariff['minimum'])
        target_fee_rub = max(minimum_markup, markup).quantize(
            Decimal("0.01"), rounding=ROUND_HALF_UP
        )

        # Скрытая сетевая комиссия: закладывается в gross_amount, клиент её не видит
        # отдельной строкой, но платит. Платит её обменник из gross_amount в сеть.
        network_fee_sat = int(tariff['outbound'])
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

        # The markup is charged on top of the quantity actually delivered and its network fee.
        coin_and_network_cost = (Decimal(str(amount_crypto)) + Decimal(str(network_fee_crypto))) * Decimal(str(rate))
        gross_raw = coin_and_network_cost + target_fee_rub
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
            'commission_rub': float(target_fee_rub),
            'markup_floor_applied': markup < minimum_markup,
            'minimum_markup_rub': float(minimum_markup),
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
        network_fee_crypto: float = 0,
        speed_surcharge_rub: int = 0,
        reserve_minutes: int = 0,
        minimum_reserve_units: int = 0,
        request_id: Optional[str] = None,
    ) -> int:
        logger.info(
            f"Создание заявки ({order_type}) для пользователя {user_id}, "
            f"{crypto_type}, сумма {amount_rub} ₽"
        )

        if not coupon_id:
            coupon_id = None

        params = dict(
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
            network_fee_crypto=network_fee_crypto,
            speed_surcharge_rub=speed_surcharge_rub,
            reserve_minutes=reserve_minutes,
            minimum_reserve_units=minimum_reserve_units,
            request_id=request_id,
        )
        if request_id:
            # The repository commits the discount, submission and order together.
            return await self.db.orders.create_order(**params)
        async with self.db.uow() as uow:
            order_id = await uow.orders.create_order(**params)
            logger.info(f"Заявка #{order_id} создана в БД")
            if promo_code:
                promo = await uow.promo.get_promo_code(promo_code)
                if promo:
                    await uow.promo.use_promo_code(promo.id, user_id, order_id)
                    logger.info(f"Промокод {promo_code} применён к заявке #{order_id}")
            await uow.commit()
        return order_id