"""Private, disposable client demo. Never call the operational entry point."""

import argparse
import asyncio
import logging
import os
from pathlib import Path
import secrets
import sys
import tempfile

ROOT = Path(__file__).resolve().parents[1]
RATES = {"BTC": 8_000_000, "LTC": 8_000, "TRX": 25, "USDT": 95}


def settings(check):
    if check:
        return "111111:offline", 1, None
    uid = os.getenv("GRAND715_TEST_USER_ID", "")
    name = os.getenv("GRAND715_TEST_BOT", "").lstrip("@").lower()
    path = Path(os.getenv("GRAND715_TEST_TOKEN_FILE", ""))
    if not uid.isdecimal() or int(uid) <= 0 or not name.endswith("bot") or "test" not in name:
        raise SystemExit("Задай GRAND715_TEST_USER_ID и GRAND715_TEST_BOT с test в имени.")
    if not path.is_file() or path.stat().st_mode & 0o077:
        raise SystemExit("GRAND715_TEST_TOKEN_FILE должен указывать на закрытый файл с правами 600.")
    return path.read_text().strip(), int(uid), name


async def run(work, uid, name):
    from bot import main
    from bot.handlers import exchange, tickets
    from bot.handlers.orders import refresh_orders

    if Path(main.config.DB_PATH) != work / "alpha.db" or main.config.ADMIN_IDS:
        raise SystemExit("Неверная конфигурация тестового окружения.")
    exchange._RECEIPTS_DIR = str(work / "receipts")
    tickets._TICKETS_DIR = str(work / "tickets")

    async def fixed_rate(crypto_type):
        return RATES[crypto_type]

    async def fixed_prices(*args, **kwargs):
        return RATES.copy()

    async def instructions(*args, **kwargs):
        return dict(
            success=True,
            auto=True,
            bank_name="ТЕСТ",
            card_number="НЕ ПЕРЕВОДИТЬ",
            holder_name="Используй только учебные файлы",
        )

    main.crypto_api.get_all_prices = fixed_prices
    main.order_service.get_shop_market_rate = fixed_rate
    main.payment_service.get_bank_details_for_order = instructions

    @main.dp.update.outer_middleware()
    async def private_test(handler, event, data):
        item = event.message or event.callback_query
        msg = event.message or (event.callback_query and event.callback_query.message)
        if msg and msg.chat.type == "private" and msg.chat.id == uid and item.from_user.id == uid:
            return await handler(event, data)

    @main.bot.session.middleware()
    async def only_tester(make_request, bot, method):
        if getattr(method, "chat_id", uid) != uid:
            raise PermissionError("Доступ разрешён только тестировщику")
        updates = {}
        note = "ТЕСТ · Без переводов и личных данных\n"
        for field in ("caption", "text"):
            if getattr(method, "chat_id", None) and getattr(method, field, None):
                updates[field] = note + getattr(method, field)
        if getattr(getattr(method, "media", None), "caption", None):
            updates["media"] = method.media.model_copy(update={"caption": note + method.media.caption})
        return await make_request(bot, method.model_copy(update=updates) if updates else method)

    worker = None
    try:
        main.init_db_sync()
        await main.db.connect()
        for coin, price in RATES.items():
            for side in ("buy", "sell"):
                await main.db.set_setting(f"rate_{coin.lower()}_{side}", str(price))
        await main.db.clients.save(main.bot.id, uid, {"check": True})
        if not (await main.db.clients.load(main.bot.id, uid)).get("check"):
            raise RuntimeError("Не удалось восстановить экран")
        if name is None:
            from aiogram.methods import EditMessageMedia
            from aiogram.types import InputMediaPhoto

            async def echo(bot, method):
                return method

            edit = EditMessageMedia(
                chat_id=uid, message_id=1, media=InputMediaPhoto(media="test", caption="Проверка")
            )
            result = await only_tester(echo, main.bot, edit)
            if not result.media.caption.startswith("ТЕСТ"):
                raise RuntimeError("Тестовая карточка не помечена")
            try:
                await only_tester(echo, main.bot, edit.model_copy(update={"chat_id": uid + 1}))
            except PermissionError:
                pass
            else:
                raise RuntimeError("Нарушена изоляция тестировщика")
            print(
                "OK · временная база, шифрование, клиентский диспетчер и ограничение доступа. Telegram отключён."
            )
            return
        profile = await main.bot.get_me()
        if (profile.username or "").lower() != name:
            raise SystemExit("Токен принадлежит другому боту. Запуск отменён.")
        if (await main.bot.get_webhook_info()).url:
            raise SystemExit("У тестового бота есть webhook. Настройки не изменены.")
        worker = asyncio.create_task(refresh_orders(main.bot))
        await main.dp.start_polling(main.bot, allowed_updates=["message", "callback_query"])
    finally:
        if worker:
            worker.cancel()
            await asyncio.gather(worker, return_exceptions=True)
        await main.bot.session.close()
        await main.db.close()


def launch():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--check", action="store_true", help="проверить локально без Telegram")
    args = parser.parse_args()
    token, uid, name = settings(args.check)
    os.umask(0o077)
    cwd = Path.cwd()
    with tempfile.TemporaryDirectory(prefix="grand715-test-") as directory:
        work = Path(directory).resolve()
        os.chdir(work)
        try:
            os.environ.clear()
            os.environ.update(
                LANG="C.UTF-8",
                HOME=str(work),
                DB_PATH=str(work / "alpha.db"),
                BOT_TOKEN=token,
                ENCRYPTION_KEY=secrets.token_hex(32),
                ENCRYPTION_SALT=secrets.token_hex(16),
            )
            import dotenv

            dotenv.load_dotenv = lambda *a, **k: False
            sys.path.insert(0, str(ROOT))
            logging.basicConfig(level=logging.WARNING)
            asyncio.run(run(work, uid, name))
        finally:
            os.chdir(cwd)


if __name__ == "__main__":
    launch()
