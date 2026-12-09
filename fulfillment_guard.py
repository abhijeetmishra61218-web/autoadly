"""
fulfillment_guard.py — makes sure no paying customer is left waiting while free accounts exist.

Why: the existing queue only advances when an account CHANGES to 'free'. Accounts that were
already free never trigger it, and a network blip during purchase could leave a customer
without an account. This guard:

  * every 2 minutes: if anyone is waiting in the queue AND a free account that really
    connects exists, it hands the account over using the SAME code path the bot already uses
    (db.mark_ad_account_status(id, 'free') -> auto-fulfilment of the oldest waiting customer).
  * /fulfillnow (admin): runs that check immediately.
"""
import asyncio

from aiogram import Router
from aiogram.filters import Command
from aiogram.types import Message

import content_store as store
import database as db
import engine

router = Router()
SWEEP_INTERVAL = 120
_LOCK = asyncio.Lock()


async def _account_is_alive(acc) -> bool:
    try:
        client = await engine.get_client(acc["id"])
        await client.get_me()
        return True
    except Exception as e:
        print(f"[fulfillment_guard] free account {acc['id']} not usable: {type(e).__name__}", flush=True)
        return False


async def sweep_once() -> list:
    """Returns a list of human-readable lines describing what it did."""
    out = []
    async with _LOCK:
        for acc in list(await db.get_all_ad_accounts()):
            kind, uid, _payload = store.get_oldest_pending_fulfillment()
            if kind is None:
                break                                  # nobody waiting
            if acc["status"] != "free":
                continue
            if not await _account_is_alive(acc):
                out.append(f"skipped account {acc['id']} (free but not usable)")
                continue
            # Same trigger the bot already uses when an account is freed.
            await db.mark_ad_account_status(acc["id"], "free")
            fresh = await db.get_ad_account_by_id(acc["id"])
            if fresh and fresh["status"] != "free":
                out.append(f"assigned account {acc['id']} to the oldest waiting customer ({kind}, user {uid})")
            else:
                out.append(f"account {acc['id']} could not be assigned (see log)")
    return out


async def sweep_loop():
    await asyncio.sleep(90)
    while True:
        try:
            for line in await sweep_once():
                print(f"[fulfillment_guard] {line}", flush=True)
        except Exception as e:
            print(f"[fulfillment_guard] sweep error: {type(e).__name__}: {e}", flush=True)
        await asyncio.sleep(SWEEP_INTERVAL)


@router.message(Command("fulfillnow"))
async def cmd_fulfillnow(message: Message):
    if not store.is_admin(message.from_user.id):
        return
    kind, uid, _ = store.get_oldest_pending_fulfillment()
    if kind is None:
        await message.reply("Nobody is waiting in the queue. (If a customer has no account, run /reconcile first.)")
        return
    lines = await sweep_once()
    await message.reply("\n".join(lines) if lines else "Someone is waiting but there is no free account available right now.")
