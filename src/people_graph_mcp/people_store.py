"""Standalone subset of the people store schema and transaction boundary."""

from contextlib import closing, contextmanager
from pathlib import Path
import sqlite3

SCHEMA_VERSION = 2
APPLICATION_ID = 0x54475047
MAX_ID = (1 << 63) - 1

DDL = """
CREATE TABLE persons (
    id INTEGER PRIMARY KEY,
    display_name TEXT NOT NULL,
    first_seen REAL NOT NULL,
    last_seen REAL NOT NULL
);
CREATE TABLE names (
    person_id INTEGER NOT NULL REFERENCES persons(id) ON DELETE CASCADE,
    name TEXT NOT NULL,
    norm TEXT NOT NULL,
    first_seen REAL NOT NULL,
    last_seen REAL NOT NULL,
    n INTEGER NOT NULL,
    PRIMARY KEY (person_id, norm)
);
CREATE TABLE chats (
    container TEXT PRIMARY KEY,
    kind TEXT NOT NULL CHECK (kind IN ('user', 'group', 'supergroup')),
    title TEXT NOT NULL
);
CREATE TABLE msg_meta (
    peer TEXT NOT NULL REFERENCES chats(container) ON DELETE CASCADE,
    msg INTEGER NOT NULL,
    at REAL NOT NULL,
    sender INTEGER NOT NULL REFERENCES persons(id) ON DELETE CASCADE,
    reply_to INTEGER,
    PRIMARY KEY (peer, msg),
    UNIQUE (peer, msg, sender)
) WITHOUT ROWID;
CREATE INDEX msg_meta_sender ON msg_meta(sender, at);
CREATE TABLE membership (
    person_id INTEGER NOT NULL REFERENCES persons(id) ON DELETE CASCADE,
    container TEXT NOT NULL REFERENCES chats(container) ON DELETE CASCADE,
    first_at REAL NOT NULL,
    last_at REAL NOT NULL,
    messages INTEGER NOT NULL,
    PRIMARY KEY (person_id, container)
);
CREATE TABLE facts (
    id INTEGER PRIMARY KEY,
    subject_id INTEGER NOT NULL REFERENCES persons(id) ON DELETE CASCADE,
    peer TEXT NOT NULL,
    msg INTEGER NOT NULL,
    kind TEXT NOT NULL CHECK (kind = 'message_excerpt'),
    value TEXT NOT NULL,
    observed_at REAL NOT NULL,
    FOREIGN KEY (peer, msg, subject_id) REFERENCES msg_meta(peer, msg, sender) ON DELETE CASCADE,
    UNIQUE (peer, msg, kind)
);
CREATE INDEX facts_subject ON facts(subject_id, observed_at DESC, id);
CREATE VIRTUAL TABLE facts_fts USING fts5(value, content='facts', content_rowid='id');
CREATE TABLE relations (
    source INTEGER NOT NULL REFERENCES persons(id) ON DELETE CASCADE,
    target INTEGER NOT NULL REFERENCES persons(id) ON DELETE CASCADE,
    container TEXT NOT NULL REFERENCES chats(container) ON DELETE CASCADE,
    kind TEXT NOT NULL CHECK (kind IN ('direct', 'reply')),
    interactions INTEGER NOT NULL CHECK (interactions > 0),
    score REAL NOT NULL CHECK (score >= 0),
    last_at REAL NOT NULL,
    CHECK (source < target),
    PRIMARY KEY (source, target, container, kind)
);
CREATE INDEX relations_target ON relations(target);
"""

OBSERVATION_DDL = """
CREATE TABLE message_observations (
    peer TEXT NOT NULL,
    msg INTEGER NOT NULL,
    name TEXT,
    norm TEXT,
    edited_at REAL,
    PRIMARY KEY (peer, msg),
    FOREIGN KEY (peer, msg) REFERENCES msg_meta(peer, msg) ON DELETE CASCADE
) WITHOUT ROWID;
CREATE TABLE legacy_names (
    person_id INTEGER NOT NULL REFERENCES persons(id) ON DELETE CASCADE,
    name TEXT NOT NULL,
    norm TEXT NOT NULL,
    first_seen REAL NOT NULL,
    last_seen REAL NOT NULL,
    n INTEGER NOT NULL,
    display_name TEXT,
    PRIMARY KEY (person_id, norm)
) WITHOUT ROWID;
"""


class StoreError(RuntimeError):
    """The database cannot be opened as a people graph."""


class StoreAccessError(StoreError):
    """The database file is missing or inaccessible."""


@contextmanager
def tx(conn):
    conn.execute("BEGIN IMMEDIATE")
    try:
        yield
        conn.commit()
    except BaseException:
        conn.rollback()
        raise


def _check_schema(conn, *, create=False):
    version = conn.execute("PRAGMA user_version").fetchone()[0]
    app = conn.execute("PRAGMA application_id").fetchone()[0]
    if app == APPLICATION_ID and version in (1, SCHEMA_VERSION):
        conn.execute("""
            SELECT persons.id, persons.display_name, persons.first_seen, persons.last_seen,
                   names.person_id, names.name, names.norm, names.first_seen, names.last_seen, names.n,
                   chats.container, chats.kind, chats.title,
                   msg_meta.peer, msg_meta.msg, msg_meta.at, msg_meta.sender, msg_meta.reply_to,
                   membership.person_id, membership.container, membership.first_at,
                   membership.last_at, membership.messages,
                   facts.id, facts.subject_id, facts.peer, facts.msg, facts.kind, facts.value, facts.observed_at,
                   facts_fts.rowid, facts_fts.value, facts_fts.facts_fts,
                   relations.source, relations.target, relations.container, relations.kind,
                   relations.interactions, relations.score, relations.last_at
            FROM persons, names, chats, msg_meta, membership, facts, facts_fts, relations
            LIMIT 0
        """)
        if version == 1 and create:
            _add_observations(conn)
        if version == SCHEMA_VERSION:
            conn.execute("""
                SELECT m.peer, m.msg, m.name, m.norm, m.edited_at,
                       n.person_id, n.name, n.norm, n.first_seen, n.last_seen, n.n, n.display_name
                FROM message_observations AS m, legacy_names AS n LIMIT 0
            """)
        return
    if not create or version or app or conn.execute("SELECT 1 FROM sqlite_schema LIMIT 1").fetchone():
        raise StoreError("Expected a standalone people graph database. Import an export into a new file.")
    for statement in DDL.strip().rstrip(";").split(";"):
        conn.execute(statement)
    conn.execute(f"PRAGMA application_id={APPLICATION_ID}")
    _add_observations(conn)


def _add_observations(conn):
    for statement in OBSERVATION_DDL.strip().rstrip(";").split(";"):
        conn.execute(statement)
    # Schema v1 retains alias totals but does not identify which message supplied each alias.
    conn.create_function("pg_casefold", 1, str.casefold, deterministic=True)
    conn.execute("""
        INSERT INTO legacy_names
        SELECT n.*, CASE WHEN pg_casefold(p.display_name) = n.norm THEN p.display_name END
        FROM names AS n JOIN persons AS p ON p.id = n.person_id
    """)
    conn.execute(f"PRAGMA user_version={SCHEMA_VERSION}")


@contextmanager
def import_transaction(path):
    """Open the database and commit schema creation together with imported data."""
    with closing(_open(str(path), readonly=False)) as conn, tx(conn):
        _check_schema(conn, create=True)
        yield conn


def connect(path, *, readonly=False):
    """Open a standalone database, using SQLite URI read-only mode for serving."""
    if not readonly:
        conn = _open(str(path), readonly=False)
        try:
            with tx(conn):
                _check_schema(conn, create=True)
        except BaseException:
            conn.close()
            raise
        return conn
    try:
        target = Path(path).resolve().as_uri() + "?mode=ro"
    except (OSError, RuntimeError, ValueError):
        raise StoreAccessError("Database file is missing or inaccessible.") from None
    try:
        return _open(target, readonly=True)
    except sqlite3.Error as error:
        name = getattr(error, "sqlite_errorname", "")
        if name.startswith(("SQLITE_CANTOPEN", "SQLITE_PERM", "SQLITE_READONLY", "SQLITE_IOERR")) or (
            # Python 3.10 does not expose SQLite error codes on exceptions.
            not name and str(error) in {"unable to open database file", "access permission denied",
                                       "attempt to write a readonly database", "disk I/O error"}
        ):
            raise StoreAccessError("Database file is missing or inaccessible.") from None
        raise StoreError("Database is unsupported or invalid.") from None


def _open(target, *, readonly):
    conn = sqlite3.connect(target, uri=readonly, timeout=5, isolation_level=None)
    conn.row_factory = sqlite3.Row
    try:
        conn.execute("PRAGMA foreign_keys=ON")
        if readonly:
            conn.execute("PRAGMA query_only=ON")
            _check_schema(conn)
    except BaseException:
        conn.close()
        raise
    return conn
