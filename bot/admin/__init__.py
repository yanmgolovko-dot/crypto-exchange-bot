# bot/admin/__init__.py
from aiogram import Router
from bot.keyboards.reply import home_input
from .main import router as main_router
from .orders import router as orders_router
from .finance import router as finance_router
from .funds import router as funds_router
from .wallet_funding import router as wallet_funding_router
from .users import router as users_router
from .wallets import router as wallets_router
from .marketing import router as marketing_router
from .fake import router as fake_router
from .settings import router as settings_router
from .shop_tariffs import router as shop_tariffs_router
from .fulfillment import router as fulfillment_router
from .diagnostic import router as diagnostic_router
from .broadcast import router as broadcast_router
from .access import access
from .desk import router as desk_router
from .health import router as health_router
from .rates import router as rates_router
from .ref_links import router as ref_links_router
from .spin import router as spin_admin_router
from .bank import router as bank_router  # <-- ДОБАВЛЕНО

router = Router()
from .procurement import router as procurement_router

# A menu press must never become a support reply, a broadcast, or a financial input.
router.message.filter(lambda message: not home_input(message))
router.message.middleware(access)
router.callback_query.middleware(access)
router.include_router(desk_router)
router.include_router(main_router)
router.include_router(procurement_router)
router.include_router(orders_router)
router.include_router(finance_router)
router.include_router(funds_router)
router.include_router(wallet_funding_router)
router.include_router(users_router)
router.include_router(wallets_router)
router.include_router(marketing_router)
router.include_router(fake_router)
router.include_router(settings_router)
router.include_router(shop_tariffs_router)
router.include_router(fulfillment_router)
router.include_router(diagnostic_router)
router.include_router(broadcast_router)
router.include_router(health_router)
router.include_router(rates_router)
router.include_router(ref_links_router)
router.include_router(spin_admin_router)
router.include_router(bank_router)  # <-- ДОБАВЛЕНО

__all__ = ['router']