"""
admin_upgrade.py — /upgradeclone @username

Silently (NO message to the customer):
  1. moves the customer's subscription to the Standard plan (expiry untouched),
  2. takes a free Ad Bot Account and gives it the SAME display name / bio / profile
     photo as the customer's Ad Bot #1,
  3. puts it in the customer's 2nd slot,
  4. starts the SAME advertisement on it (same source message, category and list).

Afterwards the customer's dashboard, Live Advertisement, logs and Set Advertisement
all show/handle "Ad Bot #2" exactly as if he had set it up himself.

Safety: shows a preview and needs a ✅ confirm from the admin before changing anything.
"""
import io
import time

from aiogram import Router, F
from aiogram.filters import Command
from aiogram.types import Message, CallbackQuery, InlineKeyboardMarkup, InlineKeyboardButton

import content_store as store
import database as db
import engine
import myadbot
import profile_updater as pu

router = Router()

TARGET_PLAN = "standard"
PENDING = {}   # admin_id -> dict(uid, username, free_account_id)


def _kb():
    return InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text="✅ Do it (silent)", callback_data="upclone:go"),
        InlineKeyboardButton(text="✖️ Cancel", callback_data="upclone:no"),
    ]])


async def _pick_free_account():
    """First free account whose session actually connects."""
    for acc in await db.get_all_ad_accounts():
        if acc["status"] != "free":
            continue
        try:
            client = await engine.get_client(acc["id"])
            await client.get_me()
            return acc
        except Exception as e:
            print(f"[upgradeclone] free account {acc['id']} unusable: {type(e).__name__}", flush=True)
    return None


@router.message(Command("upgradeclone"))
async def cmd_upgradeclone(message: Message):
    if not store.is_admin(message.from_user.id):
        return
    parts = (message.text or "").split()
    if len(parts) != 2:
        await message.reply("Usage: /upgradeclone @username")
        return
    uid = store.get_uid_by_username(parts[1])
    if uid is None:
        await message.reply("I don't know that username (he must have started the bot).")
        return

    sub = store.get_subscription(uid)
    if not sub:
        await message.reply("This customer has no subscription.")
        return
    if store.get_plan(TARGET_PLAN) is None:
        await message.reply(f"Plan '{TARGET_PLAN}' not found in plans.json.")
        return
    slots = store.get_customer_adbots(uid)
    if not slots or slots[0].get("ad_account_id") is None:
        await message.reply("His Ad Bot #1 has no account assigned — nothing to clone.")
        return
    if sum(1 for s in slots if s.get("ad_account_id") is not None) >= 2:
        await message.reply("He already has 2 ad bot accounts — nothing to do.")
        return
    ad = await db.get_active_ad_for_account(slots[0]["ad_account_id"])
    if ad is None:
        await message.reply("His Ad Bot #1 has no ACTIVE advertisement, so there's nothing to copy to #2.")
        return
    acc = await _pick_free_account()
    if acc is None:
        await message.reply("No usable free Ad Bot Account available right now.")
        return

    plan_now = store.get_plan(sub["plan_id"]) or {}
    PENDING[message.from_user.id] = {"uid": uid, "username": parts[1], "account_id": acc["id"]}
    left = max(0, int((sub["expiry"] - time.time()) / 86400))
    name = store.slot_display_name(slots[0], 0)
    await message.reply(
        f"Preview for {parts[1]} (id {uid})\n\n"
        f"Plan: {plan_now.get('name', sub['plan_id'])} -> Standard (expiry unchanged, {left} day(s) left)\n"
        f"Ad Bot #1: '{name}' (account {slots[0]['ad_account_id']}), ad running\n"
        f"Ad Bot #2 will be: account {acc['id']} ({acc['phone']})\n"
        f"  - same name, bio and profile photo as #1\n"
        f"  - same advertisement (source msg {ad['source_message_id']}, list {ad['marketplace_list_id']})\n"
        f"The customer is NOT notified.\n\nProceed?",
        reply_markup=_kb(),
    )


@router.callback_query(F.data.startswith("upclone:"))
async def cb_upclone(callback: CallbackQuery):
    if not store.is_admin(callback.from_user.id):
        await callback.answer("Admins only.", show_alert=True)
        return
    job = PENDING.pop(callback.from_user.id, None)
    action = callback.data.split(":", 1)[1]
    try:
        await callback.message.edit_reply_markup(reply_markup=None)
    except Exception:
        pass
    if job is None:
        await callback.answer("Nothing pending (run /upgradeclone again).", show_alert=True)
        return
    if action == "no":
        await callback.answer("Cancelled")
        await callback.message.answer("Cancelled — nothing changed.")
        return
    await callback.answer("Working…")
    try:
        report = await _do_upgrade(callback.bot, job["uid"], job["account_id"])
        await callback.message.answer(report)
    except Exception as e:
        print(f"[upgradeclone] failed: {type(e).__name__}: {e}", flush=True)
        await callback.message.answer(
            f"Failed before finishing: {type(e).__name__}: {str(e)[:200]}\n"
            "Re-check his status with /upgradeclone before trying again."
        )


async def _do_upgrade(bot, uid: int, account_id: int) -> str:
    # Re-validate right now (state may have changed since the preview).
    slots = store.get_customer_adbots(uid)
    slot0 = slots[0]
    if sum(1 for s in slots if s.get("ad_account_id") is not None) >= 2:
        return "He already has 2 ad bot accounts — nothing done."
    ad = await db.get_active_ad_for_account(slot0["ad_account_id"])
    if ad is None:
        return "His Ad Bot #1 no longer has an active ad — nothing done."
    acc = await db.get_ad_account_by_id(account_id)
    if acc is None or acc["status"] != "free":
        return "The chosen account is no longer free — run /upgradeclone again."

    display_name = store.slot_display_name(slot0, 0)
    bio = slot0.get("bio") or ""

    # ---- 1) Telegram-side profile (no DB writes yet, so a failure leaves nothing half-done) ----
    client1 = await engine.get_client(account_id)
    name_ok = await pu.update_name_bio(client1, display_name, bio)
    try:
        await pu.update_username(client1, await myadbot._buyer_username_base(uid))
    except Exception as e:
        print(f"[upgradeclone] username step failed: {e}", flush=True)

    photo_bytes, photo_ok = None, False
    fid = slot0.get("photo_file_id")
    if fid:
        photo_ok = await pu.update_photo(client1, bot, fid)
    else:
        photo_bytes = store.get_slot_cached_photo(uid, 0)
        if photo_bytes is None:        # no stored copy — take it from #1's live profile
            try:
                client0 = await engine.get_client(slot0["ad_account_id"])
                photo_bytes = await client0.download_profile_photo("me", file=bytes)
            except Exception as e:
                print(f"[upgradeclone] could not read #1's live photo: {e}", flush=True)
        if photo_bytes:
            photo_ok = await pu.update_photo_from_bytes(client1, io.BytesIO(photo_bytes))

    # ---- 2) Data changes (all silent — nothing is sent to the customer) ----
    await db.mark_ad_account_status_no_fulfill(account_id, "occupied")

    subs = store.load_subscriptions()
    subs[str(uid)]["plan_id"] = TARGET_PLAN          # expiry / purchase date untouched
    store.save_subscriptions(subs)

    store.ensure_customer_slots(uid, 2)
    idx = store.get_next_empty_slot_index(uid)
    if idx is None:
        idx = 1
    store.fill_slot_with_account(uid, idx, account_id)
    store.rename_customer_adbot(uid, idx, display_name)
    store.set_slot_bio(uid, idx, slot0.get("bio"))
    if fid:
        store.set_slot_photo(uid, idx, fid)
    elif photo_bytes:
        store.set_slot_cached_photo(uid, idx, photo_bytes)

    new_ad_id = await db.create_advertisement(
        account_id, ad["source_chat_id"], ad["source_message_id"],
        ad["category"], ad["marketplace_list_id"], ad["source_username"],
    )

    lines = [
        "Done — silently upgraded.",
        f"Plan: Standard. Ad Bot #2 = account {account_id} (slot {idx + 1}), ad id {new_ad_id} started.",
        "Posting begins within about a minute (engine picks up new ads automatically).",
        f"Name/bio applied: {'yes' if name_ok else 'NOT VERIFIED — check the profile'}",
        f"Profile photo applied: {'yes' if photo_ok else 'no (none found or upload failed)'}",
        "No message was sent to the customer.",
    ]
    return "\n".join(lines)
