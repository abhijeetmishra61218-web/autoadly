"""
AutoAdly - Project backup (code + data) to a private GitHub repo.

Every 3 days the bot checks whether anything in the project folder changed
(git status). If yes it commits + pushes to GitHub; if not it does nothing.
The last-check time is stored in _backups/.github_last_sync (that folder is
git-ignored) so bot restarts don't reset the 3-day clock.

/syncgithub  (admin) runs the same check-and-push immediately and reports the result.
Token: put a GitHub personal access token (repo scope) in the file ".git_token"
next to this file — it is git-ignored, never committed.
"""

import os
import time
import asyncio
import subprocess
from datetime import datetime

from aiogram import Router, Bot
from aiogram.filters import Command
from aiogram.types import Message

import config
import content_store as store

router = Router()

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
TOKEN_FILE = os.path.join(BASE_DIR, ".git_token")
REPO_URL = "github.com/abhijeetmishra61218-web/autoadly.git"
BRANCH = "main"

BACKUP_INTERVAL_SECONDS = 3 * 24 * 60 * 60     # check for changes every 3 days
RETRY_AFTER_FAILURE_SECONDS = 6 * 60 * 60      # if a push fails, try again in 6 hours
STATE_FILE = os.path.join(BASE_DIR, "_backups", ".github_last_sync")


def _run(cmd):
    return subprocess.run(cmd, cwd=BASE_DIR, capture_output=True, text=True)


def _get_token():
    try:
        with open(TOKEN_FILE, "r") as f:
            return f.read().strip()
    except Exception:
        return None


def _read_last():
    try:
        with open(STATE_FILE) as f:
            return float(f.read().strip())
    except Exception:
        return 0.0


def _write_last(ts):
    try:
        os.makedirs(os.path.dirname(STATE_FILE), exist_ok=True)
        with open(STATE_FILE, "w") as f:
            f.write(str(ts))
    except Exception as e:
        print(f"[github_backup] could not write state file: {e}")


def do_backup():
    """Returns (status, message). status: pushed | nochange | notoken | error"""
    token = _get_token()
    if not token:
        return "notoken", "No .git_token file (or it's empty) — create a GitHub token and save it there."

    add_result = _run(["git", "add", "-A"])
    if add_result.returncode != 0:
        return "error", f"git add failed: {add_result.stderr.strip()[:300]}"

    status_result = _run(["git", "status", "--porcelain"])
    if not status_result.stdout.strip():
        return "nochange", "Nothing changed since the last backup — GitHub is already up to date."
    changed = len(status_result.stdout.strip().splitlines())

    timestamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    commit_result = _run(["git", "commit", "-m", f"Auto backup {timestamp}"])
    if commit_result.returncode != 0:
        return "error", f"git commit failed: {commit_result.stderr.strip()[:300]}"

    push_url = f"https://abhijeetmishra61218-web:{token}@{REPO_URL}"
    push_result = _run(["git", "push", push_url, BRANCH])
    if push_result.returncode != 0:
        err = push_result.stderr.replace(token, "<token>").strip()[:400]
        return "error", f"git push failed: {err}"

    return "pushed", f"Pushed {changed} changed file(s) to GitHub at {timestamp}."


async def _notify_owner(text):
    try:
        owner = store.load_admins().get("owner_id")
        if not owner:
            return
        bot = Bot(token=config.BOT_TOKEN)
        await bot.send_message(owner, text)
        await bot.session.close()
    except Exception as e:
        print(f"[github_backup] could not notify owner: {e}")


async def backup_loop():
    await asyncio.sleep(120)   # let the bot finish starting up
    while True:
        try:
            due_in = _read_last() + BACKUP_INTERVAL_SECONDS - time.time()
            if due_in > 0:
                await asyncio.sleep(min(due_in, 3600))
                continue
            status, msg = await asyncio.to_thread(do_backup)
            print(f"[github_backup] {status}: {msg}")
            if status in ("pushed", "nochange"):
                _write_last(time.time())
            else:
                # retry soon instead of waiting another 3 days, and tell the owner
                _write_last(time.time() - BACKUP_INTERVAL_SECONDS + RETRY_AFTER_FAILURE_SECONDS)
                await _notify_owner(f"⚠️ GitHub auto-backup failed: {msg}\nI'll retry in 6 hours. "
                                    "Use /syncgithub after fixing it to push right away.")
        except Exception as e:
            print(f"[github_backup] loop error: {e}")
        await asyncio.sleep(60)


@router.message(Command("syncgithub"))
async def cmd_syncgithub(message: Message):
    if not store.is_admin(message.from_user.id):
        return
    await message.reply("Checking for changes and pushing to GitHub…")
    status, msg = await asyncio.to_thread(do_backup)
    if status in ("pushed", "nochange"):
        _write_last(time.time())
    icon = {"pushed": "✅", "nochange": "✅", "notoken": "⚠️", "error": "❌"}[status]
    await message.reply(f"{icon} {msg}")
