"""Read supported chat exports into the importer's common model."""

from collections import Counter, defaultdict
from contextlib import closing
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from email.errors import HeaderParseError
from email.header import decode_header
from email.headerregistry import Address
from email.utils import getaddresses, parseaddr, parsedate_to_datetime
import hashlib
import json
import mailbox
import math
from pathlib import Path
import re
import unicodedata

from . import telegram_export
from .people_search import MAX_CHAT_KEY
from .people_store import MAX_ID
from .telegram_export import Chat, EXCERPT_LIMIT, ExportError, LABEL_LIMIT, Message


FORMATS = ("auto", "telegram", "jsonl", "whatsapp", "mbox")
_EXTENSIONS = {".txt": "whatsapp", ".jsonl": "jsonl", ".ndjson": "jsonl", ".mbox": "mbox"}
_CHAT_KINDS = ("user", "group", "supergroup")
_BIDI = "\u200e\u200f"
_WA_SPACE = r"[ \t\u00a0\u202f\u200e\u200f]"
_WA_DATE_TIME = (
    r"(?P<first>[0-9]{1,2})(?P<separator>[/.])(?P<second>[0-9]{1,2})"
    r"(?P=separator)(?P<year>[0-9]{4}|[0-9]{2}),"
    rf"{_WA_SPACE}*(?P<hour>[0-9]{{1,2}}):(?P<minute>[0-9]{{2}})"
    rf"(?::(?P<seconds>[0-9]{{2}}))?(?:{_WA_SPACE}*(?P<meridiem>AM|PM))?"
)
_WA_HEADERS = (
    re.compile(rf"^{_WA_DATE_TIME}{_WA_SPACE}+-{_WA_SPACE}+(?P<body>.*)$", re.IGNORECASE),
    re.compile(rf"^\[{_WA_DATE_TIME}{_WA_SPACE}*\]{_WA_SPACE}*(?P<body>.*)$", re.IGNORECASE),
)
_WA_AUTHOR_SEPARATOR = re.compile(rf":{_WA_SPACE}+")
_WA_MEDIA = re.compile(r"(?:media|image|video|audio|sticker|document|gif) omitted", re.IGNORECASE)
_WA_MEDIA_WRAPPERS = _BIDI + " \t\u00a0\u202f<>[]"
_MAIL_ID_TOKENS = re.compile(r"<([^<>()\s\\]+@[^<>()\s\\]+)>|[()]|\\.")
_MAIL_SUBJECT_PREFIXES = re.compile(r"^(?:(?:re|fwd?):\s*)+", re.IGNORECASE)


@dataclass(frozen=True)
class _Mail:
    message: Message
    message_id: str | None
    references: tuple[str, ...]
    replies: tuple[str, ...]
    subject: str
    participants: frozenset[str]
    blind_recipients: frozenset[str]
    copied: bool
    fingerprint: str

    @property
    def ancestor(self):
        return next(iter(self.references or self.replies), None)


def detect_format(path):
    """Infer the format from the extension, retaining Telegram as the fallback."""
    return _EXTENSIONS.get(Path(path).suffix.lower(), "telegram")


def load_chats(path, *, fmt="auto", chat_title=None, skipped=None, stream=False):
    """Load an archive, optionally streaming Telegram chats and their messages."""
    path = Path(path)
    if fmt == "auto":
        fmt = detect_format(path)
    if fmt == "telegram":
        chats = telegram_export.iter_chats(path, skipped=skipped, check_duplicates=not stream)
        return chats if stream else [replace(chat, messages=list(chat.messages)) for chat in chats]
    if fmt not in FORMATS:
        raise ExportError("Unsupported export format.")
    try:
        if fmt == "mbox":
            chats = _read_mbox(path)
        else:
            with path.open(encoding="utf-8-sig") as lines:
                if fmt == "jsonl":
                    chats = _jsonl(lines)
                else:
                    chats = _whatsapp(lines, (chat_title or "").strip() or path.stem)
    except (OSError, mailbox.Error) as failure:
        raise ExportError(f"Cannot read export ({type(failure).__name__}).") from None
    except UnicodeError:
        raise ExportError("The export must be valid UTF-8.") from None
    if not chats:
        raise ExportError("No supported chat contains attributable messages.")
    return chats


def _stable_id(source, key):
    digest = hashlib.sha256(f"{source}:{key}".encode("utf-8")).digest()
    return (int.from_bytes(digest[:8], "big") & ((1 << 62) - 1)) or 1


def _generated_id(source, identity, occurrences):
    """Identify ID-less messages while preserving identical occurrences in one archive."""
    occurrences[identity] += 1
    return _synthetic_message_id(source, json.dumps((identity, occurrences[identity])))


def _synthetic_message_id(source, key):
    # Stay within the viewer's exact integer range and outside JSONL's explicit IDs.
    return -((_stable_id(source, key) & ((1 << 53) - 1)) or 1)


def _chat_key(source, value):
    key = f"{source}:{value}"
    if len(key) <= MAX_CHAT_KEY:
        return key
    # A separate prefix prevents a literal short ID from matching a shortened key.
    prefix = f"{source}-long:"
    suffix = ":" + hashlib.sha256(key.encode("utf-8")).hexdigest()[:16]
    return prefix + value[:MAX_CHAT_KEY - len(prefix) - len(suffix)] + suffix


def _identifier(value, field):
    if type(value) is int or (isinstance(value, str) and value.strip()):
        return value
    raise ExportError(f"{field} must be a non-empty string or integer.")


def _message_id(row, field, missing):
    if field not in row:
        return missing
    value = row[field]
    if type(value) is int and 1 <= value <= MAX_ID:
        return value
    raise ExportError(f"{field} is outside the supported message ID range.")


def _string(row, field):
    value = row.get(field, "")
    if not isinstance(value, str):
        raise ExportError(f"{field} must be a string.")
    return value.strip()


def _as_utc(stamp):
    if stamp.tzinfo is None:
        stamp = stamp.replace(tzinfo=timezone.utc)
    return stamp.timestamp()


def _jsonl_timestamp(value):
    try:
        if isinstance(value, str):
            return _as_utc(datetime.fromisoformat(value.replace("Z", "+00:00")))
        if type(value) in (int, float):
            at = float(value)
            if math.isfinite(at):
                return at
    except (ValueError, OverflowError, OSError):
        pass
    raise ExportError("date must be an ISO-8601 string or a finite Unix timestamp.")


def _jsonl_row(row):
    if not isinstance(row, dict):
        raise ExportError("Expected a JSON object.")
    container = _chat_key("jsonl", str(_identifier(row.get("chat_id"), "chat_id")))
    raw_sender = _identifier(row.get("sender_id"), "sender_id")
    kind = row.get("chat_type", "")
    if "chat_type" in row and kind not in _CHAT_KINDS:
        raise ExportError("Unsupported chat_type.")
    title = _string(row, "chat_title")[:LABEL_LIMIT]
    name = _string(row, "sender_name")[:LABEL_LIMIT]
    message = Message(
        _message_id(row, "msg_id", 0), 0, name, _jsonl_timestamp(row.get("date")),
        _message_id(row, "reply_to", None), _string(row, "text"),
    )
    return container, kind, title, raw_sender, message


def _jsonl_sender_ids(senders):
    # Reserve numeric IDs across the snapshot before mapping the remaining senders.
    # MCP and the viewer require positive IDs, so hash collisions use a free positive ID.
    ids = {sender: sender for sender in senders if isinstance(sender, int) and 1 <= sender <= MAX_ID}
    used = set(ids)
    for sender in sorted(senders - ids.keys(), key=lambda value: (isinstance(value, str), value)):
        namespace = "jsonl" if isinstance(sender, str) else "jsonl-int"
        person_id = _stable_id(namespace, sender)
        while person_id in used:
            person_id = person_id % MAX_ID + 1
        used.add(person_id)
        ids[sender] = person_id
    return ids


def _jsonl(lines):
    chats = {}
    explicit_ids = defaultdict(set)
    pending = defaultdict(list)
    senders = set()
    for line_number, line in enumerate(lines, 1):
        if not line.strip():
            continue
        try:
            container, kind, title, raw_sender, message = _jsonl_row(json.loads(line))
            if container not in chats:
                chats[container] = Chat(container, "", "", 0, [])
            chat = chats[container]
            if kind and chat.kind and kind != chat.kind:
                raise ExportError("Conflicting chat types for the same chat_id.")
            if message.msg:
                if message.msg in explicit_ids[container]:
                    raise ExportError("Duplicate message id within a chat.")
                explicit_ids[container].add(message.msg)
            chat.kind = chat.kind or kind
            chat.title = chat.title or title
            pending[container].append((raw_sender, message))
            senders.add(raw_sender)
        except ExportError as failure:
            raise ExportError(f"JSONL line {line_number}: {failure}") from None
        except (ValueError, RecursionError):
            raise ExportError(f"JSONL line {line_number}: expected valid JSON.") from None

    sender_ids = _jsonl_sender_ids(senders)
    for chat in chats.values():
        chat.inferred_kind = not chat.kind
        chat.kind = chat.kind or "group"
        chat.title = chat.title or chat.container[:LABEL_LIMIT]
        messages = pending.pop(chat.container)
        occurrences = Counter()
        reserved = explicit_ids[chat.container] | {message.reply_to for _, message in messages}
        legacy_msg = 1
        for raw_sender, message in messages:
            msg = message.msg
            legacy_key = None
            if not msg:
                # Schema v1 numbered implicit messages after reserving explicit IDs.
                while legacy_msg in reserved:
                    legacy_msg += 1
                legacy_key = chat.container, legacy_msg
                legacy_msg += 1
                identity = raw_sender, message.at, message.reply_to, message.text
                msg = _generated_id("jsonl-msg", identity, occurrences)
            sender = sender_ids[raw_sender]
            name = message.name or f"User {sender}"
            chat.messages.append(replace(message, msg=msg, sender=sender, name=name,
                                         text=message.text[:EXCERPT_LIMIT], legacy_key=legacy_key))
        chat.peer = _direct_peer(chat.messages) if chat.kind == "user" else 0
    return list(chats.values())


def _direct_peer(messages):
    senders = {message.sender for message in messages}
    return min(senders) if len(senders) == 2 else 0


def _whatsapp_records(lines):
    """Separate authored messages from dated system events and their continuations."""
    records = []
    current = None
    for line_number, line in enumerate(lines, 1):
        line = line.rstrip("\n")
        probe = line.lstrip(_BIDI)
        header = _WA_HEADERS[1 if probe.startswith("[") else 0].match(probe)
        if header is None:
            if current is not None:
                current.append(line)
            continue
        current = None
        parts = _WA_AUTHOR_SEPARATOR.split(header["body"], maxsplit=1)
        if len(parts) == 2 and (author := parts[0].strip(_BIDI + " \t\u00a0\u202f")):
            body = parts[1]
            current = [body]
            records.append((line_number, header, author, current))
    return records


def _whatsapp_timestamp(header, slash_order):
    first, second = int(header["first"]), int(header["second"])
    year = int(header["year"])
    if len(header["year"]) == 2:
        # Match strptime's conventional two-digit year window.
        year += 2000 if year <= 68 else 1900
    if header["separator"] == "." or first > 12:
        day_first = True
    elif second > 12:
        day_first = False
    else:
        day_first = slash_order.get(len(header["year"]), len(header["year"]) == 4)
    day, month = (first, second) if day_first else (second, first)
    hour = int(header["hour"])
    if header["meridiem"]:
        if not 1 <= hour <= 12:
            raise ValueError("Invalid 12-hour clock.")
        hour = hour % 12 + (12 if header["meridiem"].upper() == "PM" else 0)
    return _as_utc(datetime(year, month, day, hour, int(header["minute"]), int(header["seconds"] or 0)))


def _whatsapp(lines, title):
    records = _whatsapp_records(lines)
    if not records:
        return []
    hints = defaultdict(set)
    for _, header, _, _ in records:
        if header["separator"] == "/":
            first, second = int(header["first"]), int(header["second"])
            if (first > 12) != (second > 12):
                hints[len(header["year"])].add(first > 12)
    slash_order = {width: next(iter(orders)) for width, orders in hints.items() if len(orders) == 1}
    slug = re.sub(r"[\W_]+", "-", unicodedata.normalize("NFKC", title).casefold()).strip("-") or "chat"
    container = _chat_key("wa", slug)
    messages = []
    occurrences = Counter()
    for ordinal, (line_number, header, author, body_lines) in enumerate(records, 1):
        try:
            at = _whatsapp_timestamp(header, slash_order)
        except (ValueError, OverflowError, OSError):
            raise ExportError(f"WhatsApp line {line_number}: invalid timestamp.") from None
        text = "\n".join(
            line for line in body_lines if not _WA_MEDIA.fullmatch(line.strip(_WA_MEDIA_WRAPPERS))
        ).strip()
        msg = _generated_id("wa-msg", (author, at, text), occurrences)
        messages.append(Message(msg, _stable_id("wa", author), author[:LABEL_LIMIT],
                                at, None, text[:EXCERPT_LIMIT], legacy_key=(container, ordinal)))
    peer = _direct_peer(messages)
    return [Chat(container, "user" if peer else "group", title.strip()[:LABEL_LIMIT] or slug,
                 peer, messages)]


def _decode_bytes(raw, charset):
    try:
        return raw.decode(charset or "utf-8", errors="replace")
    except (LookupError, UnicodeError):
        return raw.decode("utf-8", errors="replace")


def _mail_header(value):
    try:
        parts = decode_header(value)
    except HeaderParseError:
        return str(value)
    return "".join(_decode_bytes(part, charset) if isinstance(part, bytes) else part
                   for part, charset in parts)


def _mail_address(value):
    if not value:
        return None
    try:
        address = Address(addr_spec=value)
    except (HeaderParseError, ValueError):
        return None
    if address.username and address.domain:
        return address
    return None


def _mail_recipients(mail, fields):
    recipients = getaddresses([str(value) for field in fields for value in mail.get_all(field, [])])
    return {address.addr_spec.lower() for _, raw in recipients if (address := _mail_address(raw)) is not None}


def _mail_ids(value):
    """Find Message-IDs, ignoring commented and escaped header text."""
    ids = []
    depth = 0
    for token in _MAIL_ID_TOKENS.finditer(str(value)):
        if token[0] == "(":
            depth += 1
        elif token[0] == ")" and depth:
            depth -= 1
        elif token[1] and not depth:
            ids.append(token[1])
    return tuple(ids)


def _mail_excerpt(mail):
    pending = [mail]
    while pending:
        part = pending.pop()
        if part.get_content_disposition() == "attachment" or part.get_filename() is not None:
            continue
        if part.get_content_maintype() == "multipart" and part.is_multipart():
            pending.extend(reversed(part.get_payload()))
        elif part.get_content_type() == "text/plain":
            payload = part.get_payload(decode=True)
            if payload and (text := _decode_bytes(payload, part.get_content_charset()).strip()):
                return text[:EXCERPT_LIMIT]
    return ""


def _mail_record(mail):
    try:
        raw_name, raw_address = parseaddr(str(mail.get("From", "")))
        address = _mail_address(raw_address)
        if address is None:
            return None
        at = _as_utc(parsedate_to_datetime(str(mail.get("Date", ""))))
    except (ValueError, TypeError, OverflowError, OSError):
        return None

    sender = address.addr_spec.lower()
    name = " ".join(_mail_header(raw_name).split()) or address.username.lower()
    participants = {sender} | _mail_recipients(mail, ("To", "Cc"))
    subject = " ".join(_mail_header(mail.get("Subject", "")).split())
    subject = _MAIL_SUBJECT_PREFIXES.sub("", subject).strip()
    message_id = next(iter(_mail_ids(mail.get("Message-ID", ""))), None)
    return _Mail(
        Message(0, _stable_id("mbox", sender), name[:LABEL_LIMIT], at, None, _mail_excerpt(mail)),
        message_id,
        _mail_ids(mail.get("References", "")),
        _mail_ids(mail.get("In-Reply-To", "")),
        subject,
        frozenset(participants),
        frozenset(_mail_recipients(mail, ("Bcc",))),
        any(str(value).strip() for value in mail.get_all("Cc", [])),
        "" if message_id else hashlib.sha256(mail.as_bytes()).hexdigest(),
    )


def _mail_thread_root(key, parents, resolved):
    path = {}
    while key in parents and key not in resolved and key not in path:
        path[key] = len(path)
        key = parents[key]
    if key in path:
        # A broken archive can contain circular reply headers.
        start = path[key]
        key = min(item for item, index in path.items() if index >= start)
    root = resolved.get(key, key)
    resolved.update(dict.fromkeys(path, root))
    return root


def _mail_threads(records, *, legacy=False):
    parents = {}
    referenced = set()
    for record in records:
        if record.ancestor is not None:
            referenced.add(record.ancestor)
            if record.message_id is not None:
                parents.setdefault(record.message_id, record.ancestor)
    for record in records:
        if record.references:
            root, *later = record.references
            for other in (*later, *record.replies):
                if other != root:
                    parents.setdefault(other, root)
    resolved = {}
    threads = defaultdict(list)
    threaded = referenced | parents.keys()
    for record in records:
        key = record.message_id
        if key is None or (legacy and key not in threaded):
            key = record.ancestor
        if key is not None:
            identity = ("thread", _mail_thread_root(key, parents, resolved))
        else:
            participants = sorted(record.participants)
            subject = unicodedata.normalize("NFKC", record.subject).casefold()
            identity = ("subject", subject, *participants) if subject else ("participants", *participants)
        threads[identity].append(record)
    return threads


def _mail_chat_key(identity):
    # Keep raw mail addresses and Message-IDs out of the public chat key.
    slug = hashlib.sha256(json.dumps(identity).encode("ascii")).hexdigest()
    return f"mbox:{slug}"


def _read_mbox(path):
    with closing(mailbox.mbox(path, create=False)) as archive:
        records = [record for mail in archive if (record := _mail_record(mail)) is not None]
    legacy_keys = {}
    for identity, thread in _mail_threads(records, legacy=True).items():
        container = _mail_chat_key(identity)
        legacy_keys.update((id(record), (container, msg)) for msg, record in enumerate(thread, 1))
    chats = []
    for identity, thread in _mail_threads(records).items():
        messages = []
        occurrences = Counter()
        seen = set()
        thread_ids = {record.message_id for record in thread}
        for record in thread:
            msg = (_synthetic_message_id("mbox-id", record.message_id) if record.message_id
                   else _generated_id("mbox-msg", record.fingerprint, occurrences))
            if msg in seen:
                continue
            seen.add(msg)
            replies = [key for key in record.replies if key != record.message_id]
            parent_id = next((key for key in replies if key in thread_ids), next(iter(replies), None))
            parent = _synthetic_message_id("mbox-id", parent_id) if parent_id else None
            messages.append(replace(record.message, msg=msg, reply_to=parent, legacy_key=legacy_keys[id(record)]))
        participants = {address for record in thread for address in record.participants | record.blind_recipients}
        one_to_one = len(participants) == 2 and not any(record.copied for record in thread)
        peer = _direct_peer(messages) if one_to_one else 0
        title = next((record.subject for record in thread if record.subject), "Email thread")
        chats.append(Chat(_mail_chat_key(identity), "user" if one_to_one else "group", title[:LABEL_LIMIT],
                          peer, messages))
    return chats
