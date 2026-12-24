import asyncio
import signal
from aiogram import Bot, Dispatcher
from config import BOT_TOKEN
from handlers import router
import payments_admin
import payments_flow
import myadbot
import adwizard
import admin_commands
import ban_middleware
import join_middleware
import account_setup
import backup_system
import logs_sync
import restriction_monitor
import marketplace_checker
import admin_upgrade
import admin_purge
import admin_syncacc
import github_backup
import fulfillment_guard
import subscription_expiry
import engine

import fcntl
import sys

_lock_file = open("/tmp/autoadly_bot.lock", "w")
try:
    fcntl.flock(_lock_file, fcntl.LOCK_EX | fcntl.LOCK_NB)
except BlockingIOError:
    print("Another instance of the bot is already running. Exiting.")
    sys.exit(1)

async def main():
    print("[main] booting", flush=True)
    bot = Bot(token=BOT_TOKEN)
    dp = Dispatcher()
    dp.message.outer_middleware(ban_middleware.BanMiddleware())
    dp.callback_query.outer_middleware(ban_middleware.BanMiddleware())
    dp.message.outer_middleware(join_middleware.JoinCheckMiddleware())
    dp.callback_query.outer_middleware(join_middleware.JoinCheckMiddleware())
    dp.include_router(router)
    dp.include_router(payments_admin.router)
    dp.include_router(payments_flow.router)
    dp.include_router(myadbot.router)
    dp.include_router(adwizard.router)
    dp.include_router(admin_commands.router)
    dp.include_router(account_setup.router)
    dp.include_router(restriction_monitor.router)
    dp.include_router(github_backup.router)
    dp.include_router(fulfillment_guard.router)
    dp.include_router(marketplace_checker.router)
    dp.include_router(admin_upgrade.router)
    dp.include_router(admin_purge.router)
    dp.include_router(admin_syncacc.router)

    asyncio.create_task(backup_system.cleanup_loop())
    asyncio.create_task(logs_sync.sync_loop())
    asyncio.create_task(logs_sync.trim_loop())
    asyncio.create_task(github_backup.backup_loop())
    asyncio.create_task(fulfillment_guard.sweep_loop())
    asyncio.create_task(subscription_expiry.expiry_loop())
    asyncio.create_task(restriction_monitor.daily_recheck_loop())
    asyncio.create_task(engine.start_engine())
    asyncio.create_task(account_setup.resume_unsynced_joins())

    async def on_shutdown():
        print("[main] Shutdown - sending best-effort ad_bot.db backup before exit...", flush=True)
        try:
            await backup_system.send_db_backup(triggered_by="shutdown (auto)")
        except Exception as e:
            print(f"[main] Shutdown backup failed: {e}", flush=True)

    dp.shutdown.register(on_shutdown)
    print("[main] shutdown hook registered", flush=True)

    await dp.start_polling(bot)

if __name__ == "__main__":
    asyncio.run(main())
