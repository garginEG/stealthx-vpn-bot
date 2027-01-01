"""Entrypoint for the existing STEALTHX bot. No implicit live mode or .env loading."""
from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import sys

from aiogram import Bot, Dispatcher
from aiogram.fsm.storage.memory import MemoryStorage, SimpleEventIsolation

from .client import PrivateCustomerGuard, client_router, fallback_router


def dispatcher(core):
    from .admin import admin_router
    from .growth import growth_router
    from .support import support_router
    from .tariffs import tariff_router
    from .admin_extras import admin_extras_router
    from .client_extras import client_extras_router
    from .giveaways import giveaways_router

    dp = Dispatcher(storage=MemoryStorage(), events_isolation=SimpleEventIsolation())
    guard = PrivateCustomerGuard(core)
    dp.message.outer_middleware(guard)
    dp.callback_query.outer_middleware(guard)
    from .tariffs import Tariffs
    core.checkout = Tariffs(core).checkout
    dp.include_routers(core.checkout.router(), client_router(core), admin_router(core), growth_router(core),
                       support_router(core), tariff_router(core),
                       admin_extras_router(core), client_extras_router(core),
                       giveaways_router(core), fallback_router(core))

    @dp.errors()
    async def sanitized_failure(_event):
        # Telegram updates/method reprs can contain subscription URLs, evidence and user messages.
        print("STEALTHX: не удалось обработать событие; данные события скрыты.", file=sys.stderr)
        return True
    return dp


async def main():
    if os.environ.get("FAMILY_LIVE") != "1":
        raise RuntimeError("Live polling disabled: set FAMILY_LIVE=1 explicitly")
    token = os.environ.get("FAMILY_BOT_TOKEN", "").strip()
    if not token:
        raise ValueError("FAMILY_BOT_TOKEN is required")
    from .core import CommercialCore, CommercialSettings
    from family.runtime import build_provider

    cfg = CommercialSettings.from_env(os.environ)
    bot = Bot(token)
    core = provider = sweep_task = incident_task = None
    try:
        provider = build_provider()
        core = CommercialCore(cfg, provider)
        from .admin import send_grant_notices
        from .giveaways import Giveaways
        from .client_extras import capture_expirations, send_due_reminders

        dp = dispatcher(core)
        draws = Giveaways(core)

        def record_expirations():
            try:
                capture_expirations(core)
            except Exception:
                print("STEALTHX: не удалось записать истечения подписок.", file=sys.stderr)

        async def sweep():
            while True:
                await asyncio.sleep(60)
                record_expirations()
                try:
                    await core.checkout.sweep(bot)
                except Exception:
                    print("STEALTHX: ошибка сверки платежей.", file=sys.stderr)
                try:
                    pending = await core.reconcile()
                    await send_grant_notices(core, bot)
                    if pending:
                        print("STEALTHX: ожидается подтверждение операций.", file=sys.stderr)
                except Exception:
                    print("STEALTHX: фоновая сверка не завершена; повтор через минуту.", file=sys.stderr)
                try:
                    draws.finish_due()
                except Exception:
                    print("STEALTHX: проверка розыгрышей не завершена.", file=sys.stderr)
                try:
                    await send_due_reminders(core, bot)
                except Exception:
                    print("STEALTHX: проверка напоминаний не завершена.", file=sys.stderr)

        record_expirations()
        if await core.reconcile():
            print("STEALTHX: ожидается подтверждение операций.", file=sys.stderr)
        sweep_task = asyncio.create_task(sweep())
        from .service_notice import worker as send_service_notices
        incident_task = asyncio.create_task(send_service_notices(core.db,bot))
        await dp.start_polling(bot, allowed_updates=["message", "callback_query", "pre_checkout_query"],
                                            close_bot_session=False, handle_as_tasks=False)
    finally:
        if incident_task:
            incident_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await incident_task
        if sweep_task:
            sweep_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await sweep_task
        try:
            if core:
                core.close()
        finally:
            try:
                if provider:
                    await provider.close()
            finally:
                await bot.session.close()


def cli():
    # Keep SDK exceptions/requests with user data or bot token out of journald.
    previous = logging.root.manager.disable
    logging.disable(logging.CRITICAL)
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        pass
    except Exception:
        raise SystemExit("STEALTHX: бот остановлен. Проверьте конфигурацию, права на БД и доступность сервисов.") from None
    finally:
        logging.disable(previous)


if __name__ == "__main__":
    cli()
