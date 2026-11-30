"""
Logs in the dedicated TEST Telegram account used by /check and stores its
session in settings.json ("test_account_session").

Run from the project folder on the VM:
    python scripts/login_test_account.py

Use a SEPARATE number — /check wipes this account (leaves every group, deletes all folders).
"""
import os
import sys
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from telethon.sync import TelegramClient
from telethon.sessions import StringSession
import content_store as store
from join_engine import API_ID, API_HASH

with TelegramClient(StringSession(), API_ID, API_HASH) as client:   # prompts for phone, code, 2FA
    me = client.get_me()
    s = store.load_settings()
    s["test_account_session"] = client.session.save()
    store.save_settings(s)
    print(f"Saved test account session for {me.first_name} (+{me.phone}).")
