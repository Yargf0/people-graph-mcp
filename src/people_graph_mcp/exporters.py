"""Export a standalone people graph as Obsidian Markdown, GraphML, JSON, JGF or GEXF."""

import argparse
from collections import defaultdict
from contextlib import closing
from datetime import datetime, timezone
from itertools import groupby
import json
import math
from pathlib import Path
import re
import sqlite3
import string
import sys
from tempfile import NamedTemporaryFile
import unicodedata
import xml.etree.ElementTree as ET

from . import __version__
from .closeness import decay
from .people_store import StoreError, connect


_GRAPHML = "http://graphml.graphdrawing.org/xmlns"
_GEXF = "http://www.gexf.net/1.2draft"
_NODE_KEYS = {"display_name": "string", "first_seen": "double", "last_seen": "double"}
_EDGE_KEYS = {"chat_key": "string", "kind": "string", "interactions": "long",
              "score": "double", "last_at": "double"}
_GEXF_NODE_KEYS = {"first_seen": "double", "last_seen": "double"}
_GEXF_EDGE_KEYS = {"chat_key": "string", "kind": "string", "interactions": "long", "last_at": "double"}
_XML_INVALID = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\ud800-\udfff\ufffe\uffff]")
_YAML_ESCAPE = re.compile(r"[\[\]\x7f-\x9f\u2028\u2029\ufffe\uffff]")
_MARKDOWN_ESCAPE = str.maketrans({char: "\\" + char for char in string.punctuation})
_RECENT_EXCERPTS = 10


def _read_snapshot(conn, allowed_chats, *, include_portraits):
    chat_keys = tuple(dict.fromkeys(allowed_chats or ()))
    chat_query = "SELECT container, title, kind FROM chats"
    if allowed_chats is not None:
        chat_query += " WHERE container IN (" + ", ".join("?" for _ in chat_keys) + ")"

    def select(query, params=()):
        return conn.execute(f"WITH visible_chats AS ({chat_query}) {query}", (*chat_keys, *params))

    activity = defaultdict(list)
    for row in select("""
        SELECT m.person_id, c.container AS chat_key, c.title, c.kind, m.messages, m.first_at, m.last_at
        FROM membership AS m JOIN visible_chats AS c ON c.container = m.container
        ORDER BY m.person_id, m.messages DESC, m.last_at DESC, c.container
    """):
        chat = dict(row)
        activity[chat.pop("person_id")].append(chat)

    # Names in schema v1 have no chat provenance. Under a filter a label
    # must depend only on the visible data, even when other chats change.
    label = "p.display_name" if allowed_chats is None else "'User ' || p.id"
    nodes = [dict(row) for row in select(f"""
        SELECT p.id, {label} AS display_name, MIN(m.first_at) AS first_seen, MAX(m.last_at) AS last_seen
        FROM persons AS p JOIN membership AS m ON m.person_id = p.id
        JOIN visible_chats AS c ON c.container = m.container
        GROUP BY p.id ORDER BY p.id
    """)]
    edges = [dict(row) for row in select("""
        SELECT r.source, r.target, r.container AS chat_key, r.kind, r.interactions, r.score, r.last_at
        FROM relations AS r JOIN visible_chats AS c ON c.container = r.container
        ORDER BY r.source, r.target, r.container, r.kind
    """) if row["source"] in activity and row["target"] in activity]
    if allowed_chats is not None and edges:
        _scope_scores(select, edges, max(node["last_seen"] for node in nodes))

    portraits = []
    if include_portraits:
        excerpts = defaultdict(list)
        for row in select("""
            SELECT kind, value, subject_id, chat_key, msg, observed_at
            FROM (
                SELECT f.kind, f.value, f.subject_id, f.peer AS chat_key, f.msg, f.observed_at,
                       ROW_NUMBER() OVER (
                           PARTITION BY f.subject_id ORDER BY f.observed_at DESC, f.peer, f.msg
                       ) AS rank
                FROM facts AS f JOIN visible_chats AS c ON c.container = f.peer
            )
            WHERE rank <= ? ORDER BY subject_id, rank
        """, (_RECENT_EXCERPTS,)):
            excerpts[row["subject_id"]].append(dict(row))
        portraits = [{"person": node, "activity": activity[node["id"]],
                      "recent_facts": excerpts[node["id"]]} for node in nodes]
    return {"nodes": nodes, "edges": edges, "portraits": portraits}


def _scope_scores(select, edges, max_at):
    """Rebuild weights using the visible clock, including weights that had underflowed."""
    events = select("""
        SELECT r.source, r.target, r.container, r.kind, m.at
        FROM relations AS r JOIN visible_chats AS c ON c.container = r.container
        JOIN msg_meta AS m ON m.peer = r.container
        WHERE r.kind = 'direct' AND m.sender IN (r.source, r.target)
        UNION ALL
        SELECT MIN(m.sender, parent.sender), MAX(m.sender, parent.sender), c.container, 'reply', m.at
        FROM visible_chats AS c JOIN msg_meta AS m ON m.peer = c.container
        JOIN msg_meta AS parent ON parent.peer = m.peer AND parent.msg = m.reply_to
        WHERE c.kind <> 'user' AND m.sender <> parent.sender
        ORDER BY 1, 2, 3, 4
    """)
    scores = {
        key: math.fsum(decay(row["at"], max_at) for row in group)
        for key, group in groupby(events, key=lambda row: tuple(row)[:4])
    }
    for edge in edges:
        key = edge["source"], edge["target"], edge["chat_key"], edge["kind"]
        edge["score"] = scores.get(key, 0.0)


def _graphml(snapshot):
    root = ET.Element("graphml", {"xmlns": _GRAPHML})
    for domain, keys in (("node", _NODE_KEYS), ("edge", _EDGE_KEYS)):
        for key, kind in keys.items():
            ET.SubElement(root, "key", {"id": key, "for": domain, "attr.name": key, "attr.type": kind})
    graph = ET.SubElement(root, "graph", id="people", edgedefault="undirected")
    for node in snapshot["nodes"]:
        element = ET.SubElement(graph, "node", id=f"n{node['id']}")
        _xml_data(element, _NODE_KEYS, node)
    for index, edge in enumerate(snapshot["edges"], 1):
        element = ET.SubElement(graph, "edge", id=f"e{index}",
                                source=f"n{edge['source']}", target=f"n{edge['target']}")
        _xml_data(element, _EDGE_KEYS, edge)
    return _xml_document(root)


def _xml_data(element, keys, values):
    for key in keys:
        ET.SubElement(element, "data", key=key).text = _XML_INVALID.sub("\ufffd", str(values[key]))


def _xml_document(root):
    ET.indent(root)
    return ET.tostring(root, encoding="utf-8", xml_declaration=True).decode("utf-8") + "\n"


def _gexf_attvalues(element, keys, values):
    attvalues = ET.SubElement(element, "attvalues")
    for key in keys:
        ET.SubElement(attvalues, "attvalue", {"for": key, "value": _XML_INVALID.sub("\ufffd", str(values[key]))})


def _gexf(snapshot):
    root = ET.Element("gexf", xmlns=_GEXF, version="1.2")
    graph = ET.SubElement(root, "graph", mode="static", defaultedgetype="undirected")
    for domain, keys in (("node", _GEXF_NODE_KEYS), ("edge", _GEXF_EDGE_KEYS)):
        attributes = ET.SubElement(graph, "attributes", {"class": domain})
        for key, kind in keys.items():
            ET.SubElement(attributes, "attribute", id=key, title=key, type=kind)
    nodes = ET.SubElement(graph, "nodes", count=str(len(snapshot["nodes"])))
    for node in snapshot["nodes"]:
        element = ET.SubElement(nodes, "node", id=str(node["id"]),
                                label=_XML_INVALID.sub("\ufffd", node["display_name"]))
        _gexf_attvalues(element, _GEXF_NODE_KEYS, node)
    edges = ET.SubElement(graph, "edges", count=str(len(snapshot["edges"])))
    for index, edge in enumerate(snapshot["edges"], 1):
        element = ET.SubElement(edges, "edge", id=str(index), source=str(edge["source"]),
                                target=str(edge["target"]), weight=str(edge["score"]))
        _gexf_attvalues(element, _GEXF_EDGE_KEYS, edge)
    return _xml_document(root)


def _json(snapshot):
    return json.dumps(snapshot, ensure_ascii=False, indent=2, allow_nan=False) + "\n"


def _jgf(snapshot):
    return _json({"graph": {
        "directed": False,
        "type": "people-interaction-graph",
        "label": "People interaction graph",
        "nodes": {
            str(node["id"]): {
                "label": node["display_name"],
                "metadata": {"first_seen": node["first_seen"], "last_seen": node["last_seen"]},
            }
            for node in snapshot["nodes"]
        },
        "edges": [
            {
                "source": str(edge["source"]),
                "target": str(edge["target"]),
                "relation": edge["kind"],
                "metadata": {key: edge[key] for key in ("chat_key", "interactions", "score", "last_at")},
            }
            for edge in snapshot["edges"]
        ],
    }})


def _slug(node):
    name = unicodedata.normalize("NFKC", node["display_name"]).casefold()
    slug = re.sub(r"[\W_]+", "-", name).strip("-")[:48].rstrip("-") or "person"
    return f"{slug}-{node['id']}"


def _plain_markdown(value):
    text = " ".join(_XML_INVALID.sub("\ufffd", value).splitlines())
    return text.translate(_MARKDOWN_ESCAPE)


def _yaml_string(value):
    quoted = json.dumps(value, ensure_ascii=False)
    return _YAML_ESCAPE.sub(lambda match: f"\\u{ord(match[0]):04x}", quoted)


def _date(value):
    try:
        return datetime.fromtimestamp(value, tz=timezone.utc).isoformat()
    except (ValueError, OverflowError, OSError):
        return str(value)


def _card(portrait, neighbors, slugs):
    person = portrait["person"]
    activity = portrait["activity"]
    # Obsidian reads YAML numbers as JavaScript numbers, which round large IDs.
    lines = ["---", f"id: {_yaml_string(str(person['id']))}",
             f"display_name: {_yaml_string(person['display_name'])}",
             f"first_seen: {_yaml_string(_date(person['first_seen']))}",
             f"last_seen: {_yaml_string(_date(person['last_seen']))}", "chats:"]
    lines.extend(f"  - {_yaml_string(chat['chat_key'])}" for chat in activity)
    lines.extend(["---", "", f"# {_plain_markdown(person['display_name'])}", "", "## Relationships", ""])
    for neighbor, edge in neighbors:
        lines.append(f"- [[{slugs[neighbor]}]] · weight {edge['score']:.6g} · "
                     f"{edge['interactions']} interactions · {_plain_markdown(edge['chat_key'])}")
    lines.extend(["", "## Chat activity", "", "| Chat | Key | Messages | First seen (UTC) | Last seen (UTC) |",
                  "| --- | --- | ---: | --- | --- |"])
    for chat in activity:
        lines.append(f"| {_plain_markdown(chat['title'])} | {_plain_markdown(chat['chat_key'])} | "
                     f"{chat['messages']} | {_date(chat['first_at'])} | {_date(chat['last_at'])} |")
    lines.extend(["", "## Recent excerpts", ""])
    for fact in portrait["recent_facts"]:
        lines.extend(f"> {_plain_markdown(line)}" for line in fact["value"].splitlines())
        lines.extend([f"> — {_plain_markdown(fact['chat_key'])} / \\#{fact['msg']}", ""])
    return "\n".join(lines) + "\n"


def _write_markdown(out, snapshot, *, scoped):
    out.mkdir(parents=True, exist_ok=True)
    if scoped and any(out.iterdir()):
        raise StoreError("Filtered Markdown output directory must be empty.")
    slugs = {node["id"]: _slug(node) for node in snapshot["nodes"]}
    destinations = [out / "index.md", *(out / f"{slug}.md" for slug in slugs.values())]
    if any(path.exists() or path.is_symlink() for path in destinations):
        raise StoreError("Markdown output would replace existing notes.")
    neighbors = defaultdict(list)
    for edge in snapshot["edges"]:
        source, target = edge["source"], edge["target"]
        neighbors[source].append((target, edge))
        neighbors[target].append((source, edge))

    index = ["# People", ""]
    for portrait in snapshot["portraits"]:
        person = portrait["person"]
        pid = person["id"]
        slug = slugs[pid]
        links = neighbors[pid]
        with (out / f"{slug}.md").open("x", encoding="utf-8", newline="\n") as note:
            note.write(_card(portrait, links, slugs))
        count = len({neighbor for neighbor, _ in links})
        noun = "connection" if count == 1 else "connections"
        index.append(f"- [[{slug}]] · {_plain_markdown(person['display_name'])} ({count} {noun})")
    with (out / "index.md").open("x", encoding="utf-8", newline="\n") as note:
        note.write("\n".join(index) + "\n")


def _check_destination(out, database):
    for base in (database, database.resolve()):
        for suffix in ("", "-journal", "-wal", "-shm"):
            protected = Path(f"{base}{suffix}").resolve()
            if out == protected or protected in out.parents:
                raise StoreError("Output must be separate from the SQLite database and its sidecars.")
            try:
                same_file = out.samefile(protected)
            except FileNotFoundError:
                continue
            if same_file:
                raise StoreError("Output must be separate from the SQLite database and its sidecars.")


def _write_output(out, content):
    if out is None:
        if hasattr(sys.stdout, "buffer"):
            sys.stdout.buffer.write(content.encode("utf-8"))
        else:
            sys.stdout.write(content)
        return
    out.parent.mkdir(parents=True, exist_ok=True)
    staged = None
    try:
        with NamedTemporaryFile(mode="w", encoding="utf-8", newline="\n", dir=out.parent,
                                prefix=".people-graph-", delete=False) as handle:
            staged = Path(handle.name)
            handle.write(content)
        staged.replace(out)
    finally:
        if staged is not None:
            staged.unlink(missing_ok=True)


def main(argv=None):
    cli = argparse.ArgumentParser(description=__doc__)
    serializers = {"graphml": _graphml, "json": _json, "jgf": _jgf, "gexf": _gexf}
    cli.add_argument("--version", action="version", version=__version__)
    cli.add_argument("--db", required=True, help="Local SQLite database path")
    cli.add_argument("--format", required=True, choices=["markdown", *serializers])
    cli.add_argument("--out", required=True, help="Directory for Markdown, or file path / '-' for stdout")
    cli.add_argument("--allow-chat", action="append", metavar="CHAT_KEY", help="Export only this chat (repeatable)")
    args = cli.parse_args(argv)
    markdown = args.format == "markdown"
    if markdown and args.out == "-":
        cli.error("Markdown output requires a directory.")
    try:
        out = None if args.out == "-" else Path(args.out).resolve()
        if out is not None:
            _check_destination(out, Path(args.db))
        with closing(connect(args.db, readonly=True)) as conn:
            conn.execute("BEGIN")
            snapshot = _read_snapshot(conn, args.allow_chat, include_portraits=args.format in ("markdown", "json"))
        if markdown:
            _write_markdown(out, snapshot, scoped=args.allow_chat is not None)
        else:
            _write_output(out, serializers[args.format](snapshot))
    except StoreError as failure:
        cli.exit(1, f"{failure}\n")
    except (OSError, sqlite3.Error, ValueError, RuntimeError):
        cli.exit(1, "Could not export the standalone database. Check database and output access.\n")


if __name__ == "__main__":
    main()
