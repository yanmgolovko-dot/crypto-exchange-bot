# bot/handlers/__init__.py
from aiogram import Router, F

from bot.middlewares.client import client_panel
from .start import router as start_router
from .tickets import router as tickets_router
from .help import router as help_router
from .profile import router as profile_router
from .p2p import router as p2p_router
from .exchange import router as exchange_router
from .orders import router as orders_router
from .reviews import router as reviews_router
from .partner import router as partner_router
from .spin import router as spin_router
from .common import router as common_router

from .guide import router as guide_router
from .navigation import router as navigation_router

router = Router()
router.message.filter(F.chat.type == "private")
router.callback_query.filter(F.message.chat.type == "private")
router.message.outer_middleware(client_panel)
router.callback_query.outer_middleware(client_panel)
router.include_router(guide_router)
router.include_router(navigation_router)
router.include_router(start_router)
router.include_router(tickets_router)
router.include_router(help_router)
router.include_router(profile_router)
router.include_router(p2p_router)
router.include_router(exchange_router)
router.include_router(orders_router)
router.include_router(reviews_router)
router.include_router(partner_router)
router.include_router(spin_router)
router.include_router(common_router)

__all__ = ['router']