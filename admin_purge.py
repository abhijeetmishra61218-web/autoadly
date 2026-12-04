"""
admin_purge.py — /purgebanned

Re-checks EVERY Ad Bot Account against Telegram itself (not @SpamBot) and finds the ones
whose Telegram account is banned/deactivated. Spam-limited ("restricted") accounts whose
Telegram account still works are NOT touched.

Nothing is deleted until you press a button on the report:
  - Remove unassigned : banned accounts that no customer is using -> deleted (like /removeno)
  - Replace + remove  : banned accounts a customer IS using -> goes through the existing
                        replacement flow (stops the ad, gives him a fresh account, copies the
                        ad over — the customer gets the standard "replaced" notice), then the
                        dead account is deleted. If no free account exists the replacement is
                        queued and that dead account is left in place until it completes.
The master account is never auto-removed (it's flagged for you to handle).
"""
import asyncio
from collections import defaultdict

from aiogram import Router, F
from aiogram.filters import Command
from aiogram.types import Message, CallbackQuery, InlineKeyboardMarkup, InlineKeyboardButton
from telethon import TelegramClient
from telethon.sessions import StringSession

import content_store as store
import database as db
import engine
from join_engine import API_ID, API_HASH

router = Router()

BANNED = {"UserDeactivatedBanError", "PhoneNumberBannedError"}           # banned by Telegram
DEACTIVATED = {"UserDeactivatedError"}                                    # deactivated / deleted
SESSION_DEAD = {"AuthKeyUnregisteredError", "SessionRevokedError",
                "SessionExpiredError", "AuthKeyDuplicatedError"}          # logged out — NOT a ban
SCAN_CONCURRENCY = 5
SCAN_TIMEOUT = 60

PENDING = {}   # admin_id -> report dict
_RUNNING = False


async def _classify(acc):
    """-> (kind, detail). kind: ok | banned | deactivated | session | unknown"""
    aid = acc["id"]
    try:
        cached = engine._clients.get(aid)
        if cached is not None:
            await asyncio.wait_for(cached.get_me(), SCAN_TIMEOUT)
            return "ok", ""
        sess = await db.get_ad_account_session(aid)
        client = TelegramClient(StringSession(sess["session_string"]), API_ID, API_HASH, receive_updates=False)
        try:
            await asyncio.wait_for(client.connect(), SCAN_TIMEOUT)
            me = await asyncio.wait_for(client.get_me(), SCAN_TIMEOUT)
            if me is None:
                return "session", "not authorised"
            return "ok", ""
        finally:
            try:
                await client.disconnect()
            except Exception:
                pass
    except Exception as e:
        name = type(e).__name__
        if name in BANNED:
            return "banned", name
        if name in DEACTIVATED:
            return "deactivated", name
        if name in SESSION_DEAD:
            return "session", name
        return "unknown", f"{name}: {str(e)[:60]}"


def _owner_of(account_id):
    for uid_str, bots in store.load_customer_adbots().items():
        for i, b in enumerate(bots):
            if b.get("ad_account_id") == account_id:
                return int(uid_str), i
    return None, None


def _kb(n_free, n_assigned):
    rows = []
    if n_free:
        rows.append([InlineKeyboardButton(text=f"🗑 Remove unassigned ({n_free})", callback_data="purge:free")])
    if n_assigned:
        rows.append([InlineKeyboardButton(text=f"♻️ Replace customers' + remove ({n_assigned})", callback_data="purge:assigned")])
    rows.append([InlineKeyboardButton(text="✖️ Cancel", callback_data="purge:no")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


@router.message(Command("purgebanned"))
async def cmd_purgebanned(message: Message):
    global _RUNNING
    if not store.is_admin(message.from_user.id):
        return
    if _RUNNING:
        await message.reply("A scan is already running.")
        return
    accounts = list(await db.get_all_ad_accounts())
    await message.reply(f"Checking all {len(accounts)} accounts directly with Telegram… (about a minute). "
                        "Nothing is deleted until you confirm.")
    _RUNNING = True
    try:
        sem = asyncio.Semaphore(SCAN_CONCURRENCY)

        async def one(acc):
            async with sem:
                return acc, await _classify(acc)

        results = await asyncio.gather(*(one(a) for a in accounts))
    finally:
        _RUNNING = False

    master = store.get_master_account_id()
    buckets = defaultdict(list)
    for acc, (kind, detail) in results:
        buckets[kind].append((acc, detail))

    dead = buckets["banned"] + buckets["deactivated"]
    free_list, assigned_list, master_flag = [], [], []
    for acc, detail in dead:
        if acc["id"] == master:
            master_flag.append((acc, detail))
            continue
        uid, _idx = _owner_of(acc["id"])
        if uid is None:
            free_list.append((acc, detail, None))
        else:
            assigned_list.append((acc, detail, uid))

    lines = [f"Scan finished — {len(accounts)} accounts checked.", ""]
    lines.append(f"✅ Working (incl. spam-restricted): {len(buckets['ok'])}")

    def fmt(a, d, extra=""):
        return f"  ID {a['id']} — {a['phone']} — {a['status']} — {d}{extra}"

    if free_list:
        lines.append(f"\n🚫 Telegram-banned/deactivated, NOT used by a customer ({len(free_list)}):")
        lines += [fmt(a, d) for a, d, _ in free_list]
    if assigned_list:
        lines.append(f"\n🚫 Telegram-banned/deactivated, USED BY A CUSTOMER ({len(assigned_list)}):")
        lines += [fmt(a, d, f" — customer {uid}") for a, d, uid in assigned_list]
    if master_flag:
        lines.append("\n⚠️ The MASTER account is banned — not touched, handle it manually:")
        lines += [fmt(a, d) for a, d in master_flag]
    if buckets["session"]:
        lines.append(f"\n🔌 Logged out / session dead — NOT banned, NOT removed ({len(buckets['session'])}):")
        lines += [fmt(a, d) for a, d in buckets["session"]]
        lines.append("  (re-login with /login, or remove with /removeno if you don't want them)")
    if buckets["unknown"]:
        lines.append(f"\n❔ Couldn't tell (network/other) — left alone ({len(buckets['unknown'])}):")
        lines += [fmt(a, d) for a, d in buckets["unknown"]]

    if not free_list and not assigned_list:
        lines.append("\nNothing to remove.")
        await message.reply("\n".join(lines))
        return

    PENDING[message.from_user.id] = {"free": [a["id"] for a, _, _ in free_list],
                                     "assigned": [a["id"] for a, _, _ in assigned_list]}
    lines.append("\nNothing has been changed yet.")
    text = "\n".join(lines)
    parts = [text[i:i + 3800] for i in range(0, len(text), 3800)]
    for part in parts[:-1]:
        await message.answer(part)
    await message.answer(parts[-1], reply_markup=_kb(len(free_list), len(assigned_list)))


async def _delete_account(account_id):
    ad = await db.get_active_ad_for_account(account_id)
    if ad:
        await db.stop_advertisement(ad["id"])
    await engine.disconnect_and_forget_client(account_id)
    await db.delete_ad_account(account_id)


@router.callback_query(F.data.startswith("purge:"))
async def cb_purge(callback: CallbackQuery):
    if not store.is_admin(callback.from_user.id):
        await callback.answer("Admins only.", show_alert=True)
        return
    action = callback.data.split(":", 1)[1]
    job = PENDING.get(callback.from_user.id)
    if job is None:
        await callback.answer("Report expired — run /purgebanned again.", show_alert=True)
        return
    if action == "no":
        PENDING.pop(callback.from_user.id, None)
        try:
            await callback.message.edit_reply_markup(reply_markup=None)
        except Exception:
            pass
        await callback.answer("Cancelled")
        await callback.message.answer("Cancelled — nothing changed.")
        return

    ids = job.pop(action, [])
    await callback.answer("Working…")
    # drop that button from the keyboard, keep the other if still pending
    try:
        await callback.message.edit_reply_markup(reply_markup=_kb(len(job.get("free", [])), len(job.get("assigned", []))))
    except Exception:
        pass
    if not job.get("free") and not job.get("assigned"):
        PENDING.pop(callback.from_user.id, None)

    removed, kept = [], []
    if action == "free":
        for aid in ids:
            acc = await db.get_ad_account_by_id(aid)
            if acc is None:
                continue
            if _owner_of(aid)[0] is not None:      # became assigned since the scan
                kept.append((aid, "now assigned to a customer — skipped"))
                continue
            await _delete_account(aid)
            removed.append(aid)
    else:
        import restriction_monitor as rm
        for aid in ids:
            acc = await db.get_ad_account_by_id(aid)
            if acc is None:
                continue
            try:
                await rm.do_replacement(aid, callback.from_user.id)
            except Exception as e:
                kept.append((aid, f"replacement failed: {type(e).__name__}"))
                continue
            if _owner_of(aid)[0] is None:           # customer's slot now points to the new account
                await _delete_account(aid)
                removed.append(aid)
            else:
                kept.append((aid, "no free account — replacement queued, old one kept until it completes"))
            await asyncio.sleep(3)

    out = [f"Removed {len(removed)} account(s): {', '.join(map(str, removed)) or '—'}"]
    if kept:
        out.append("Left in place:")
        out += [f"  ID {a} — {why}" for a, why in kept]
    await callback.message.answer("\n".join(out))
