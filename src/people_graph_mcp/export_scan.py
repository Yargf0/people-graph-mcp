"""Build a local people graph from chat exports."""

import argparse
from collections import Counter
from contextlib import closing, contextmanager
import errno
import json
import os
from pathlib import Path
import sqlite3
import sys
from tempfile import TemporaryDirectory

from . import __version__
from .closeness import decay
from .importers import FORMATS, detect_format, load_chats
from .people_store import StoreError, import_transaction, tx
from .telegram_export import ExportError, parse, skipped_chat_summary


_FORMAT_LABELS = {"telegram": "Telegram JSON", "jsonl": "JSONL", "whatsapp": "WhatsApp text", "mbox": "mbox"}


@contextmanager
def _stage_export(chats):
    """Validate the entire source and spool the normalized rows to disk."""
    with TemporaryDirectory(prefix="people-graph-import-") as directory:
        path = Path(directory) / "incoming.sqlite"
        with closing(sqlite3.connect(path)) as conn, conn:
            conn.executescript("""
                CREATE TABLE chats (container TEXT PRIMARY KEY, kind TEXT, title TEXT);
                CREATE TABLE messages (
                    peer TEXT, msg INTEGER, at REAL, sender INTEGER, reply_to INTEGER,
                    name TEXT, norm TEXT, text TEXT, edited_at REAL,
                    legacy_peer TEXT, legacy_msg INTEGER,
                    PRIMARY KEY (peer, msg)
                ) WITHOUT ROWID;
            """)
            for chat in chats:
                kind = None if chat.inferred_kind else chat.kind
                conn.execute("INSERT INTO chats VALUES (?, ?, ?)", (chat.container, kind, chat.title))
                try:
                    conn.executemany("INSERT INTO messages VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)", (
                        (chat.container, m.msg, m.at, m.sender, m.reply_to,
                         m.name, m.name.casefold(), m.text, m.edited_at, *(m.legacy_key or (None, None)))
                        for m in chat.messages
                    ))
                except sqlite3.IntegrityError as error:
                    if str(error) == "UNIQUE constraint failed: messages.peer, messages.msg":
                        raise ExportError("Duplicate message id within a chat.") from None
                    raise
            people, messages = conn.execute("SELECT COUNT(DISTINCT sender), COUNT(*) FROM messages").fetchone()
            chat_count = conn.execute("SELECT COUNT(*) FROM chats").fetchone()[0]
        yield path, {"people": people, "chats": chat_count, "messages": messages}


def import_export(conn, data, *, replace=False):
    """Atomically import an in-memory Telegram export into the graph."""
    with _stage_export(parse(data)) as (staged, counts):
        conn.execute("ATTACH DATABASE ? AS incoming", (str(staged),))
        try:
            with tx(conn):
                _merge_export(conn, replace=replace)
        finally:
            conn.execute("DETACH DATABASE incoming")
    return counts


def _merge_export(conn, *, replace):
    """Merge a validated export within the destination transaction."""
    if replace:
        conn.execute("DELETE FROM chats")
        conn.execute("DELETE FROM persons")
    conn.execute("""
        INSERT INTO chats
        SELECT container, COALESCE(kind, 'group'), title FROM incoming.chats WHERE true
        ON CONFLICT(container) DO UPDATE SET
            kind = CASE WHEN (SELECT kind FROM incoming.chats WHERE container = excluded.container) IS NULL
                            THEN chats.kind
                        WHEN excluded.container GLOB 'mbox:*'
                             AND (chats.kind = 'group' OR excluded.kind = 'group') THEN 'group'
                        ELSE excluded.kind END,
            title = excluded.title
    """)
    if conn.execute("SELECT 1 FROM legacy_names LIMIT 1").fetchone():
        _rekey_legacy_messages(conn)
    # Keep the newer Telegram revision. An archive without an edit timestamp
    # can update another unversioned observation at the same send time.
    conn.execute("""
        CREATE TEMP TABLE accepted_import AS
        SELECT i.peer, i.msg, i.at, i.sender, i.reply_to, i.name, i.text, i.edited_at,
               CASE WHEN old.msg IS NULL OR o.name IS NOT NULL THEN i.name END AS alias,
               CASE WHEN old.msg IS NULL OR o.norm IS NOT NULL THEN i.norm END AS alias_norm
        FROM incoming.messages AS i
        LEFT JOIN msg_meta AS old ON old.peer = i.peer AND old.msg = i.msg
        LEFT JOIN message_observations AS o ON o.peer = i.peer AND o.msg = i.msg
        LEFT JOIN facts AS f ON f.peer = i.peer AND f.msg = i.msg
        WHERE old.msg IS NULL OR (
            (o.edited_at IS NULL OR i.edited_at >= o.edited_at)
            AND COALESCE(i.edited_at, i.at) >= COALESCE(o.edited_at, old.at)
            AND (i.at IS NOT old.at OR i.sender IS NOT old.sender OR i.reply_to IS NOT old.reply_to
                 OR i.edited_at IS NOT o.edited_at OR i.text IS NOT COALESCE(f.value, '')
                 OR (o.name IS NOT NULL AND i.name IS NOT o.name))
        )
    """)
    conn.execute("CREATE UNIQUE INDEX temp.accepted_import_key ON accepted_import(peer, msg)")
    conn.execute("""
        INSERT INTO persons (id, display_name, first_seen, last_seen)
        SELECT sender, MIN(name), MIN(at), MAX(at) FROM accepted_import GROUP BY sender
        ON CONFLICT(id) DO NOTHING
    """)
    removed = conn.execute("""
        DELETE FROM facts WHERE EXISTS (
            SELECT 1 FROM accepted_import AS i
            WHERE i.peer = facts.peer AND i.msg = facts.msg AND (i.text = '' OR i.sender <> facts.subject_id)
        )
    """).rowcount
    conn.execute("""
        INSERT INTO msg_meta (peer, msg, at, sender, reply_to)
        SELECT peer, msg, at, sender, reply_to FROM accepted_import WHERE true
        ON CONFLICT(peer, msg) DO UPDATE SET at = excluded.at, sender = excluded.sender,
                                          reply_to = excluded.reply_to
    """)
    conn.execute("""
        INSERT INTO message_observations (peer, msg, name, norm, edited_at)
        SELECT peer, msg, alias, alias_norm, edited_at FROM accepted_import WHERE true
        ON CONFLICT(peer, msg) DO UPDATE SET name = excluded.name, norm = excluded.norm,
                                          edited_at = excluded.edited_at
    """)
    changed = conn.execute("""
        INSERT INTO facts (subject_id, peer, msg, kind, value, observed_at)
        SELECT sender, peer, msg, 'message_excerpt', text, at FROM accepted_import WHERE text <> ''
        ON CONFLICT(peer, msg, kind) DO UPDATE SET value = excluded.value, observed_at = excluded.observed_at
        WHERE facts.value IS NOT excluded.value OR facts.observed_at IS NOT excluded.observed_at
    """).rowcount
    conn.execute("DROP TABLE accepted_import")
    _refresh_people(conn)
    _refresh_relations(conn)
    if replace or removed or changed:
        conn.execute("INSERT INTO facts_fts(facts_fts) VALUES ('rebuild')")


def _rekey_legacy_messages(conn):
    """Recognize positional IDs from v1 when a source can verify their payload."""
    conn.execute("""
        CREATE TEMP TABLE legacy_import_keys AS
        WITH matches AS (
            SELECT m.peer AS old_peer, m.msg AS old_msg, i.peer, i.msg, i.at, i.sender, i.reply_to,
                   i.legacy_msg = m.msg AS same_position,
                   COUNT(*) OVER (PARTITION BY m.peer, m.msg) AS new_matches,
                   COUNT(*) OVER (PARTITION BY i.peer, i.msg) AS old_matches
            FROM incoming.messages AS i
            JOIN msg_meta AS m ON m.peer = i.legacy_peer AND m.sender = i.sender AND m.at = i.at
            LEFT JOIN facts AS f ON f.peer = m.peer AND f.msg = m.msg
            WHERE m.msg > 0 AND COALESCE(f.value, '') = i.text
              AND (i.peer NOT GLOB 'jsonl*:*' OR i.reply_to IS m.reply_to)
              AND NOT EXISTS (SELECT 1 FROM incoming.messages WHERE peer = m.peer AND msg = m.msg)
              AND NOT EXISTS (SELECT 1 FROM message_observations WHERE peer = m.peer AND msg = m.msg)
              AND NOT EXISTS (SELECT 1 FROM msg_meta WHERE peer = i.peer AND msg = i.msg)
        )
        SELECT old_peer, old_msg, peer, msg, at, sender, reply_to FROM matches
        WHERE same_position OR (new_matches = 1 AND old_matches = 1)
    """)
    conn.execute("CREATE UNIQUE INDEX temp.legacy_import_old_key ON legacy_import_keys(old_peer, old_msg)")
    conn.execute("""
        INSERT INTO msg_meta (peer, msg, at, sender, reply_to)
        SELECT peer, msg, at, sender, reply_to FROM legacy_import_keys
    """)
    conn.execute("""
        UPDATE facts SET (peer, msg) = (
            SELECT peer, msg FROM legacy_import_keys WHERE old_peer = facts.peer AND old_msg = facts.msg
        )
        WHERE (peer, msg) IN (SELECT old_peer, old_msg FROM legacy_import_keys)
    """)
    conn.execute("""
        UPDATE msg_meta SET reply_to = (
            SELECT msg FROM legacy_import_keys WHERE old_peer = msg_meta.peer AND old_msg = msg_meta.reply_to
        )
        WHERE msg > 0 AND peer GLOB 'mbox:*' AND (peer, reply_to) IN (
            SELECT old_peer, old_msg FROM legacy_import_keys WHERE old_peer = peer
        )
    """)
    conn.execute("DELETE FROM msg_meta WHERE (peer, msg) IN (SELECT old_peer, old_msg FROM legacy_import_keys)")
    conn.execute("""
        DELETE FROM chats WHERE container IN (SELECT old_peer FROM legacy_import_keys)
          AND NOT EXISTS (SELECT 1 FROM msg_meta WHERE peer = chats.container)
    """)
    conn.execute("DROP TABLE legacy_import_keys")


def _refresh_people(conn):
    conn.execute("DELETE FROM persons WHERE id NOT IN (SELECT sender FROM msg_meta)")
    conn.execute("DELETE FROM membership")
    conn.execute("""
        INSERT INTO membership (person_id, container, first_at, last_at, messages)
        SELECT sender, peer, MIN(at), MAX(at), COUNT(*) FROM msg_meta GROUP BY sender, peer
    """)
    conn.execute("DELETE FROM names")
    conn.execute("""
        WITH aliases AS (
            SELECT m.sender AS person_id, o.name, o.norm, m.at AS first_seen, m.at AS last_seen, 1 AS n
            FROM message_observations AS o JOIN msg_meta AS m USING (peer, msg) WHERE o.name IS NOT NULL
            UNION ALL
            SELECT person_id, name, norm, first_seen, last_seen, n FROM legacy_names
        )
        INSERT INTO names (person_id, name, norm, first_seen, last_seen, n)
        SELECT person_id, MIN(name), norm, MIN(first_seen), MAX(last_seen), SUM(n)
        FROM aliases GROUP BY person_id, norm
    """)
    conn.execute("""
        WITH labels AS (
            SELECT m.sender AS person_id, o.name, m.at
            FROM message_observations AS o JOIN msg_meta AS m USING (peer, msg) WHERE o.name IS NOT NULL
            UNION ALL
            SELECT person_id, display_name, last_seen FROM legacy_names WHERE display_name IS NOT NULL
        ),
        latest AS (
            SELECT person_id, name,
                   ROW_NUMBER() OVER (PARTITION BY person_id ORDER BY at DESC, name) AS rank
            FROM labels
        ),
        activity AS (
            SELECT person_id, MIN(first_at) AS first_seen, MAX(last_at) AS last_seen
            FROM membership GROUP BY person_id
        )
        UPDATE persons
        SET (display_name, first_seen, last_seen) = (
            SELECT COALESCE(latest.name, persons.display_name), activity.first_seen, activity.last_seen
            FROM activity LEFT JOIN latest ON latest.person_id = activity.person_id AND latest.rank = 1
            WHERE persons.id = activity.person_id
        )
    """)


def _refresh_relations(conn):
    max_at = conn.execute("SELECT MAX(at) FROM msg_meta").fetchone()[0]
    conn.create_function("pg_decay", 1, lambda at: decay(at, max_at), deterministic=True)
    conn.execute("""
        UPDATE chats SET kind = CASE WHEN (
            SELECT COUNT(DISTINCT sender) FROM msg_meta WHERE peer = chats.container
        ) = 2 THEN 'user' ELSE 'group' END
        WHERE container GLOB 'wa:*' OR container GLOB 'wa-long:*'
    """)
    conn.execute("""
        UPDATE chats SET kind = 'group'
        WHERE container GLOB 'mbox:*' AND kind = 'user' AND (
            SELECT COUNT(DISTINCT sender) FROM msg_meta WHERE peer = chats.container
        ) > 2
    """)
    conn.execute("DELETE FROM relations")
    conn.execute("""
        WITH direct_pairs AS (
            SELECT m.peer, MIN(m.sender) AS source, MAX(m.sender) AS target
            FROM msg_meta AS m JOIN chats AS c ON c.container = m.peer
            WHERE c.kind = 'user'
            GROUP BY m.peer
            HAVING COUNT(DISTINCT m.sender) = 2
                AND (m.peer NOT GLOB 'tg:*' OR MAX(('tg:' || m.sender) = m.peer))
        )
        INSERT INTO relations (source, target, container, kind, interactions, score, last_at)
        SELECT p.source, p.target, m.peer, 'direct', COUNT(*), SUM(pg_decay(m.at)), MAX(m.at)
        FROM direct_pairs AS p JOIN msg_meta AS m ON m.peer = p.peer
        GROUP BY m.peer
        UNION ALL
        SELECT MIN(m.sender, parent.sender), MAX(m.sender, parent.sender), m.peer, 'reply',
               COUNT(*), SUM(pg_decay(m.at)), MAX(m.at)
        FROM msg_meta AS m JOIN chats AS c ON c.container = m.peer
        JOIN msg_meta AS parent ON parent.peer = m.peer AND parent.msg = m.reply_to
        WHERE c.kind <> 'user' AND m.sender <> parent.sender
        GROUP BY 1, 2, 3
    """)


def _merge_database(database, staged, *, replace):
    with import_transaction(database) as conn:
        conn.execute("ATTACH DATABASE ? AS incoming", (str(staged),))
        _merge_export(conn, replace=replace)


def _write_database(database, staged, *, replace=False):
    database.parent.mkdir(parents=True, exist_ok=True)
    if not database.exists():
        # A first import becomes visible only after a successful transaction.
        with TemporaryDirectory(prefix=".people-graph-", dir=database.parent) as directory:
            snapshot = Path(directory) / "snapshot.sqlite"
            _merge_database(snapshot, staged, replace=replace)
            try:
                _publish_database(snapshot, database, staged, replace=replace)
            except FileExistsError:
                pass
            else:
                return
    _merge_database(database, staged, replace=replace)


def _publish_database(snapshot, database, staged, *, replace):
    if os.name == "nt":
        snapshot.rename(database)
        return
    try:
        os.link(snapshot, database)
        return
    except OSError as error:
        if error.errno not in (errno.EPERM, errno.ENOTSUP, errno.EOPNOTSUPP):
            raise

    # Exclusive creation reserves the name atomically, even without hard links.
    reservation = database.open("xb")
    try:
        reservation.close()
        _merge_database(database, staged, replace=replace)
    except BaseException:
        try:
            if database.stat().st_size == 0:
                database.unlink(missing_ok=True)
        except FileNotFoundError:
            pass
        raise


def _same_file(export, database):
    if export == database:
        return True
    try:
        return database.samefile(export)
    except FileNotFoundError:
        return False


def main(argv=None):
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("--version", action="version", version=__version__)
    cli.add_argument("--quiet", action="store_true", help="Suppress progress and warnings")
    cli.add_argument("export", help="Telegram Desktop JSON, JSONL, WhatsApp text or mbox export")
    cli.add_argument("--db", required=True, help="Local SQLite database path")
    cli.add_argument("--format", choices=FORMATS, default="auto", help="Input format (default: auto)")
    cli.add_argument("--chat-title", help="Title for a single WhatsApp export")
    cli.add_argument("--replace", action="store_true", help="Replace the existing graph with this export")
    args = cli.parse_args(argv)
    try:
        source = Path(args.export)
        export = source.resolve()
        database = Path(args.db).resolve()
        if any(_same_file(export, Path(f"{database}{suffix}"))
               for suffix in ("", "-journal", "-wal", "-shm")):
            raise ExportError("The export and database must be different files. "
                              "The export cannot be a SQLite sidecar.")
        fmt = detect_format(source) if args.format == "auto" else args.format
        if not args.quiet:
            print(f"Reading {_FORMAT_LABELS[fmt]}.", file=sys.stderr)
        skipped = Counter()
        title = (args.chat_title or "").strip() or source.stem
        chats = load_chats(export, fmt=fmt, chat_title=title, skipped=skipped, stream=True)
        with _stage_export(chats) as (staged, counts):
            if not args.quiet:
                if skipped:
                    print(f"Warning: skipped chat types: {skipped_chat_summary(skipped)}.", file=sys.stderr)
                print(f"Parsed {counts['chats']} chats and {counts['messages']} messages. Writing SQLite.",
                      file=sys.stderr)
            _write_database(database, staged, replace=args.replace)
    except (ExportError, StoreError) as failure:
        cli.exit(1, f"{failure}\n")
    except (sqlite3.Error, OSError, UnicodeError, RuntimeError):
        cli.exit(1, "Could not import into the standalone database. Check write access, FTS5 and UTF-8.\n")
    if not args.quiet:
        print(f"Imported {counts['people']} people, {counts['chats']} chats and "
              f"{counts['messages']} messages.", file=sys.stderr)
    print(json.dumps(counts))


if __name__ == "__main__":
    main()
