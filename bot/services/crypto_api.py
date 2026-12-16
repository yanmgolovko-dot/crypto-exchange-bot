# bot/services/crypto_api.py
"""
API для получения курсов криптовалют с кэшированием.
Поддерживает получение курсов BTC, LTC к RUB, а также USD/RUB.
"""

import aiohttp
import asyncio
import logging
import math
from email.utils import parsedate_to_datetime
import time
from typing import Optional, Dict

logger = logging.getLogger(__name__)


class CryptoAPI:
    """
    Класс для работы с криптовалютными API.
    Получает курсы BTC, LTC к рублю, а также USD/RUB, кэширует результаты.
    """

    COINGECKO_API_URL = "https://api.coingecko.com/api/v3/simple/price"
    BINANCE_API_URL = "https://api.binance.com/api/v3/ticker/price"

    MAX_QUOTE_AGE = 180
    CACHE_TTL = 60  # время жизни кэша в секундах

    def __init__(self):
        self.session: Optional[aiohttp.ClientSession] = None
        self._cache = {
            'BTC': {'price': None, 'timestamp': 0},
            'LTC': {'price': None, 'timestamp': 0},
            'USDTRUB': {'price': None, 'timestamp': 0}
        }

    async def _get_session(self) -> aiohttp.ClientSession:
        if self.session is None or self.session.closed:
            self.session = aiohttp.ClientSession()
            logger.debug("Создана новая HTTP-сессия для CryptoAPI")
        return self.session

    async def _fetch_from_coingecko(self, coin_ids: str) -> Optional[Dict]:
        try:
            session = await self._get_session()
            params = {
                "ids": coin_ids,
                "vs_currencies": "rub",
                "include_last_updated_at": "true"
            }
            logger.debug(f"Запрос к CoinGecko: {coin_ids}")
            async with session.get(self.COINGECKO_API_URL, params=params, timeout=5) as response:
                if response.status == 200:
                    data = await response.json()
                    logger.debug(f"Ответ CoinGecko: {data}")
                    return data
                logger.warning(f"CoinGecko вернул статус {response.status}")
                return None
        except asyncio.TimeoutError:
            logger.warning("Таймаут при запросе к CoinGecko")
            return None
        except Exception as e:
            logger.error(f"Ошибка получения цен с CoinGecko: {e}", exc_info=True)
            return None

    async def _fetch_from_binance(self, symbol: str) -> Optional[float]:
        try:
            session = await self._get_session()
            url = f"{self.BINANCE_API_URL}?symbol={symbol}"
            logger.debug(f"Запрос к Binance: {symbol}")
            async with session.get(url) as response:
                if response.status == 200:
                    data = await response.json()
                    price = float(data.get("price", 0))
                    logger.debug(f"Ответ Binance {symbol}: {price}")
                    return price
                logger.warning(f"Binance вернул статус {response.status} для {symbol}")
                return None
        except asyncio.TimeoutError:
            logger.warning(f"Таймаут при запросе к Binance для {symbol}")
            return None
        except Exception as e:
            logger.error(f"Ошибка получения цены с Binance: {e}", exc_info=True)
            return None

    def _checked_price(self, value, timestamp) -> Optional[float]:
        try:
            price = float(value)
            age = time.time() - float(timestamp)
        except (ValueError, TypeError, OverflowError):
            return None
        if not math.isfinite(price) or price <= 0 or not -30 <= age <= self.MAX_QUOTE_AGE:
            return None
        return price

    async def _fetch_coin_rub(self, symbol: str, coin_id: str) -> Optional[float]:
        data = await self._fetch_from_coingecko(coin_id)
        item = data.get(coin_id) if isinstance(data, dict) else None
        if isinstance(item, dict):
            price = self._checked_price(item.get("rub"), item.get("last_updated_at"))
            if price is not None:
                return price

        # Binance RUB tickers can return the last trade of a discontinued pair.
        # Coinbase spot returns an uncached quote with an HTTP response date.
        try:
            session = await self._get_session()
            url = f"https://api.coinbase.com/v2/prices/{symbol}-RUB/spot"
            async with session.get(url, timeout=5) as response:
                response.raise_for_status()
                stamp = parsedate_to_datetime(response.headers["Date"]).timestamp()
                quote = (await response.json())["data"]
                if quote["base"] == symbol and quote["currency"] == "RUB":
                    return self._checked_price(quote["amount"], stamp)
        except (aiohttp.ClientError, asyncio.TimeoutError, ValueError, KeyError, TypeError, OverflowError):
            logger.warning("Недоступен резервный курс %s/RUB", symbol)
        return None

    async def _fetch_btc_rub(self) -> Optional[float]:
        return await self._fetch_coin_rub("BTC", "bitcoin")

    async def _fetch_ltc_rub(self) -> Optional[float]:
        return await self._fetch_coin_rub("LTC", "litecoin")

    async def _fetch_usdt_rub(self) -> Optional[float]:
        """Получает курс USD/RUB (USDT/RUB) с Binance."""
        usdt_rub = await self._fetch_from_binance("USDTRUB")
        if usdt_rub:
            return usdt_rub
        logger.warning("Не удалось получить курс USD/RUB")
        return None

    async def get_spot_usdt(self, coin: str) -> Optional[float]:
        """Fresh best ask for the explicitly enabled replenishment tariff."""
        if coin not in ("BTC", "LTC"):
            return None
        symbol=coin+"USDT"
        cached=self._cache.get(symbol)
        if cached and time.time()-cached["timestamp"]<self.CACHE_TTL:
            return cached["price"]
        session=await self._get_session()
        for venue,url in [
            ("bybit",f"https://api.bybit.com/v5/market/tickers?category=spot&symbol={symbol}"),
            ("binance",f"https://api.binance.com/api/v3/ticker/24hr?symbol={symbol}"),
        ]:
            try:
                async with session.get(url,timeout=5) as response:
                    response.raise_for_status()
                    payload=await response.json()
                    if venue=="bybit":
                        quote=payload["result"]["list"][0]
                        raw,ts=quote["ask1Price"],payload["time"]
                    else:
                        quote=payload
                        raw,ts=quote["askPrice"],quote["closeTime"]
                    price=self._checked_price(raw,float(ts)/1000)
                    if quote["symbol"]==symbol and price:
                        self._cache[symbol]={"price":price,"timestamp":time.time()}
                        return price
            except (aiohttp.ClientError,asyncio.TimeoutError,TypeError,KeyError,IndexError,ValueError,OverflowError):
                logger.warning("Нет спотовой котировки %s на %s",symbol,venue)
        return None

    async def get_btc_price_rub(self, force_refresh: bool = False) -> Optional[float]:
        now = time.time()
        cache = self._cache['BTC']
        if force_refresh or not cache['price'] or (now - cache['timestamp'] > self.CACHE_TTL):
            logger.info("Обновление курса BTC/RUB")
            price = await self._fetch_btc_rub()
            if price is not None:
                self._cache['BTC'] = {'price': price, 'timestamp': now}
                logger.info(f"Курс BTC/RUB обновлён: {price:.2f}")
            else:
                logger.error("Не удалось обновить курс BTC/RUB")
            return price
        logger.debug(f"Возврат кэшированного курса BTC/RUB: {cache['price']:.2f}")
        return cache['price']

    async def get_ltc_price_rub(self, force_refresh: bool = False) -> Optional[float]:
        now = time.time()
        cache = self._cache['LTC']
        if force_refresh or not cache['price'] or (now - cache['timestamp'] > self.CACHE_TTL):
            logger.info("Обновление курса LTC/RUB")
            price = await self._fetch_ltc_rub()
            if price is not None:
                self._cache['LTC'] = {'price': price, 'timestamp': now}
                logger.info(f"Курс LTC/RUB обновлён: {price:.2f}")
            else:
                logger.error("Не удалось обновить курс LTC/RUB")
            return price
        logger.debug(f"Возврат кэшированного курса LTC/RUB: {cache['price']:.2f}")
        return cache['price']

    async def get_usdt_rub(self, force_refresh: bool = False) -> Optional[float]:
        now = time.time()
        cache = self._cache['USDTRUB']
        if force_refresh or not cache['price'] or (now - cache['timestamp'] > self.CACHE_TTL):
            logger.info("Обновление курса USD/RUB")
            price = await self._fetch_usdt_rub()
            if price is not None:
                self._cache['USDTRUB'] = {'price': price, 'timestamp': now}
                logger.info(f"Курс USD/RUB обновлён: {price:.2f}")
            else:
                logger.error("Не удалось обновить курс USD/RUB")
            return price
        logger.debug(f"Возврат кэшированного курса USD/RUB: {cache['price']:.2f}")
        return cache['price']

    async def get_all_prices(self, force_refresh: bool = False) -> Dict[str, Optional[float]]:
        logger.debug("Запрос всех курсов")
        btc = await self.get_btc_price_rub(force_refresh)
        ltc = await self.get_ltc_price_rub(force_refresh)
        usdt = await self.get_usdt_rub(force_refresh)
        return {"BTC": btc, "LTC": ltc, "USD": usdt}

    async def refresh_prices(self, force: bool = True) -> Dict[str, Optional[float]]:
        logger.info("Принудительное обновление всех курсов")
        return await self.get_all_prices(force_refresh=True)

    async def close(self):
        if self.session and not self.session.closed:
            await self.session.close()
            logger.info("HTTP-сессия CryptoAPI закрыта")


crypto_api = CryptoAPI()