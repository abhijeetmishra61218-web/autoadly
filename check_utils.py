"""
check_utils.py — pure helpers for the /check feature (no Telegram imports,
so everything here is unit-testable offline).
"""
import re
from collections import Counter

DIRECT_JOIN_MAX = 5        # <= this many approved groups (and no forum input) -> join by link directly
FORUM_MAX_CHATS = 100      # Telegram limit of chats inside one shared folder (free accounts)

_HOST = r"(?:https?://)?(?:www\.)?(?:t|telegram)\.me/"
ADDLIST_RE = re.compile(_HOST + r"addlist/([A-Za-z0-9_-]+)", re.I)
INVITE_RE = re.compile(_HOST + r"(?:\+|joinchat/)([A-Za-z0-9_-]+)", re.I)
PRIVATE_NUM_RE = re.compile(_HOST + r"c/\d+", re.I)
USER_URL_RE = re.compile(_HOST + r"([A-Za-z][A-Za-z0-9_]{3,31})(?:/\d+)*/?(?:\?.*)?$", re.I)
AT_RE = re.compile(r"^@([A-Za-z][A-Za-z0-9_]{3,31})$")


def parse_inputs(text: str):
    """Turns the text after /check into a de-duplicated list of
       (kind, value, normalized_identifier).
       kind: chatlist | invite | username | unsupported | invalid"""
    out, seen = [], set()
    for tok in re.split(r"[\s,]+", (text or "").strip()):
        tok = tok.strip()
        if not tok:
            continue
        m = ADDLIST_RE.search(tok)
        if m:
            item = ("chatlist", m.group(1), f"https://t.me/addlist/{m.group(1)}")
        elif INVITE_RE.search(tok):
            h = INVITE_RE.search(tok).group(1)
            item = ("invite", h, f"https://t.me/+{h}")
        elif PRIVATE_NUM_RE.search(tok):
            item = ("unsupported", tok, tok)
        elif USER_URL_RE.match(tok):
            u = USER_URL_RE.match(tok).group(1)
            item = ("username", u, f"https://t.me/{u}")
        elif AT_RE.match(tok):
            u = AT_RE.match(tok).group(1)
            item = ("username", u, f"https://t.me/{u}")
        else:
            item = ("invalid", tok, tok)
        key = (item[0], item[1].lower())
        if key in seen:
            continue
        seen.add(key)
        out.append(item)
    return out


def parse_serials(text: str, n: int):
    """'3' or '2,3' or '2 3' -> (sorted unique list of 1-based serials, error_or_None)."""
    toks = [t for t in re.split(r"[\s,]+", (text or "").strip()) if t]
    if not toks:
        return [], "Send at least one serial number, e.g. 3 or 2,3"
    serials = []
    for t in toks:
        if not t.isdigit():
            return [], f"'{t}' is not a number. Send serial numbers like 3 or 2,3"
        v = int(t)
        if v < 1 or v > n:
            return [], f"{v} is out of range — pick numbers between 1 and {n}."
        serials.append(v)
    return sorted(set(serials)), None


def chunk(items, size=FORUM_MAX_CHATS):
    return [items[i:i + size] for i in range(0, len(items), size)]


def use_forum_mode(had_chatlist_input: bool, approved_count: int, all_have_join_link: bool) -> bool:
    """Forum input always stays a forum. Plain links: forum only when more than 5
       survive the check (or when a group has no link we could join by)."""
    return had_chatlist_input or approved_count > DIRECT_JOIN_MAX or not all_have_join_link


def split_message(text: str, limit: int = 3800):
    """Splits on line boundaries so numbered lists never break mid-line."""
    parts, cur = [], ""
    for line in text.split("\n"):
        if len(cur) + len(line) + 1 > limit and cur:
            parts.append(cur)
            cur = ""
        cur += line + "\n"
    if cur.strip():
        parts.append(cur)
    return parts


def format_review(approved_links, reject_reasons, already_in_system=0):
    """approved_links: list[str] (already display-ready). reject_reasons: list[str]."""
    lines = ["check done", ""]
    if approved_links:
        for i, link in enumerate(approved_links, 1):
            lines.append(f"{i}. {link}")
    else:
        lines.append("(no approved groups)")
    lines.append("")
    lines.append(f"Approved: {len(approved_links)}")
    if reject_reasons:
        lines.append(f"Rejected: {len(reject_reasons)}")
        for reason, cnt in Counter(reject_reasons).most_common():
            lines.append(f"  - {reason}: {cnt}")
    if already_in_system:
        lines.append(f"Already in your system (skipped): {already_in_system}")
    return "\n".join(lines)
