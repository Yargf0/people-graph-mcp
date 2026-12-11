"""Build a person's portrait from observed activity and cited excerpts."""

from .people_search import FACT_FIELDS, chat_scope, display_name_sql

MAX_ACTIVITY = 10
MAX_EXCERPTS = 10


def portrait(conn, person_id, *, allowed_chats: frozenset[str] | set[str] | None = None):
    """Return the observed identity, busiest chats and recent excerpts."""
    if allowed_chats is not None and not allowed_chats:
        return None

    activity_scope, activity_args = chat_scope("m.container", allowed_chats)
    if allowed_chats is None:
        person = conn.execute("""
            SELECT id, display_name, first_seen, last_seen FROM persons WHERE id=?
        """, (person_id,)).fetchone()
    else:
        label = display_name_sql("p", allowed_chats)
        person = conn.execute(f"""
            SELECT p.id, {label} AS display_name, MIN(m.first_at) AS first_seen, MAX(m.last_at) AS last_seen
            FROM persons AS p JOIN membership AS m ON m.person_id = p.id
            WHERE p.id = ? {activity_scope}
            GROUP BY p.id
        """, (person_id, *activity_args)).fetchone()
    if person is None:
        return None

    activity = conn.execute(f"""
        SELECT c.container AS chat_key, c.title, c.kind, m.messages, m.first_at, m.last_at
        FROM membership AS m JOIN chats AS c ON c.container = m.container
        WHERE m.person_id=? {activity_scope}
        ORDER BY m.messages DESC, m.last_at DESC, c.container
        LIMIT ?
    """, (person_id, *activity_args, MAX_ACTIVITY)).fetchall()

    fact_scope, fact_args = chat_scope("f.peer", allowed_chats)
    facts = conn.execute(f"""
        SELECT {FACT_FIELDS} FROM facts AS f WHERE f.subject_id=? {fact_scope}
        ORDER BY f.observed_at DESC, f.peer, f.msg LIMIT ?
    """, (person_id, *fact_args, MAX_EXCERPTS)).fetchall()
    return {
        "person": dict(person),
        "activity": [dict(row) for row in activity],
        "recent_facts": [dict(row) for row in facts],
    }
