"""
admin_syncacc.py — /syncacc <account id>

Brings ONE ad account up to date with every marketplace in "All Groups & Forums".

Why: a new ad account only joins what fits in the master account's shared folder
(max ~100 chats), so with 370+ marketplaces it ends up in only a fraction of them and its
customer's ads have far fewer groups to post into.

How (same technique /check uses, so no per-group join spam):
  1. compares the account's groups with the marketplace list,
  2. takes the MASTER account as donor (it is a member of the groups),
  3. in slices of up to 100, builds a TEMPORARY shared folder on the master, the target
     account joins through it, and the temporary folder is deleted again from both accounts
     (groups stay joined — only the folder goes),
  4. marks the account as synced.
Only folders created during this run are ever deleted. Private groups (no public username)
can't be shared this way and are reported, not skipped silently.
"""
import asyncio

from aiogram import Router
from aiogram.filters import Command
from aiogram.types import Message
from telethon import errors

import check_utils as cu
import content_store as store
import database as db
import engine
import marketplace_checker as mc

router = Router()
_RUNNING = False
LIST_NAME = "All Groups & Forums"
PAUSE_BETWEEN_SLICES = 20


async def _dialogs(client):
    out = {}
    for d in await client.get_dialogs():
        if d.is_group or d.is_channel:
            out[d.id] = d.entity
    return out


@router.message(Command("syncacc"))
async def cmd_syncacc(message: Message):
    global _RUNNING
    if not store.is_admin(message.from_user.id):
        return
    parts = (message.text or "").split()
    if len(parts) != 2 or not parts[1].isdigit():
        await message.reply("Usage: /syncacc (account id)\nExample: /syncacc 55")
        return
    acc = await db.get_ad_account_by_id(int(parts[1]))
    if acc is None:
        await message.reply("No Ad Bot Account with that ID.")
        return
    master = store.get_master_account_id()
    if not master:
        await message.reply("No master account is configured, so there is no donor account to copy from.")
        return
    if acc["id"] == master:
        await message.reply("That is the master account itself — it is the donor, nothing to sync.")
        return
    if _RUNNING:
        await message.reply("A sync is already running — wait for it to finish.")
        return
    _RUNNING = True
    await message.reply(f"Syncing account {acc['id']} ({acc['phone']}) with all marketplaces using the master account as donor. "
                        "This runs in the background and takes a while; I'll report when done.")
    asyncio.create_task(_run(message.bot, message.chat.id, acc, int(master)))


async def _run(bot, chat_id, acc, master_id):
    global _RUNNING

    async def say(text):
        await bot.send_message(chat_id, text)

    donor_before = None
    try:
        target = await engine.get_client(acc["id"])
        donor = await engine.get_client(master_id)
        list_id = (await db.get_preset_lists())[0]["id"]
        markets = list(await db.get_list_marketplaces(list_id))

        target_dialogs = await _dialogs(target)
        donor_dialogs = await _dialogs(donor)
        missing = [m for m in markets if m["chat_id"] not in target_dialogs]

        shareable, no_donor, private = [], 0, 0
        for m in missing:
            ent = donor_dialogs.get(m["chat_id"])
            if ent is None:
                no_donor += 1
            elif not getattr(ent, "username", None):
                private += 1
            else:
                shareable.append(mc.Cand(m["chat_id"], getattr(ent, "title", "") or "", ent.username, ent, None))

        before_n = len(markets) - len(missing)
        await say(f"Account {acc['id']} is in {before_n} of {len(markets)} marketplaces.\n"
                  f"To join now: {len(shareable)} public groups.\n"
                  f"Can't be done this way: {private} private (no public link) + {no_donor} the master isn't in either.")
        if not shareable:
            return

        slices = cu.chunk(shareable, cu.FORUM_MAX_CHATS)
        failed = False
        for n, chunk in enumerate(slices, 1):
            donor_before = await mc._folder_ids(donor)
            try:
                fid, url, dropped = await mc._build_forum(donor, chunk)
                slug = url.split("addlist/", 1)[1].split("/")[0].split("?")[0]
                try:
                    await mc._join_chatlist(target, slug, delete_folder=True)
                except errors.RPCError as e:
                    if "CHATLISTS_TOO_MUCH" in str(e):
                        await mc._purge_joined_chatlists(target)      # frees slots, keeps groups
                        await asyncio.sleep(2)
                        await mc._join_chatlist(target, slug, delete_folder=True)
                    else:
                        raise
                await say(f"Slice {n}/{len(slices)} done ({len(chunk) - len(dropped)} groups).")
            except Exception as e:
                failed = True
                await say(f"Slice {n}/{len(slices)} failed: {mc._explain(e)}")
                break
            finally:
                # remove only the temporary folder(s) created during this slice on the donor
                try:
                    leftovers = (await mc._folder_ids(donor)) - donor_before
                    if leftovers:
                        await mc._delete_folders(donor, leftovers)
                except Exception as e2:
                    print(f"[syncacc] donor folder cleanup failed: {e2}", flush=True)
            await asyncio.sleep(PAUSE_BETWEEN_SLICES)

        after = await _dialogs(target)
        after_n = sum(1 for m in markets if m["chat_id"] in after)
        if not failed:
            await db.mark_marketplaces_synced(acc["id"], True)
        await say(f"{'⚠️ Stopped early' if failed else '✅ Sync finished'}: account {acc['id']} is now in "
                  f"{after_n} of {len(markets)} marketplaces (was {before_n}).\n"
                  f"{'Synced flag set.' if not failed else 'Run /syncacc ' + str(acc['id']) + ' again to continue — it only joins what is still missing.'}")
    except Exception as e:
        print(f"[syncacc] failed: {type(e).__name__}: {e}", flush=True)
        await say(f"Sync failed: {mc._explain(e)}")
    finally:
        _RUNNING = False
