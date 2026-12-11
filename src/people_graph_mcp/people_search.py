"""Read-only people lookup and lexical fact search."""

import base64
from datetime import datetime, timezone
import hashlib
import json
import math
import re

from .people_store import MAX_ID

MAX_QUERY = 200
MAX_RESULTS = 50
MAX_CHAT_KEY = 120
MAX_CURSOR = 160
WORD = re.compile(r"[^\W_]+")
CURSOR_TOKEN = re.compile(r"[A-Za-z0-9_-]+")

FACT_FIELDS = "f.kind, f.value, f.subject_id, f.peer AS chat_key, f.msg, f.observed_at"


def chat_scope(column, allowed_chats):
    """Return a parameterized SQL condition for a trusted column name."""
    if allowed_chats is None:
        return "", ()
    chats = tuple(allowed_chats)
    slots = ", ".join("?" for _ in chats)
    return f" AND {column} IN ({slots})", chats


def display_name_sql(person, allowed_chats):
    # In v1, names can come from any chat and have no chat provenance.
    return f"'User ' || {person}.id" if allowed_chats is not None else f"{person}.display_name"


def _phrase(term):
    return '"' + term.replace('"', '""') + '"'


def _timestamp(value, name):
    if value is None:
        return None
    try:
        if isinstance(value, str):
            if value.endswith("Z"):
                value = value[:-1] + "+00:00"
            stamp = datetime.fromisoformat(value)
            if stamp.tzinfo is None:
                stamp = stamp.replace(tzinfo=timezone.utc)
            return stamp.timestamp()
        if type(value) in (int, float) and math.isfinite(value):
            return float(value)
    except (ValueError, OverflowError, OSError):
        pass
    raise ValueError(f"Invalid {name}")


def _encode_cursor(offset, fingerprint):
    payload = json.dumps({"o": offset, "f": fingerprint}, separators=(",", ":")).encode("ascii")
    return base64.urlsafe_b64encode(payload).decode("ascii").rstrip("=")


def _decode_cursor(cursor, fingerprint):
    if isinstance(cursor, str) and len(cursor) <= MAX_CURSOR and CURSOR_TOKEN.fullmatch(cursor):
        try:
            payload = json.loads(base64.urlsafe_b64decode(cursor + "=" * (-len(cursor) % 4)))
        except ValueError:
            pass
        else:
            if isinstance(payload, dict):
                offset = payload.get("o")
                if type(offset) is int and 0 <= offset <= MAX_ID and cursor == _encode_cursor(offset, fingerprint):
                    return offset
    raise ValueError("Invalid cursor")


def search(conn, query, *, person_id=None, chat_key=None, since=None, until=None, cursor=None,
           limit=20, allowed_chats: frozenset[str] | set[str] | None = None):
    """Match lexical terms and page facts with their original chat/message IDs."""
    if chat_key is not None and (not isinstance(chat_key, str) or not 1 <= len(chat_key) <= MAX_CHAT_KEY):
        raise ValueError("Invalid chat_key")
    if type(limit) is not int or not 1 <= limit <= MAX_RESULTS:
        raise ValueError("Invalid limit")
    since = _timestamp(since, "since")
    until = _timestamp(until, "until")
    chats = sorted(allowed_chats) if allowed_chats is not None else None
    filters = json.dumps((query, person_id, chat_key, since, until, chats))
    fingerprint = hashlib.sha256(filters.encode("ascii")).hexdigest()
    offset = _decode_cursor(cursor, fingerprint) if cursor is not None else 0

    words = WORD.findall(query[:MAX_QUERY])
    chat_denied = chats is not None and (not chats or (chat_key is not None and chat_key not in chats))
    if not words or chat_denied:
        return {"people": [], "facts": [], "next_cursor": None}

    scopes = "p.id = ?" if person_id is not None else "1=1"
    scope_args = (person_id,) if person_id is not None else ()
    label = display_name_sql("p", allowed_chats)
    people = []
    if offset == 0:
        if chats is None:
            alias_match = " AND ".join("instr(n.norm, ?) > 0" for _ in words)
            name_filter = f"EXISTS (SELECT 1 FROM names AS n WHERE p.id = n.person_id AND {alias_match})"
            people_order = "p.last_seen DESC, p.id"
        else:
            name_filter = " AND ".join(f"instr(lower({label}), ?) > 0" for _ in words)
            people_order = "p.id"
        member_filter, member_args = chat_scope("m.container", chats)
        if chat_key is not None:
            member_filter += " AND m.container = ?"
            member_args += (chat_key,)
        if member_filter:
            member_filter = f" AND EXISTS (SELECT 1 FROM membership AS m WHERE m.person_id = p.id {member_filter})"
        people = conn.execute(f"""
            SELECT p.id, {label} AS display_name
            FROM persons AS p
            WHERE {scopes} AND {name_filter} {member_filter}
            ORDER BY {people_order}
            LIMIT ?
        """, (*scope_args, *(word.casefold() for word in words), *member_args, limit)).fetchall()

    match = " AND ".join(_phrase(word) for word in words)
    fact_filter, fact_args = chat_scope("f.peer", chats)
    for condition, value in (("f.peer = ?", chat_key), ("f.observed_at >= ?", since), ("f.observed_at <= ?", until)):
        if value is not None:
            fact_filter += f" AND {condition}"
            fact_args += (value,)
    # BM25 uses statistics from the entire FTS index, including hidden chats.
    rank = "bm25(facts_fts), " if chats is None else ""
    facts = conn.execute(f"""
        SELECT {FACT_FIELDS}, {label} AS display_name
        FROM facts_fts
        JOIN facts AS f ON f.id = facts_fts.rowid
        JOIN persons AS p ON p.id = f.subject_id
        WHERE facts_fts MATCH ? AND {scopes} {fact_filter}
        ORDER BY {rank}f.observed_at DESC, f.peer, f.msg
        LIMIT ? OFFSET ?
    """, (match, *scope_args, *fact_args, limit + 1, offset)).fetchall()
    return {
        "people": [dict(row) for row in people],
        "facts": [dict(row) for row in facts[:limit]],
        "next_cursor": _encode_cursor(offset + limit, fingerprint) if len(facts) > limit else None,
    }
