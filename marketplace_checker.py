"""
marketplace_checker.py — the /check feature.

  /check <forum link | marketplace link(s)>

1. A dedicated TEST Telegram account joins everything (forum = t.me/addlist/...,
   or plain group links).
2. Every group is vetted: channels, banned/restricted/deleted groups and groups
   where the test account can't send messages are dropped.
3. Admin reviews the numbered list: Confirm / Change (remove serials) / Cancel.
4. On Confirm:
     - forum mode (forum input, or more than 5 approved groups): a fresh shared
       folder containing ONLY the approved groups is created on the test account
       and every ad account joins through it. After each successful join the
       folder is deleted from that account WITHOUT leaving the groups.
     - direct mode (5 or fewer plain links): every ad account joins by link.
   Accounts that fail are skipped and reported (phone / id / username / reason).
5. Approved groups are registered in the marketplace DB (same as /add does),
   the test account is wiped (folders deleted + all groups left), and you get
   "joined X out of Y accounts".

Test account: put a Telethon StringSession in settings.json under
"test_account_session" (use scripts/login_test_account.py).
"""
import asyncio
import time
import traceback
from dataclasses import dataclass, field
from typing import Optional

from aiogram import Router, F
from aiogram.filters import Command
from aiogram.types import (
    Message, CallbackQuery, InlineKeyboardMarkup, InlineKeyboardButton, LinkPreviewOptions,
)
from telethon import TelegramClient, errors, utils
from telethon.sessions import StringSession
from telethon.tl import types
from telethon.tl.functions.channels import JoinChannelRequest, GetParticipantRequest
from telethon.tl.functions.chatlists import (
    CheckChatlistInviteRequest, JoinChatlistInviteRequest, ExportChatlistInviteRequest,
)
from telethon.tl.functions.messages import (
    GetDialogFiltersRequest, UpdateDialogFilterRequest, ImportChatInviteRequest,
)

import check_utils as cu
import content_store as store
import database as db
import engine
import flow_state
import join_engine
from join_engine import API_ID, API_HASH

router = Router()

SESSION_TTL = 30 * 60          # review screen auto-cancels (and cleans the test account) after 30 min
TEST_JOIN_DELAY = 10           # seconds between direct joins on the TEST account
TEST_VET_DELAY = 1.0           # seconds between per-group permission checks
LEAVE_DELAY = 1.5              # seconds between leaves while wiping the test account
FOLDER_TITLE = "Markets"       # Telegram folder titles max out at 12 chars

# One user -> one flow (project convention). Used only while waiting for serial numbers.
AWAIT_SERIALS = flow_state.FlowBucket("marketplace_check_serials")

DEAD_ACCOUNT_ERRORS = {
    "AuthKeyUnregisteredError", "UserDeactivatedError", "UserDeactivatedBanError",
    "SessionRevokedError", "SessionExpiredError", "AuthKeyDuplicatedError", "PhoneNumberBannedError",
}


class CheckError(Exception):
    """Expected, user-facing failure."""


@dataclass
class Cand:
    peer_id: int
    title: str
    username: Optional[str]
    entity: object
    join_identifier: Optional[str]     # link usable by ad accounts in direct mode
    ok: bool = False
    reason: str = ""

    @property
    def display(self) -> str:
        if self.username:
            return f"https://t.me/{self.username}"
        if self.join_identifier:
            return self.join_identifier
        return f"[private group, no public link] {self.title}"

    @property
    def hint(self) -> str:
        return self.username or self.join_identifier or str(abs(self.peer_id))[3:] if str(self.peer_id).startswith('-100') and not (self.username or self.join_identifier) else (self.username or self.join_identifier or str(abs(self.peer_id)))


@dataclass
class Session:
    admin_id: int
    chat_id: int
    bot: object
    client: Optional[TelegramClient] = None
    state: str = "starting"            # starting | review | awaiting_serials | running
    cands: list = field(default_factory=list)
    rejected: list = field(default_factory=list)     # reasons (strings)
    already_in_system: int = 0
    had_chatlist: bool = False
    task: Optional[asyncio.Task] = None
    ttl: Optional[asyncio.Task] = None
    wiped: bool = False                # test account already cleaned this run

    @property
    def approved(self):
        return [c for c in self.cands if c.ok]


_SESSION: Optional[Session] = None


# ───────────────────────── messaging helpers ─────────────────────────

async def _say(sess: Session, text: str, markup=None):
    parts = cu.split_message(text) or [text]
    last = None
    for i, part in enumerate(parts):
        last = await sess.bot.send_message(
            sess.chat_id, part.rstrip(),
            reply_markup=markup if i == len(parts) - 1 else None,
            link_preview_options=LinkPreviewOptions(is_disabled=True),
        )
    return last


def _review_markup():
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="✅ Confirm", callback_data="mchk:confirm"),
         InlineKeyboardButton(text="✏️ Change", callback_data="mchk:change")],
        [InlineKeyboardButton(text="✖️ Cancel", callback_data="mchk:cancel")],
    ])


def _explain(e: Exception) -> str:
    name = type(e).__name__
    if name in DEAD_ACCOUNT_ERRORS:
        return f"account deleted/banned or session revoked ({name}) — remove it with /removeno"
    if isinstance(e, errors.FloodWaitError):
        return f"Telegram flood-wait ({e.seconds}s)"
    table = {
        "ChannelsTooMuchError": "account is in too many chats",
        "UserChannelsTooMuchError": "account is in too many chats",
        "InviteHashExpiredError": "invite link expired",
        "InviteHashInvalidError": "invite link invalid",
        "InviteRequestSentError": "group needs admin approval to join",
        "UserBannedInChannelError": "account is banned in that group",
        "ChannelPrivateError": "group is private/unavailable",
        "UsernameNotOccupiedError": "username does not exist",
        "UsernameInvalidError": "username invalid",
    }
    return table.get(name, f"{name}: {str(e)[:120]}")


# ───────────────────────── Telegram primitives ─────────────────────────

async def _call(client, request, retries: int = 1):
    """client(request) with one automatic short flood-wait retry."""
    try:
        return await client(request)
    except errors.FloodWaitError as e:
        if retries > 0 and e.seconds <= 300:
            await asyncio.sleep(e.seconds + 1)
            return await _call(client, request, retries - 1)
        raise


async def _folders(client):
    res = await client(GetDialogFiltersRequest())
    return list(getattr(res, "filters", res) or [])


async def _folder_ids(client) -> set:
    return {f.id for f in await _folders(client) if isinstance(getattr(f, "id", None), int) and f.id != 0}


async def _delete_folders(client, ids) -> int:
    """Deletes folder(s) ONLY — never leaves the chats inside (that's a separate API call we don't make)."""
    n = 0
    for fid in ids:
        try:
            await _call(client, UpdateDialogFilterRequest(id=fid, filter=None))
            n += 1
        except Exception as e:
            print(f"[check] could not delete folder {fid}: {e}", flush=True)
    return n


async def _purge_joined_chatlists(client) -> int:
    """Deletes shared-folder (forum) folders this account JOINED, to free Telegram's
       'joined shared folders' slots (CHATLISTS_TOO_MUCH). Deletes the folder only —
       the groups inside stay joined. Never touches:
         - normal folders (not shared folders),
         - folders that have their own invite links (has_my_invites): those are OWNED
           shared folders, e.g. the master account's invite source."""
    ids = []
    for f in await _folders(client):
        if isinstance(f, types.DialogFilterChatlist) and not getattr(f, "has_my_invites", False):
            ids.append(f.id)
    return await _delete_folders(client, ids) if ids else 0


JOIN_BATCH = 90   # a free account's folder holds 100 chats; forums can be bigger, so join in slices


async def _join_chatlist(client, slug: str, delete_folder: bool = True):
    """Joins a shared folder link. Returns the list of chat entities in it.
       Big forums (more chats than one free-account folder can hold) are joined in
       slices of JOIN_BATCH: after each slice the auto-created folder is deleted
       (chats stay joined) so the next slice lands in a fresh folder.
       The folder Telegram auto-creates is detected by diffing folder ids before/after,
       so only folders THIS join created are deleted."""
    before = await _folder_ids(client)
    res = await _call(client, CheckChatlistInviteRequest(slug=slug))
    chats = list(getattr(res, "chats", []) or [])
    pending = getattr(res, "missing_peers", None)          # ChatlistInviteAlready
    if pending is None:
        pending = getattr(res, "peers", [])                # ChatlistInvite
    pending_ids = {utils.get_peer_id(p) for p in pending}
    to_join = [await client.get_input_entity(c) for c in chats if utils.get_peer_id(c) in pending_ids]

    for i in range(0, len(to_join), JOIN_BATCH):
        await _call(client, JoinChatlistInviteRequest(slug=slug, peers=to_join[i:i + JOIN_BATCH]))
        more_coming = i + JOIN_BATCH < len(to_join)
        if more_coming:
            created = (await _folder_ids(client)) - before
            if created:
                await _delete_folders(client, created)
            await asyncio.sleep(3)

    if delete_folder:
        created = (await _folder_ids(client)) - before
        if created:
            await _delete_folders(client, created)
    return chats


async def _join_direct(client, kind: str, value: str, normalized: str):
    """Returns (entity, None) or (None, reason) for one plain group link."""
    try:
        if kind == "invite":
            try:
                upd = await _call(client, ImportChatInviteRequest(value))
                chats = getattr(upd, "chats", None)
                entity = chats[0] if chats else await client.get_entity(normalized)
            except errors.UserAlreadyParticipantError:
                entity = await client.get_entity(normalized)
        else:
            entity = await client.get_entity(value)
            if isinstance(entity, types.User):
                return None, "not a group (user/bot)"
            try:
                await _call(client, JoinChannelRequest(entity))
            except errors.UserAlreadyParticipantError:
                pass
        return entity, None
    except Exception as e:
        return None, _explain(e)


async def _vet(client, entity):
    """-> (ok, reason). Implements the rules: channel / banned / can't-send are rejected."""
    if isinstance(entity, (types.ChatForbidden, types.ChannelForbidden)):
        return False, "banned / no access"
    if isinstance(entity, types.User):
        return False, "not a group (user/bot)"

    restriction = getattr(entity, "restriction_reason", None) or []
    if any(getattr(r, "platform", "") == "all" for r in restriction):
        return False, "banned/restricted by Telegram"

    if isinstance(entity, types.Channel):
        if entity.broadcast:                      # includes broadcast-only gigagroups
            return False, "channel (can't post)"
        if not entity.megagroup:
            return False, "not a group"
        if entity.left:
            return False, "test account not a member"
    elif isinstance(entity, types.Chat):
        if entity.deactivated:
            return False, "deactivated / deleted"
        if entity.left or getattr(entity, "kicked", False):
            return False, "test account not a member"
    else:
        return False, "unsupported chat type"

    # Admins/creators can always post; for everyone else check the group-wide rule…
    if not (getattr(entity, "creator", False) or getattr(entity, "admin_rights", None)):
        dbr = getattr(entity, "default_banned_rights", None)
        if dbr is not None and dbr.send_messages:
            return False, "members can't send messages"
        # …and this specific account's own record in the group (banned / muted / left).
        try:
            if isinstance(entity, types.Channel):
                res = await client(GetParticipantRequest(entity, types.InputPeerSelf()))
                part = res.participant
                if isinstance(part, types.ChannelParticipantLeft):
                    return False, "test account not a member"
                if isinstance(part, types.ChannelParticipantBanned):
                    if part.left:
                        return False, "test account banned in group"
                    br = part.banned_rights
                    if br is not None and br.send_messages:
                        return False, "test account can't send messages"
        except errors.UserNotParticipantError:
            return False, "test account not a member"
        except errors.FloodWaitError as e:
            await asyncio.sleep(min(e.seconds, 120) + 1)
            return False, "check hit a flood-wait (re-run /check for it)"
        except Exception as e:
            return False, f"check failed ({type(e).__name__}: {str(e)[:60]})"
    return True, ""


async def _wipe_test_account(client) -> dict:
    """Makes the test account clean: deletes every folder, leaves every group/channel."""
    out = {"folders": 0, "left": 0, "failed": 0}
    try:
        out["folders"] = await _delete_folders(client, await _folder_ids(client))
    except Exception as e:
        print(f"[check] wipe: folder cleanup failed: {e}", flush=True)
    try:
        dialogs = [d async for d in client.iter_dialogs() if d.is_group or d.is_channel]
    except Exception as e:
        print(f"[check] wipe: listing dialogs failed: {e}", flush=True)
        return out
    for d in dialogs:
        try:
            await client.delete_dialog(d.entity)      # leaves the chat
            out["left"] += 1
        except errors.FloodWaitError as e:
            await asyncio.sleep(min(e.seconds, 300) + 1)
            try:
                await client.delete_dialog(d.entity)
                out["left"] += 1
            except Exception:
                out["failed"] += 1
        except Exception:
            out["failed"] += 1
        await asyncio.sleep(LEAVE_DELAY)
    return out


async def _open_test_client() -> TelegramClient:
    string = store.load_settings().get("test_account_session")
    if not string:
        raise CheckError(
            "No test account configured yet.\n\n"
            "Run on the VM:  python scripts/login_test_account.py\n"
            "(it stores the session in settings.json as 'test_account_session'), then retry /check."
        )
    client = TelegramClient(StringSession(string), API_ID, API_HASH, receive_updates=False)
    await client.connect()
    if not await client.is_user_authorized():
        await client.disconnect()
        raise CheckError("The test account session is no longer valid — re-run scripts/login_test_account.py.")
    me = await client.get_me()
    # SAFETY: we wipe this account — refuse if it's one of the ad accounts.
    mine = "".join(ch for ch in (me.phone or "") if ch.isdigit())
    for a in await db.get_all_ad_accounts():
        if mine and "".join(ch for ch in (a["phone"] or "") if ch.isdigit()) == mine:
            await client.disconnect()
            raise CheckError("Safety stop: the test account is also an Ad Bot Account. Use a separate number for testing.")
    return client


# ───────────────────────── phase 1: gather + vet ─────────────────────────

async def _gather(sess: Session, parsed):
    client = sess.client
    seen = set()
    first_direct = True
    for kind, value, normalized in parsed:
        if kind in ("unsupported", "invalid"):
            sess.rejected.append("unsupported/invalid link" if kind == "invalid" else "private numeric link (can't join)")
            continue
        if kind == "chatlist":
            sess.had_chatlist = True
            try:
                chats = await _join_chatlist(client, value, delete_folder=True)   # old forum folder removed right away
            except Exception as e:
                sess.rejected.append(f"forum link failed: {_explain(e)}")
                continue
            for ch in chats:
                pid = utils.get_peer_id(ch)
                if pid in seen:
                    continue
                seen.add(pid)
                sess.cands.append(Cand(pid, getattr(ch, "title", "") or "", getattr(ch, "username", None), ch, None))
            continue
        # plain group link
        if not first_direct:
            await asyncio.sleep(TEST_JOIN_DELAY)
        first_direct = False
        entity, reason = await _join_direct(client, kind, value, normalized)
        if entity is None:
            sess.rejected.append(f"couldn't join: {reason}")
            continue
        pid = utils.get_peer_id(entity)
        if pid in seen:
            continue
        seen.add(pid)
        sess.cands.append(Cand(pid, getattr(entity, "title", "") or "", getattr(entity, "username", None), entity, normalized))


async def _vet_all(sess: Session):
    client = sess.client
    for c in sess.cands:
        if await db.get_marketplace_by_chat_id(c.peer_id):
            c.ok, c.reason = False, "already in system"
            sess.already_in_system += 1
            continue
        try:
            c.entity = await client.get_entity(c.entity)     # fresh copy with current rights/flags
        except Exception as e:
            c.ok, c.reason = False, f"unavailable ({type(e).__name__})"
            sess.rejected.append(f"deleted / unavailable ({type(e).__name__})")
            continue
        c.username = getattr(c.entity, "username", None) or c.username
        c.ok, c.reason = await _vet(client, c.entity)
        if not c.ok:
            sess.rejected.append(c.reason)
        await asyncio.sleep(TEST_VET_DELAY)


async def _show_review(sess: Session):
    sess.state = "review"
    text = cu.format_review([c.display for c in sess.approved], sess.rejected, sess.already_in_system)
    if sess.approved:
        text += "\n\nConfirm to go live, or Change to remove some serials first."
        await _say(sess, text, _review_markup())
        _arm_ttl(sess)
    else:
        await _say(sess, text + "\n\nNothing to add — test account is being cleaned up.")
        await _finish(sess)


# ───────────────────────── phase 2: execute ─────────────────────────

async def _safe_username(client) -> str:
    try:
        me = await client.get_me()
        return f"@{me.username}" if me.username else "(no username)"
    except Exception:
        return "(unknown)"


async def _report_fail(sess, acct, username, reason):
    await _say(sess, f"⚠️ Failed: account ID {acct['id']} | {acct['phone']} | {username}\nReason: {reason}")


async def _build_forum(client, chunk):
    """Creates a NEW shared folder with just `chunk` and exports its invite link.
       Returns (folder_id, url, dropped_cands). Private groups the test account can't
       share are dropped (reported) so one bad group doesn't kill the whole forum."""
    existing = await _folder_ids(client)
    fid = next(i for i in range(2, 256) if i not in existing)
    try:
        title = types.TextWithEntities(text=FOLDER_TITLE, entities=[])
    except Exception:
        title = FOLDER_TITLE

    async def make(cands):
        peers = [await client.get_input_entity(c.entity) for c in cands]
        flt = types.DialogFilterChatlist(id=fid, title=title, pinned_peers=[], include_peers=peers)
        await _call(client, UpdateDialogFilterRequest(id=fid, filter=flt))
        res = await _call(client, ExportChatlistInviteRequest(
            chatlist=types.InputChatlistDialogFilter(filter_id=fid), title=FOLDER_TITLE, peers=peers))
        return res.invite.url

    dropped = []
    try:
        return fid, await make(chunk), dropped
    except errors.RPCError as first_err:
        keep = [c for c in chunk if c.username]
        dropped = [c for c in chunk if not c.username]
        if not dropped or not keep:
            raise first_err
        return fid, await make(keep), dropped


async def _join_accounts_forum(sess, accounts, url, ok_flags):
    slug = url.split("addlist/", 1)[1].split("/")[0].split("?")[0]
    for n, acct in enumerate(accounts):
        username = "(unknown)"
        try:
            client = await engine.get_client(acct["id"])
            username = await _safe_username(client)
            try:
                await _join_chatlist(client, slug, delete_folder=True)   # folder deleted, groups kept
            except errors.RPCError as e:
                if "CHATLISTS_TOO_MUCH" in str(e) and acct["id"] != store.get_master_account_id():
                    await _purge_joined_chatlists(client)                 # free the slots, keep all groups
                    await asyncio.sleep(2)
                    await _join_chatlist(client, slug, delete_folder=True)
                else:
                    raise
            try:
                await client.get_dialogs()                           # refresh entity cache so posting works immediately
            except Exception:
                pass
        except Exception as e:
            ok_flags[acct["id"]] = False
            if type(e).__name__ in DEAD_ACCOUNT_ERRORS:
                await engine.disconnect_and_forget_client(acct["id"])
            await _report_fail(sess, acct, username, _explain(e))
        if n < len(accounts) - 1:
            await asyncio.sleep(join_engine.ACCOUNT_DELAY)


async def _join_accounts_direct(sess, accounts, cands, ok_flags, joined_ids):
    for n, acct in enumerate(accounts):
        username, floods = "(unknown)", 0
        try:
            client = await engine.get_client(acct["id"])
            username = await _safe_username(client)
        except Exception as e:
            ok_flags[acct["id"]] = False
            if type(e).__name__ in DEAD_ACCOUNT_ERRORS:
                await engine.disconnect_and_forget_client(acct["id"])
            await _report_fail(sess, acct, username, _explain(e))
            continue
        failed_links = []
        for c in cands:
            res = await join_engine.join_one(client, c.join_identifier)
            if res == "FLOODWAIT":
                floods += 1
                failed_links.append(c.hint)
                if floods >= 3:
                    break
            elif res:
                floods = 0
                joined_ids.add(c.peer_id)
            else:
                failed_links.append(c.hint)
            await asyncio.sleep(join_engine.JOIN_DELAY)
        if failed_links:
            ok_flags[acct["id"]] = False
            await _report_fail(sess, acct, username, f"could not join: {', '.join(failed_links)[:300]}")
        if n < len(accounts) - 1:
            await asyncio.sleep(join_engine.ACCOUNT_DELAY)


async def _execute(sess: Session):
    sess.state = "running"
    approved = sess.approved
    accounts = list(await db.get_all_ad_accounts())
    if not accounts:
        await _say(sess, "No Ad Bot Accounts exist yet — add some with /addadbot first. Cleaning up test account.")
        return
    ok_flags = {a["id"]: True for a in accounts}
    joined_ids, dropped_all = set(), []

    forum = cu.use_forum_mode(sess.had_chatlist, len(approved), all(c.join_identifier for c in approved))
    await _say(sess, f"Joining {len(approved)} group(s) on {len(accounts)} account(s) via "
                     f"{'a new forum' if forum else 'direct links'} — this takes a while, I'll report when done.")

    if forum:
        for chunk in cu.chunk(approved, cu.FORUM_MAX_CHATS):
            fid, url, dropped = await _build_forum(sess.client, chunk)
            dropped_all += dropped
            await _say(sess, f"New forum created ({len(chunk) - len(dropped)} groups): {url}\nJoining accounts…")
            await _join_accounts_forum(sess, accounts, url, ok_flags)
            await _delete_folders(sess.client, [fid])      # free the test account's shared-folder slot
            joined_ids |= {c.peer_id for c in chunk if c not in dropped}
        # if every account failed nothing actually joined
        if not any(ok_flags.values()):
            joined_ids = set()
    else:
        await _join_accounts_direct(sess, accounts, approved, ok_flags, joined_ids)

    # Register what actually got joined (same registration /add performs).
    registered, newly = 0, []
    # register_marketplace() files new groups under list_id=1, but users' ads run from the
    # "All Groups & Forums" preset — look it up by name so new groups actually get ads.
    all_list_id = (await db.get_preset_lists())[0]["id"]
    for c in approved:
        if c.peer_id not in joined_ids:
            continue
        try:
            mid = await join_engine.register_marketplace(sess.client, c.entity, c.hint)
            await db.add_marketplace_to_all_lists(mid, list_id=all_list_id)
            registered += 1
            newly.append(c)
        except Exception as e:
            print(f"[check] register failed for {c.hint}: {e}", flush=True)

    # Keep the master account's folder in sync so FUTURE new accounts get these too.
    try:
        master_id = store.get_master_account_id()
        if master_id and newly:
            mc = await engine.get_client(master_id)
            await mc.get_dialogs()
            ents = []
            for c in newly:
                try:
                    ents.append((await mc.get_entity(c.peer_id), c.hint))
                except Exception:
                    pass
            await join_engine.sync_entities_to_master_folder(ents)
    except Exception as e:
        print(f"[check] master folder sync failed: {e}", flush=True)

    # Test account: wipe folders + leave every group.
    wipe = await _wipe_test_account(sess.client)
    sess.wiped = True

    ok_n = sum(1 for v in ok_flags.values() if v)
    lines = [
        "✅ Marketplace join finished",
        f"Joined marketplaces on {ok_n} out of {len(accounts)} accounts",
        f"Marketplaces registered in system: {registered} of {len(approved)}",
    ]
    if ok_n < len(accounts):
        lines.append(f"{len(accounts) - ok_n} account(s) failed — see the ⚠️ messages above.")
    if dropped_all:
        lines.append(f"{len(dropped_all)} private group(s) couldn't be put in the shared forum (not shareable by the test account) and were skipped:")
        lines += [f"  - {c.title}" for c in dropped_all[:15]]
    lines.append(f"Test account cleaned (left {wipe['left']} chats, {wipe['failed']} failed).")
    await _say(sess, "\n".join(lines))


# ───────────────────────── lifecycle ─────────────────────────

def _arm_ttl(sess: Session):
    if sess.ttl:
        sess.ttl.cancel()

    async def _expire():
        await asyncio.sleep(SESSION_TTL)
        if _SESSION is sess and sess.state in ("review", "awaiting_serials"):
            try:
                await _say(sess, "⏱ /check review timed out — cancelled and test account cleaned up.")
            except Exception:
                pass
            await _finish(sess)

    sess.ttl = asyncio.create_task(_expire())


async def _finish(sess: Session):
    """Always leaves the test account clean and frees the single check slot."""
    global _SESSION
    me = asyncio.current_task()
    if sess.ttl and sess.ttl is not me:
        sess.ttl.cancel()
    AWAIT_SERIALS.clear_user(sess.admin_id)
    if sess.client:
        try:
            if not sess.wiped:
                await _wipe_test_account(sess.client)
                sess.wiped = True
        except Exception as e:
            print(f"[check] final wipe failed: {e}", flush=True)
        try:
            await sess.client.disconnect()
        except Exception:
            pass
        sess.client = None
    if _SESSION is sess:
        _SESSION = None


async def _run_check(sess: Session, parsed):
    try:
        sess.client = await _open_test_client()
        await _say(sess, "Test account connected. Cleaning it, then joining & vetting — this can take several minutes…")
        await _wipe_test_account(sess.client)      # recover from any earlier crash/leftovers
        await _gather(sess, parsed)
        await _say(sess, f"Joined {len(sess.cands)} group(s). Checking each one…")
        await _vet_all(sess)
        await _show_review(sess)
    except CheckError as e:
        await _say(sess, str(e))
        await _finish(sess)
    except Exception as e:
        traceback.print_exc()
        await _say(sess, f"/check crashed: {type(e).__name__}: {str(e)[:200]}\nTest account is being cleaned up.")
        await _finish(sess)


async def _run_execute(sess: Session):
    try:
        await _execute(sess)
    except Exception as e:
        traceback.print_exc()
        try:
            await _say(sess, f"Join run crashed: {type(e).__name__}: {str(e)[:200]}\nWhatever already joined stays joined; cleaning test account.")
            await _wipe_test_account(sess.client)
        except Exception:
            pass
    finally:
        sess.state = "running"
        await _finish(sess)


# ───────────────────────── handlers ─────────────────────────

@router.message(Command("check"))
async def cmd_check(message: Message):
    global _SESSION
    if not store.is_admin(message.from_user.id):
        return
    parts = (message.text or "").split(maxsplit=1)
    parsed = cu.parse_inputs(parts[1] if len(parts) > 1 else "")
    if not parsed:
        await message.reply(
            "Usage:\n/check <forum link>\n/check <marketplace link> [more links...]\n\n"
            "Forum link = https://t.me/addlist/...\nCancel a running check with /cancelcheck"
        )
        return
    if _SESSION is not None:
        await message.reply("A /check is already running or waiting for your confirmation. Finish it or use /cancelcheck.")
        return
    flow_state.cancel_user(message.from_user.id)
    sess = Session(admin_id=message.from_user.id, chat_id=message.chat.id, bot=message.bot)
    _SESSION = sess                                   # claim the slot before any await
    sess.task = asyncio.create_task(_run_check(sess, parsed))
    bad = [v for k, v, _ in parsed if k in ("invalid", "unsupported")]
    note = f"\n(ignoring {len(bad)} unrecognised item(s))" if bad else ""
    await message.reply(f"Checking {len(parsed)} link(s)…{note}")


@router.message(Command("cancelcheck"))
async def cmd_cancelcheck(message: Message):
    if not store.is_admin(message.from_user.id):
        return
    sess = _SESSION
    if sess is None:
        await message.reply("No /check in progress.")
        return
    if sess.state == "running":
        await message.reply("The join run has already started and can't be cancelled safely — it will finish and clean up by itself.")
        return
    if sess.task and not sess.task.done() and sess.task is not asyncio.current_task():
        sess.task.cancel()
    await _finish(sess)
    await message.reply("Cancelled. Test account cleaned up.")


@router.callback_query(F.data.startswith("mchk:"))
async def cb_check(callback: CallbackQuery):
    if not store.is_admin(callback.from_user.id):
        await callback.answer("Admins only.", show_alert=True)
        return
    sess = _SESSION
    action = callback.data.split(":", 1)[1]
    if sess is None or sess.state not in ("review", "awaiting_serials"):
        await callback.answer("This check is no longer active.", show_alert=True)
        return

    if action == "confirm":
        sess.state = "running"
        if sess.ttl:
            sess.ttl.cancel()
        AWAIT_SERIALS.clear_user(sess.admin_id)
        try:
            await callback.message.edit_reply_markup(reply_markup=None)
        except Exception:
            pass
        await callback.answer("Confirmed")
        sess.task = asyncio.create_task(_run_execute(sess))

    elif action == "change":
        sess.state = "awaiting_serials"
        AWAIT_SERIALS[sess.admin_id] = True
        _arm_ttl(sess)
        await callback.answer()
        await callback.message.answer(
            "Send the serial number(s) to remove.\nOne: 3\nSeveral: 2,3")

    elif action == "cancel":
        await callback.answer("Cancelling…")
        try:
            await callback.message.edit_reply_markup(reply_markup=None)
        except Exception:
            pass
        await _finish(sess)
        await callback.message.answer("Cancelled. Test account cleaned up.")


@router.message(F.text, ~F.text.startswith("/"), F.from_user.id.in_(AWAIT_SERIALS.keys()))
async def on_serials(message: Message):
    sess = _SESSION
    if sess is None or sess.state != "awaiting_serials" or message.from_user.id != sess.admin_id:
        return
    approved = sess.approved
    serials, err = cu.parse_serials(message.text, len(approved))
    if err:
        await message.reply(err)
        return
    for s in serials:
        approved[s - 1].ok = False
        approved[s - 1].reason = "removed by admin"
    AWAIT_SERIALS.clear_user(sess.admin_id)
    sess.state = "review"
    text = cu.format_review([c.display for c in sess.approved], sess.rejected, sess.already_in_system)
    if not sess.approved:
        await _say(sess, text + "\n\nYou removed everything — nothing left to add. Cleaning up test account.")
        await _finish(sess)
        return
    await _say(sess, text + "\n\nConfirm, or Change again.", _review_markup())
    _arm_ttl(sess)


@router.message(Command("cleanfolders"))
async def cmd_cleanfolders(message: Message):
    """Deletes joined shared folders on every ad account (groups stay joined).
       Skips the master account and any folder that has its own invite links."""
    if not store.is_admin(message.from_user.id):
        return
    master = store.get_master_account_id()
    accounts = [a for a in await db.get_all_ad_accounts() if a["id"] != master]
    await message.reply(f"Cleaning leftover forum folders on {len(accounts)} account(s) (groups are NOT left)…")
    total, lines = 0, []
    for a in accounts:
        try:
            client = await engine.get_client(a["id"])
            n = await _purge_joined_chatlists(client)
            total += n
            if n:
                lines.append(f"ID {a['id']} | {a['phone']}: removed {n} folder(s)")
        except Exception as e:
            lines.append(f"ID {a['id']} | {a['phone']}: failed — {_explain(e)}")
        await asyncio.sleep(1)
    await message.reply("Done. Removed %d folder(s) in total.\n%s" % (total, "\n".join(lines)))


@router.message(Command("fixlists"))
async def cmd_fixlists(message: Message):
    """One-off backfill: puts every marketplace in the database into 'All Groups & Forums'
       (the list users' ads run from). Safe to re-run — already-present items are skipped.
       /remove deletes the marketplace row, so removed ones are not resurrected."""
    if not store.is_admin(message.from_user.id):
        return
    presets = await db.get_preset_lists()
    list_id = presets[0]["id"]
    before = len(await db.get_list_marketplaces(list_id))
    await db.populate_preset_list_all()
    after = len(await db.get_list_marketplaces(list_id))
    await message.reply(f"'All Groups & Forums' (list {list_id}): {before} -> {after} marketplaces "
                        f"({after - before} added).")
