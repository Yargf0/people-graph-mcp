"""Project observed relationships as bounded nodes and edges."""

from .people_search import chat_scope, display_name_sql

MAX_NODES = 50
MAX_EDGES = 200
MAX_EVIDENCE = 50
EDGE_KINDS = ("direct", "reply")
EDGE_FIELDS = "source, target, container AS chat_key, kind, interactions, {score} AS score, last_at"


def _score_sql(allowed_chats):
    # Stored decay weights use the newest message in the entire export.
    return "score" if allowed_chats is None else "CAST(interactions AS REAL)"


def graph(conn, *, person_id=None, limit=30, allowed_chats: frozenset[str] | set[str] | None = None):
    """Return a recent-people overview or the immediate neighborhood of a person."""
    if allowed_chats is not None and not allowed_chats:
        return {"nodes": [], "edges": []}

    if allowed_chats is None:
        people = "SELECT p.id, p.display_name, p.last_seen FROM persons AS p"
        people_args = ()
    else:
        label = display_name_sql("p", allowed_chats)
        membership, people_args = chat_scope("m.container", allowed_chats)
        people = f"""
            SELECT p.id, {label} AS display_name, MAX(m.last_at) AS last_seen
            FROM persons AS p JOIN membership AS m ON m.person_id = p.id
            WHERE 1=1 {membership}
            GROUP BY p.id
        """
    relation_scope, relation_args = chat_scope("container", allowed_chats)
    score = _score_sql(allowed_chats)

    if person_id is None:
        nodes = conn.execute(f"""
            SELECT id, display_name FROM ({people}) ORDER BY last_seen DESC, id LIMIT ?
        """, (*people_args, limit)).fetchall()
    else:
        focus = conn.execute(f"SELECT id, display_name FROM ({people}) WHERE id = ?",
                             (*people_args, person_id)).fetchone()
        if focus is None:
            return {"nodes": [], "edges": []}
        nearby = conn.execute(f"""
            WITH neighbors AS (
                SELECT target AS id, {score} AS score FROM relations WHERE source = ? {relation_scope}
                UNION ALL
                SELECT source AS id, {score} AS score FROM relations WHERE target = ? {relation_scope}
            )
            SELECT p.id, p.display_name FROM neighbors AS n
            JOIN ({people}) AS p ON p.id = n.id
            GROUP BY p.id
            ORDER BY SUM(n.score) DESC, p.id LIMIT ?
        """, (person_id, *relation_args, person_id, *relation_args, *people_args, limit - 1)).fetchall()
        nodes = [focus, *nearby]
    if not nodes:
        return {"nodes": [], "edges": []}

    ids = tuple(node["id"] for node in nodes)
    slots = ", ".join("?" for _ in ids)
    edges = conn.execute(f"""
        SELECT {EDGE_FIELDS.format(score=score)}
        FROM relations
        WHERE source IN ({slots}) AND target IN ({slots}) {relation_scope}
        ORDER BY score DESC, source, target, container, kind LIMIT ?
    """, (*ids, *ids, *relation_args, MAX_EDGES)).fetchall()
    return {"nodes": [dict(node) for node in nodes], "edges": [dict(edge) for edge in edges]}


def edge_evidence(conn, source, target, chat_key, *, kind=None, limit=20,
                  allowed_chats: frozenset[str] | set[str] | None = None):
    """Return recent observations that support the pair's relations in one chat."""
    if kind is not None and kind not in EDGE_KINDS:
        raise ValueError("Invalid kind")
    if type(limit) is not int or not 1 <= limit <= MAX_EVIDENCE:
        raise ValueError("Invalid limit")
    if source == target or (allowed_chats is not None and chat_key not in allowed_chats):
        return {"edge": None, "evidence": []}

    left, right = sorted((source, target))
    score = _score_sql(allowed_chats)
    kind_filter = "AND kind = ?" if kind is not None else ""
    kind_args = (kind,) if kind is not None else ()
    edges = conn.execute(f"""
        SELECT {EDGE_FIELDS.format(score=score)}
        FROM relations
        WHERE source = ? AND target = ? AND container = ? {kind_filter}
        ORDER BY kind
    """, (left, right, chat_key, *kind_args)).fetchall()
    if not edges:
        return {"edge": None, "evidence": []}

    label = display_name_sql("author", allowed_chats)
    target_label = display_name_sql("recipient", allowed_chats)
    evidence = []
    for edge in edges:
        if edge["kind"] == "direct":
            rows = conn.execute(f"""
                SELECT m.msg, m.sender, {label} AS display_name, m.at,
                       f.value AS excerpt, 'direct' AS kind
                FROM msg_meta AS m
                JOIN persons AS author ON author.id = m.sender
                LEFT JOIN facts AS f ON f.peer = m.peer AND f.msg = m.msg
                WHERE m.peer = ? AND m.sender IN (?, ?)
                ORDER BY m.at DESC, m.msg DESC LIMIT ?
            """, (chat_key, left, right, limit)).fetchall()
        else:
            rows = conn.execute(f"""
                SELECT m.msg, m.sender, {label} AS display_name, m.at, f.value AS excerpt,
                       m.reply_to, p.sender AS target_sender, {target_label} AS target_display_name,
                       original.value AS target_excerpt, 'reply' AS kind
                FROM msg_meta AS m
                JOIN msg_meta AS p ON p.peer = m.peer AND p.msg = m.reply_to
                JOIN persons AS author ON author.id = m.sender
                JOIN persons AS recipient ON recipient.id = p.sender
                LEFT JOIN facts AS f ON f.peer = m.peer AND f.msg = m.msg
                LEFT JOIN facts AS original ON original.peer = p.peer AND original.msg = p.msg
                WHERE m.peer = ? AND m.sender IN (?, ?) AND p.sender IN (?, ?) AND m.sender <> p.sender
                ORDER BY m.at DESC, m.msg DESC LIMIT ?
            """, (chat_key, left, right, left, right, limit)).fetchall()
        evidence.extend(dict(row) for row in rows)

    evidence.sort(key=lambda row: (row["at"], row["msg"]), reverse=True)
    return {"chat_key": chat_key, "source": left, "target": right,
            "edges": [dict(edge) for edge in edges], "evidence": evidence}
