"""Extract people and message metadata from a Telegram Desktop JSON export."""

from collections import Counter
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import datetime, timezone
from itertools import chain
import json
from pathlib import Path
import re
from tempfile import SpooledTemporaryFile

from .people_store import MAX_ID

KINDS = {
    "personal_chat": "user",
    "private_group": "group",
    "private_supergroup": "supergroup",
    "public_supergroup": "supergroup",
}
SKIPPED_KINDS = {
    "bot_chat", "channel", "private_channel", "public_channel",
    "replies", "saved_messages", "verification_codes",
}
CHANNEL_BASE = 10 ** 12
EXCERPT_LIMIT = 280
LABEL_LIMIT = 120
_CHUNK_SIZE = 64 * 1024
_NONSPACE = re.compile(r"[^ \t\r\n]")
_STRING_SPECIAL = re.compile(r'["\\]')
_VALUE_END = re.compile(r'[ \t\r\n,\]}]')
_SHAPE_ERROR = "Expected chats.list or a single chat with a messages list."
_DECODER = json.JSONDecoder()


class ExportError(ValueError):
    """The input does not match the supported Telegram Desktop JSON shape."""


@dataclass(frozen=True)
class Message:
    msg: int
    sender: int
    name: str
    at: float
    reply_to: int | None
    text: str
    edited_at: float | None = None
    legacy_key: tuple[str, int] | None = None


@dataclass
class Chat:
    container: str
    kind: str
    title: str
    peer: int
    messages: Iterable[Message]
    inferred_kind: bool = False


class _JSONStream:
    """Read JSON values and selectively walk large arrays and objects."""

    def __init__(self, source):
        self.source = source
        self.buffer = ""
        self.pos = 0

    def _read(self):
        self.buffer = self.source.read(_CHUNK_SIZE)
        self.pos = 0
        return bool(self.buffer)

    def peek(self):
        while True:
            match = _NONSPACE.search(self.buffer, self.pos)
            if match:
                self.pos = match.start()
                return match[0]
            if not self._read():
                return ""

    def take(self, char):
        if self.peek() == char:
            self.pos += 1
            return True
        return False

    def expect(self, char):
        if not self.take(char):
            raise ValueError("Unexpected JSON token.")

    def _entries(self, opening, closing):
        self.expect(opening)
        if not self.take(closing):
            yield
            while not self.take(closing):
                self.expect(",")
                yield

    def fields(self):
        for _ in self._entries("{", "}"):
            if self.peek() != '"':
                raise ValueError("Expected a JSON property.")
            key = self._scalar()
            self.expect(":")
            yield key

    def items(self, *, keep=True):
        for _ in self._entries("[", "]"):
            yield self.value(keep=keep)

    def _scalar(self):
        start = self.pos
        parts = []
        if self.buffer[start:start + 1] == '"':
            self.pos += 1
            while True:
                match = _STRING_SPECIAL.search(self.buffer, self.pos)
                if match is None:
                    parts.append(self.buffer[start:])
                    if not self._read():
                        raise ValueError("Unterminated JSON string.")
                    start = 0
                    continue
                self.pos = match.end()
                if match[0] == '"':
                    break
                if self.pos == len(self.buffer):
                    parts.append(self.buffer[start:])
                    if not self._read():
                        raise ValueError("Unterminated JSON escape.")
                    start = 0
                self.pos += 1
        else:
            while (match := _VALUE_END.search(self.buffer, self.pos)) is None:
                parts.append(self.buffer[start:])
                start = 0
                if not self._read():
                    break
            self.pos = match.start() if match else 0
        parts.append(self.buffer[start:self.pos])
        return json.loads("".join(parts))

    def value(self, *, keep=True):
        char = self.peek()
        if keep and char in ("{", "["):
            # Most records fit in the current chunk and can use the stdlib's fast decoder.
            try:
                value, self.pos = _DECODER.raw_decode(self.buffer, self.pos)
            except json.JSONDecodeError:
                pass
            else:
                return value
        if char == "{":
            if keep:
                return {key: self.value() for key in self.fields()}
            for _ in self.fields():
                self.value(keep=False)
        elif char == "[":
            if keep:
                return list(self.items())
            for _ in self.items(keep=False):
                pass
        elif char:
            value = self._scalar()
            if keep:
                return value
        else:
            raise ValueError("Expected a JSON value.")


def _read_file(path, reader):
    try:
        with Path(path).open(encoding="utf-8-sig", newline="") as source:
            stream = _JSONStream(source)
            yield from reader(stream)
            if stream.peek():
                raise ValueError("Unexpected content after the JSON document.")
    except ExportError:
        raise
    except OSError as failure:
        raise ExportError(f"Cannot read export ({type(failure).__name__}).") from None
    except (UnicodeDecodeError, ValueError, RecursionError):
        raise ExportError("The export must be valid UTF-8 JSON.") from None


def load(path):
    """Load a raw export as a dictionary for callers that need the original data."""
    data, = _read_file(path, lambda stream: (stream.value(),))
    chat_objects(data)
    return data


def chat_objects(data):
    if isinstance(data, dict):
        chats = data.get("chats")
        if isinstance(chats, dict) and isinstance(chats.get("list"), list):
            if all(isinstance(chat, dict) for chat in chats["list"]):
                return chats["list"]
        if "type" in data and isinstance(data.get("messages"), list):
            return [data]
    raise ExportError(_SHAPE_ERROR)


def peer_id(raw_id, kind):
    """Convert bare ids into marked peers, keeping already marked ids."""
    if raw_id < 0:
        return raw_id
    if kind == "supergroup":
        return -(CHANNEL_BASE + raw_id)
    if kind == "group":
        return -raw_id
    return raw_id


def user_ref(value):
    """Read a typed user ref. Chat and channel refs are excluded."""
    if isinstance(value, str) and value.startswith("user"):
        digits = value[4:]
        if digits.isascii() and digits.isdigit() and len(digits) <= 19:
            uid = int(digits)
            if 0 < uid <= MAX_ID:
                return uid
    return None


def text_of(value):
    if isinstance(value, str):
        return value
    if isinstance(value, list):
        pieces = (part.get("text") if isinstance(part, dict) else part for part in value)
        return "".join(piece for piece in pieces if isinstance(piece, str))
    return ""


def _excerpt(item):
    text = text_of(item.get("text")).strip()
    entities = item.get("text_entities")
    if not text and isinstance(entities, list):
        text = "".join(
            piece for part in entities
            if isinstance(part, dict) and isinstance(piece := part.get("text"), str)
        ).strip()
    return text[:EXCERPT_LIMIT]


def _stamp(message, key):
    unix = message.get(key + "_unixtime")
    if type(unix) in (str, int):
        text = str(unix)
        if len(text) <= 12 and text.isascii() and text.isdigit():
            return float(text)
    value = message.get(key)
    if isinstance(value, str):
        try:
            stamp = datetime.fromisoformat(value.replace("Z", "+00:00"))
            if stamp.tzinfo is None:
                stamp = stamp.replace(tzinfo=timezone.utc)
            return stamp.timestamp()
        except (ValueError, OverflowError, OSError):
            return None
    return None


def _label(value, fallback):
    return value.strip()[:LABEL_LIMIT] if isinstance(value, str) and value.strip() else fallback


def _messages(items, *, check_duplicates=True):
    seen = set() if check_duplicates else None
    for item in items:
        if not isinstance(item, dict):
            raise ExportError("Expected message objects inside a supported chat.")
        if (item.get("type") != "message" or item.get("deleted") is True
                or "forwarded_from" in item or "via_bot" in item):
            continue
        sender = user_ref(item.get("from_id"))
        if sender is None:
            continue
        msg, at = item.get("id"), _stamp(item, "date")
        if type(msg) is not int or not 1 <= msg <= MAX_ID or at is None:
            raise ExportError("An authored message has an invalid id or timestamp.")
        if seen is not None:
            if msg in seen:
                raise ExportError("Duplicate message id within a chat.")
            seen.add(msg)
        reply = item.get("reply_to_message_id")
        if type(reply) is not int or not 1 <= reply <= MAX_ID:
            reply = None
        name = _label(item.get("from"), f"User {sender}")
        # Telegram exports the current text and keeps the original sent date for edits.
        yield Message(msg, sender, name, at, reply, _excerpt(item), _stamp(item, "edited"))


def skipped_chat_summary(skipped):
    return ", ".join(f"{kind}={count}" for kind, count in sorted(skipped.items()))


def _chat_header(chat, has_messages, seen, skipped):
    chat_type = chat.get("type")
    kind = KINDS.get(chat_type) if isinstance(chat_type, str) else None
    if kind is None:
        # Report only fixed labels, since the archive can contain arbitrary strings.
        label = chat_type if isinstance(chat_type, str) and chat_type in SKIPPED_KINDS else "other"
        skipped[label] += 1
        return None
    raw_id = chat.get("id")
    if type(raw_id) is not int or not 0 < abs(raw_id) <= MAX_ID or not has_messages:
        raise ExportError("A supported chat has an invalid id or messages list.")
    peer = peer_id(raw_id, kind)
    if kind == "user" and peer < 0:
        raise ExportError("A personal chat must identify a Telegram user.")
    container = f"tg:{peer}"
    if container in seen:
        raise ExportError("Duplicate chat id in the export.")
    seen.add(container)
    return container, kind, _label(chat.get("name"), container), peer


def _empty_export(skipped):
    note = f" Skipped chat types: {skipped_chat_summary(skipped)}." if skipped else ""
    return ExportError("No supported chat contains attributable messages." + note)


def parse(data, *, skipped=None):
    """Return supported chats from an in-memory export."""
    if skipped is None:
        skipped = Counter()
    seen = set()
    parsed = []
    for chat in chat_objects(data):
        items = chat.get("messages")
        header = _chat_header(chat, isinstance(items, list), seen, skipped)
        if header is not None and (messages := list(_messages(items))):
            parsed.append(Chat(*header, messages))
    if not parsed:
        raise _empty_export(skipped)
    return parsed


def _stream_object(stream, seen, skipped, check_duplicates, *, root=False):
    if stream.peek() != "{":
        raise ExportError(_SHAPE_ERROR)
    metadata = {}
    structured = set()
    has_messages = has_list = False
    # A JSON object's messages may precede its id or type. Spool one chat,
    # including a single-chat export, without retaining its array in memory.
    with SpooledTemporaryFile(max_size=_CHUNK_SIZE, mode="w+t", encoding="utf-8") as spool:
        for key in stream.fields():
            if key == "messages" or (root and key == "chats"):
                if key in structured:
                    raise ExportError("Duplicate Telegram export property.")
                structured.add(key)
            if key == "messages" and stream.peek() == "[":
                has_messages = True
                for item in stream.items():
                    spool.write(json.dumps(item) + "\n")
            elif root and key == "chats" and stream.peek() == "{":
                list_seen = False
                for field in stream.fields():
                    if field == "list":
                        if list_seen:
                            raise ExportError("Duplicate Telegram export property.")
                        list_seen = True
                        if stream.peek() == "[":
                            has_list = True
                            for _ in stream._entries("[", "]"):
                                yield from _stream_object(stream, seen, skipped, check_duplicates)
                            continue
                    stream.value(keep=False)
            else:
                keep = key in ("id", "type", "name") and stream.peek() not in ("{", "[")
                value = stream.value(keep=keep)
                if key in ("id", "type", "name"):
                    metadata[key] = value
        if root and has_list:
            return
        if root and not (has_messages and "type" in metadata):
            raise ExportError(_SHAPE_ERROR)
        header = _chat_header(metadata, has_messages, seen, skipped)
        if header is not None:
            spool.seek(0)
            messages = _messages(map(json.loads, spool), check_duplicates=check_duplicates)
            first = next(messages, None)
            if first is not None:
                yield Chat(*header, chain((first,), messages))


def iter_chats(path, *, skipped=None, check_duplicates=True):
    """Yield Telegram chats. Consume each message iterator before advancing."""
    skipped = Counter() if skipped is None else skipped
    chats = _read_file(path, lambda stream: _stream_object(stream, set(), skipped, check_duplicates, root=True))
    found = False
    for chat in chats:
        found = True
        yield chat
    if not found:
        raise _empty_export(skipped)
