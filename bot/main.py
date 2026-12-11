from collections.abc import Sequence

from aiogram import Bot, Dispatcher
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode

from bot.handlers.billing import router as billing_router
from bot.handlers.guest_call import router as guest_call_router
from bot.handlers.menu import router as menu_router
from bot.handlers.order import router as order_router
from bot.handlers.points import router as points_router
from bot.handlers.profile import router as profile_router
from bot.handlers.remote_checkout import router as remote_checkout_router
from bot.handlers.session import router as session_router
from bot.handlers.staff import router as staff_router
from bot.handlers.staff_admin_login import router as staff_admin_login_router
from bot.handlers.staff_bill_split import router as staff_bill_split_router
from bot.handlers.staff_invites import router as staff_invites_router
from bot.handlers.staff_refunds import router as staff_refunds_router
from bot.handlers.staff_schedule import router as staff_schedule_router
from bot.handlers.staff_table_guests import router as staff_table_guests_router
from bot.handlers.start import router as start_router
from bot.middlewares.load_counter import LoadCounterMiddleware
from bot.middlewares.message_points import MessagePointMiddleware
from bot.middlewares.partner_runtime import PartnerRuntimeMiddleware
from bot.services.runtime import BotRuntimeConfig, register_runtime_configs


def create_dispatcher() -> Dispatcher:
    dispatcher = Dispatcher()
    # First: counts every update and its time for the load page (PQ-051).
    dispatcher.update.outer_middleware(LoadCounterMiddleware())
    dispatcher.update.outer_middleware(PartnerRuntimeMiddleware())
    dispatcher.include_router(start_router)
    dispatcher.include_router(points_router)
    dispatcher.include_router(session_router)
    dispatcher.include_router(menu_router)
    dispatcher.include_router(order_router)
    dispatcher.include_router(remote_checkout_router)
    dispatcher.include_router(profile_router)
    dispatcher.include_router(billing_router)
    dispatcher.include_router(guest_call_router)
    dispatcher.include_router(staff_refunds_router)
    dispatcher.include_router(staff_invites_router)
    dispatcher.include_router(staff_admin_login_router)
    dispatcher.include_router(staff_schedule_router)
    dispatcher.include_router(staff_bill_split_router)
    dispatcher.include_router(staff_table_guests_router)
    dispatcher.include_router(staff_router)
    return dispatcher


async def run_polling(configs: Sequence[BotRuntimeConfig]) -> None:
    register_runtime_configs(list(configs))
    dispatcher = create_dispatcher()
    bots = [
        Bot(
            token=config.token,
            default=DefaultBotProperties(parse_mode=ParseMode.HTML),
        )
        for config in configs
    ]
    for bot in bots:
        bot.session.middleware(MessagePointMiddleware())
    try:
        await dispatcher.start_polling(
            *bots,
            allowed_updates=dispatcher.resolve_used_update_types(),
        )
    finally:
        for bot in bots:
            await bot.session.close()
