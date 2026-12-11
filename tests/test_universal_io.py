import hashlib
import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import unittest
import xml.etree.ElementTree as ET
from collections import Counter
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlencode

from tests import FIXTURE, ROOT

from people_graph_mcp.people_store import APPLICATION_ID, DDL, MAX_ID, connect
from people_graph_mcp.telegram_export import ExportError, load, parse


FIXTURES = ROOT / "fixtures"
NS = {"g": "http://graphml.graphdrawing.org/xmlns"}
GEXF_NS = {"g": "http://www.gexf.net/1.2draft"}


class UniversalIOTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.db = self.root / "people.db"

    def run_cli(self, module, *args):
        return subprocess.run(
            [sys.executable, "-B", "-m", f"people_graph_mcp.{module}", *map(str, args)],
            cwd=ROOT / "src", capture_output=True, encoding="utf-8", timeout=10,
        )

    def import_file(self, path, *args):
        result = self.run_cli("export_scan", path, "--db", self.db, "--quiet", *args)
        self.assertEqual(result.returncode, 0, result.stderr)
        return json.loads(result.stdout)

    def export(self, fmt, out="-", *args):
        return self.run_cli("exporters", "--db", self.db, "--format", fmt, "--out", out, *args)

    def jsonl(self, rows, name="sample.ndjson"):
        path = self.root / name
        path.write_text("\n" + "\n".join(map(json.dumps, rows)), encoding="utf-8-sig")
        return path

    def test_auto_loads_telegram_and_preserves_skipped_chat_counts(self):
        from people_graph_mcp.importers import load_chats

        data = load(FIXTURE)
        data["chats"]["list"].append({"type": "bot_chat"})
        path = self.root / "result.json"
        path.write_text(json.dumps(data), encoding="utf-8")
        skipped = Counter()
        self.assertEqual(load_chats(path, skipped=skipped), parse(load(FIXTURE)))
        self.assertEqual(skipped, {"bot_chat": 1})

    def test_import_accumulates_all_four_formats_in_one_database(self):
        for path, expected in (
            (FIXTURE, {"people": 4, "chats": 2, "messages": 6}),
            (FIXTURES / "email-demo.mbox", {"people": 4, "chats": 2, "messages": 5}),
            (FIXTURES / "whatsapp-demo.txt", {"people": 4, "chats": 1, "messages": 4}),
            (FIXTURES / "universal-demo.jsonl", {"people": 4, "chats": 2, "messages": 4}),
            (FIXTURE, {"people": 4, "chats": 2, "messages": 6}),
        ):
            self.assertEqual(self.import_file(path), expected)
        with closing(connect(self.db, readonly=True)) as conn:
            self.assertEqual(dict(conn.execute("""
                SELECT substr(peer, 1, instr(peer, ':') - 1), COUNT(*) FROM msg_meta GROUP BY 1
            """)), {"tg": 6, "mbox": 5, "wa": 4, "jsonl": 4})
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM chats").fetchone()[0], 7)
            self.assertEqual(conn.execute("SELECT SUM(n) FROM names").fetchone()[0], 19)
            self.assertEqual(conn.execute("SELECT SUM(messages) FROM membership").fetchone()[0], 19)
            self.assertEqual(conn.execute("PRAGMA foreign_key_check").fetchall(), [])

    def test_jsonl_implicit_ids_deduplicate_overlap_across_archives(self):
        base = {"chat_id": "sky", "sender_id": 1, "date": 123, "chat_type": "user"}
        first = {**base, "text": "Moon"}
        second = {**base, "sender_id": 2, "msg_id": 1, "text": "Mars"}
        third = {**first, "text": "Venus"}
        a = self.jsonl([first, second], "a.jsonl")
        b = self.jsonl([third, {k: v for k, v in first.items() if k != "chat_type"}], "b.jsonl")
        for path in (a, b, a):
            self.import_file(path)
        with closing(connect(self.db, readonly=True)) as conn:
            self.assertEqual([row[0] for row in conn.execute("SELECT value FROM facts ORDER BY value")],
                             ["Mars", "Moon", "Venus"])
            self.assertEqual(tuple(conn.execute("SELECT kind, interactions FROM relations").fetchone()),
                             ("direct", 3))

    def test_whatsapp_archives_keep_distinct_chats_and_deduplicate_shared_chat_messages(self):
        a, b = self.root / "a.txt", self.root / "b.txt"
        common = "31.12.2026, 23:05 - Alice: Orion\n"
        a.write_text(common + "31.12.2026, 23:06 - Bob: Cassiopeia\n", encoding="utf-8")
        b.write_text("31.12.2026, 23:05 - Alice: Andromeda\n" + common, encoding="utf-8")
        for path in (a, b, a):
            self.import_file(path, "--chat-title", "Night Sky")
        self.import_file(a, "--chat-title", "Day Sky")
        with closing(connect(self.db, readonly=True)) as conn:
            self.assertEqual(dict(conn.execute("SELECT peer, COUNT(*) FROM msg_meta GROUP BY peer")),
                             {"wa:night-sky": 3, "wa:day-sky": 2})
            self.assertEqual(conn.execute(
                "SELECT interactions FROM relations WHERE container='wa:night-sky'"
            ).fetchone()[0], 3)

    def test_two_mbox_archives_share_a_thread_without_positional_id_collisions(self):
        def mail(sender, mid, refs, text):
            return (f"From {sender}@example.invalid Fri Aug 14 21:00:00 2026\n"
                    f"From: {sender}@example.invalid\nTo: alice@example.invalid, bob@example.invalid, "
                    "carol@example.invalid\n"
                    "Date: Fri, 14 Aug 2026 21:00:00 +0000\nSubject: Sky\n"
                    f"Message-ID: <{mid}@example.invalid>\n{refs}\n{text}\n\n")

        a, b = self.root / "a.mbox", self.root / "b.mbox"
        a.write_text(mail("alice", "root", "", "Orion"), encoding="ascii")
        b.write_text(mail("bob", "reply", "In-Reply-To: <root@example.invalid>\n", "Cassiopeia"),
                     encoding="ascii")
        for path in (a, b, a):
            self.import_file(path)
        with closing(connect(self.db, readonly=True)) as conn:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM chats").fetchone()[0], 1)
            self.assertEqual([row[0] for row in conn.execute("SELECT value FROM facts ORDER BY value")],
                             ["Cassiopeia", "Orion"])
            self.assertEqual(tuple(conn.execute("SELECT kind, interactions FROM relations").fetchone()),
                             ("reply", 1))

    def test_reimport_migrates_v1_positional_ids_and_keeps_alias_totals(self):
        path = self.root / "legacy.txt"
        original = "31.12.2026, 23:05 - Alice: Uranus\n"
        path.write_text(original, encoding="utf-8")
        from people_graph_mcp.importers import load_chats

        chat, = load_chats(path)
        msg, = chat.messages
        with closing(sqlite3.connect(self.db)) as conn, conn:
            conn.executescript(DDL)
            conn.execute("PRAGMA user_version=1")
            conn.execute(f"PRAGMA application_id={APPLICATION_ID}")
            conn.execute("INSERT INTO persons VALUES (?, ?, ?, ?)", (msg.sender, msg.name, msg.at, msg.at))
            conn.execute("INSERT INTO names VALUES (?, ?, ?, ?, ?, 1)",
                         (msg.sender, msg.name, msg.name.casefold(), msg.at, msg.at))
            conn.execute("INSERT INTO chats VALUES (?, ?, ?)", (chat.container, chat.kind, chat.title))
            conn.execute("INSERT INTO msg_meta VALUES (?, 1, ?, ?, NULL)", (chat.container, msg.at, msg.sender))
            conn.execute("INSERT INTO facts VALUES (1, ?, ?, 1, 'message_excerpt', ?, ?)",
                         (msg.sender, chat.container, msg.text, msg.at))
            conn.execute("INSERT INTO facts_fts(facts_fts) VALUES ('rebuild')")
        path.write_text("31.12.2026, 23:04 - Alice: Neptune\n" + original, encoding="utf-8")
        self.import_file(path)
        path.write_text(original, encoding="utf-8")
        self.import_file(path)
        with closing(connect(self.db, readonly=True)) as conn:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM msg_meta").fetchone()[0], 2)
            self.assertEqual(tuple(conn.execute("SELECT name, n FROM names").fetchone()), ("Alice", 2))
            self.assertEqual([row[0] for row in conn.execute("""
                SELECT f.msg FROM facts_fts JOIN facts AS f ON f.id = facts_fts.rowid
                WHERE facts_fts MATCH 'Uranus'
            """)], [msg.msg])

    def test_reimport_migrates_shifted_v1_jsonl_positional_id(self):
        from people_graph_mcp.importers import load_chats

        original = {"chat_id": "sky", "sender_id": 1, "date": 123, "text": "Moon"}
        explicit = {**original, "msg_id": 2}
        with closing(sqlite3.connect(self.db)) as conn, conn:
            conn.executescript(DDL)
            conn.execute("PRAGMA user_version=1")
            conn.execute(f"PRAGMA application_id={APPLICATION_ID}")
            conn.execute("INSERT INTO persons VALUES (1, 'User 1', 123, 123)")
            conn.execute("INSERT INTO names VALUES (1, 'User 1', 'user 1', 123, 123, 2)")
            conn.execute("INSERT INTO chats VALUES ('jsonl:sky', 'group', 'jsonl:sky')")
            conn.executemany("INSERT INTO msg_meta VALUES ('jsonl:sky', ?, 123, 1, NULL)", [(1,), (2,)])
            conn.executemany("INSERT INTO facts VALUES (?, 1, 'jsonl:sky', ?, 'message_excerpt', 'Moon', 123)",
                             [(1, 1), (2, 2)])
            conn.execute("INSERT INTO facts_fts(facts_fts) VALUES ('rebuild')")

        archive = self.jsonl([{**original, "text": "Mars"}, original, explicit])
        chat, = load_chats(archive)
        shifted = chat.messages[1]
        self.assertEqual(shifted.legacy_key, ("jsonl:sky", 3))
        self.import_file(archive)
        with closing(connect(self.db, readonly=True)) as conn:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM msg_meta").fetchone()[0], 3)
            self.assertEqual([tuple(row) for row in conn.execute("""
                SELECT id, msg FROM facts WHERE value='Moon' ORDER BY id
            """)], [(1, shifted.msg), (2, 2)])

    def test_jsonl_fixture_materializes_direct_and_reply_edges(self):
        path = FIXTURES / "universal-demo.jsonl"
        self.assertEqual(self.import_file(path), {"people": 4, "chats": 2, "messages": 4})
        self.import_file(path, "--format", "jsonl")
        alice = int.from_bytes(hashlib.sha256(b"jsonl:alice").digest()[:8], "big") & ((1 << 62) - 1)
        with closing(connect(self.db, readonly=True)) as conn:
            self.assertEqual(conn.execute("SELECT id FROM persons WHERE display_name='Alice'").fetchone()[0],
                             alice)
            self.assertEqual([tuple(row) for row in conn.execute("""
                SELECT container, kind, interactions FROM relations ORDER BY container
            """)], [("jsonl:perseids", "reply", 1), ("jsonl:saturn", "direct", 2)])

    def test_jsonl_bom_auto_ids_and_numeric_fields(self):
        from people_graph_mcp.importers import load_chats

        base = {"chat_id": 42, "sender_id": MAX_ID, "date": 123.5}
        path = self.jsonl([base, {**base, "msg_id": 1}, {**base, "reply_to": 1}])
        chat, = load_chats(path)
        self.assertEqual((chat.container, chat.kind), ("jsonl:42", "group"))
        self.assertEqual([(m.sender, m.at, m.reply_to) for m in chat.messages],
                         [(MAX_ID, 123.5, None), (MAX_ID, 123.5, None), (MAX_ID, 123.5, 1)])
        first, explicit, last = (m.msg for m in chat.messages)
        self.assertEqual(explicit, 1)
        self.assertLess(max(first, last), 0)
        self.assertNotEqual(first, last)

    def test_long_chat_keys_are_bounded_stable_and_distinct(self):
        from people_graph_mcp.graph import graph
        from people_graph_mcp.importers import load_chats
        from people_graph_mcp.mcp_server import _call
        from people_graph_mcp.viewer import API, _arguments

        prefix = "astronomy" * 15
        titles = [prefix + "-north", prefix + "-south"]
        jsonl = self.jsonl([{"chat_id": title, "chat_type": "user", "sender_id": sender, "date": 1,
                            "text": "Orion is visible."} for title in titles for sender in (1, 2)])
        whatsapp = self.root / "chat.txt"
        whatsapp.write_text("31.12.2026, 23:05 - Alice: Orion is visible.\n"
                            "31.12.2026, 23:06 - Bob: I see Orion.\n", encoding="utf-8")
        for fmt, read in (("jsonl", lambda: load_chats(jsonl)),
                          ("whatsapp", lambda: [load_chats(whatsapp, chat_title=title)[0] for title in titles])):
            with self.subTest(format=fmt):
                keys = [chat.container for chat in read()]
                self.assertTrue(all(1 <= len(key) <= 120 for key in keys), keys)
                self.assertEqual(len(set(keys)), 2)
                self.assertEqual(keys, [chat.container for chat in read()])
                if fmt == "jsonl":
                    self.import_file(jsonl)
                else:
                    self.import_file(whatsapp, "--chat-title", titles[0])
                with closing(connect(self.db, readonly=True)) as conn:
                    edge = next(edge for edge in graph(conn)["edges"] if edge["chat_key"] in keys)
                    self.assertIn(edge["chat_key"], keys)
                    checks = (
                        ("search", "people_search", {"query": "Orion", "chat_key": edge["chat_key"]}, "facts"),
                        ("edge", "people_edge_evidence",
                         {key: edge[key] for key in ("source", "target", "chat_key")}, "evidence"),
                    )
                    for route, tool, args, field in checks:
                        mcp = _call(conn, {"name": tool, "arguments": args}, None)
                        run, bounds, required = API[f"/api/{route}"]
                        viewer = run(conn, **_arguments(urlencode(args), bounds, required))
                        self.assertTrue(json.loads(mcp["content"][0]["text"])[field])
                        self.assertTrue(viewer[field])

    def test_jsonl_string_sender_cannot_take_a_numeric_sender_id(self):
        # This is the original string-derived ID for "alice".
        numeric_id = 2988010422718936515
        base = {"chat_id": "collision", "chat_type": "user", "date": 1}
        path = self.jsonl([{**base, "sender_id": "alice", "sender_name": "Alice"},
                           {**base, "sender_id": numeric_id, "sender_name": "Bob"}])
        self.assertEqual(self.import_file(path), {"people": 2, "chats": 1, "messages": 2})
        with closing(connect(self.db, readonly=True)) as conn:
            people = dict(conn.execute("SELECT display_name, id FROM persons"))
            self.assertEqual(people["Bob"], numeric_id)
            self.assertGreater(people["Alice"], 0)
            edge = conn.execute("SELECT source, target FROM relations WHERE kind='direct'").fetchone()
            self.assertEqual(set(edge), set(people.values()))

    def test_jsonl_auto_ids_skip_missing_reply_targets(self):
        base = {"chat_id": "replies", "sender_id": 1, "date": 1}
        path = self.jsonl([base, {**base, "sender_id": 2, "msg_id": 2, "reply_to": 1},
                           {**base, "reply_to": 2}])
        self.import_file(path)
        with closing(connect(self.db, readonly=True)) as conn:
            messages = {reply_to: msg for msg, reply_to in conn.execute("SELECT msg, reply_to FROM msg_meta")}
            self.assertEqual(messages[1], 2)
            self.assertLess(max(messages[None], messages[2]), 0)
            self.assertNotEqual(messages[None], messages[2])
            self.assertEqual(conn.execute("SELECT interactions FROM relations").fetchone()[0], 1)

    def test_jsonl_rejects_bad_rows_with_line_number(self):
        from people_graph_mcp.importers import load_chats

        base = {"chat_id": 1, "sender_id": 1, "date": 123}
        for invalid in ({"sender_id": True}, {"chat_id": ""}, {"date": float("inf")},
                        {"date": "invalid"}, {"msg_id": MAX_ID + 1}, {"reply_to": 0}):
            with self.subTest(invalid=invalid):
                with self.assertRaisesRegex(ExportError, "line 2"):
                    load_chats(self.jsonl([{**base, **invalid}]))

    def test_whatsapp_fixture_imports_four_people(self):
        self.assertEqual(self.import_file(FIXTURES / "whatsapp-demo.txt"),
                         {"people": 4, "chats": 1, "messages": 4})
        with closing(connect(self.db, readonly=True)) as conn:
            self.assertEqual(tuple(conn.execute("SELECT * FROM chats").fetchone()),
                             ("wa:whatsapp-demo", "group", "whatsapp-demo"))
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM facts").fetchone()[0], 3)

    def test_whatsapp_formats_multiline_system_and_direct_chat(self):
        path = self.root / "renamed.export"
        path.write_text(
            "\u200e12/31/26, 11:01\u202fPM - Alice: Look at Orion.\n"
            "The belt is visible.\n"
            "12/31/26, 11:02 PM - Messages and calls are encrypted.\n"
            "A continuation of the system notice.\n"
            "[12/31/26, 11:03:41 PM] Bob: \u200e<image omitted>\n"
            "[31.12.2026, 23:04:02] Alice: Rigel is bright.\n"
            "31.12.2026, 23:05 - Bob: I see it.\n",
            encoding="utf-8-sig",
        )
        self.assertEqual(self.import_file(path, "--format", "whatsapp", "--chat-title", "Night / Sky"),
                         {"people": 2, "chats": 1, "messages": 4})
        with closing(connect(self.db, readonly=True)) as conn:
            self.assertEqual(tuple(conn.execute("SELECT * FROM chats").fetchone()),
                             ("wa:night-sky", "user", "Night / Sky"))
            self.assertEqual(conn.execute("SELECT interactions FROM relations WHERE kind='direct'").fetchone()[0], 4)
            self.assertEqual([row[0] for row in conn.execute("SELECT value FROM facts ORDER BY observed_at")],
                             ["Look at Orion.\nThe belt is visible.", "Rigel is bright.", "I see it."])
            at = conn.execute("""
                SELECT at FROM msg_meta AS m LEFT JOIN facts AS f USING (peer, msg) WHERE f.id IS NULL
            """).fetchone()[0]
            self.assertEqual(at, datetime(2026, 12, 31, 23, 3, 41, tzinfo=timezone.utc).timestamp())

    def test_mbox_auto_import_preserves_thread_and_direct_edges(self):
        source = FIXTURES / "email-demo.mbox"
        expected = {"people": 4, "chats": 2, "messages": 5}
        self.assertEqual(self.import_file(source), expected)
        self.assertEqual(self.import_file(source, "--format", "mbox"), expected)
        digest = hashlib.sha256(b"mbox:alice@example.invalid").digest()
        alice = int.from_bytes(digest[:8], "big") & ((1 << 62) - 1)
        with closing(connect(self.db, readonly=True)) as conn:
            people = dict(conn.execute("SELECT id, display_name FROM persons"))
            self.assertEqual(set(people.values()), {"Alice", "Bob", "Charlie", "Dana"})
            self.assertEqual(people[alice], "Alice")
            chats = dict(conn.execute("SELECT title, kind FROM chats"))
            self.assertEqual(chats, {"Saturn watch": "user", "Perseid watch": "group"})
            self.assertEqual([tuple(row) for row in conn.execute("""
                SELECT c.title, r.kind, r.interactions
                FROM relations AS r JOIN chats AS c ON c.container = r.container
                ORDER BY c.title
            """)], [("Perseid watch", "reply", 2), ("Saturn watch", "direct", 2)])
            self.assertEqual([tuple(row) for row in conn.execute("""
                SELECT c.title, author.display_name, parent.display_name
                FROM msg_meta AS m
                JOIN msg_meta AS p ON p.peer = m.peer AND p.msg = m.reply_to
                JOIN persons AS author ON author.id = m.sender
                JOIN persons AS parent ON parent.id = p.sender
                JOIN chats AS c ON c.container = m.peer
                ORDER BY m.at
            """)], [("Saturn watch", "Bob", "Alice"), ("Perseid watch", "Dana", "Charlie"),
                    ("Perseid watch", "Charlie", "Dana")])
            self.assertEqual(conn.execute("SELECT value FROM facts ORDER BY observed_at LIMIT 1 OFFSET 1")
                             .fetchone()[0], "I aligned the telescope with Vega.\nSaturn’s rings are visible.")
            self.assertEqual(conn.execute("SELECT first_seen FROM persons WHERE id = ?", (alice,)).fetchone()[0],
                             datetime(2026, 8, 14, 21, tzinfo=timezone.utc).timestamp())
            keys = [row[0] for row in conn.execute("SELECT container FROM chats")]
            self.assertTrue(all(key.startswith("mbox:") and "@" not in key for key in keys))

    def test_mbox_falls_back_to_subject_or_participants_and_skips_invalid_records(self):
        from people_graph_mcp.importers import load_chats

        stamp = "Fri, 14 Aug 2026 21:00:00 +0000"
        alice, bob = "alice@example.invalid", "bob@example.invalid"
        source = self.root / "fallback.mbox"
        records = [
            (alice, bob, stamp, "  Star  charts", "x" * 300),
            (bob, alice, stamp, "fWD: Re: STAR charts", "Reply about star charts."),
            (alice, bob, stamp, "", "The weather cleared."),
            (bob, alice, stamp, "", "I can see the Moon."),
            ("invalid-address", alice, stamp, "", "Skip invalid From."),
            ("", alice, stamp, "", "Skip missing From."),
            (alice, bob, "not a timestamp", "", "Skip invalid Date."),
        ]
        source.write_text("".join(
            f"From {alice} Fri Aug 14 21:00:00 2026\nFrom: {sender}\nTo: {target}\n"
            f"Date: {date}\nSubject: {subject}\n\n{body}\n\n"
            for sender, target, date, subject, body in records
        ), encoding="ascii")
        chats = load_chats(source)
        self.assertEqual([chat.kind for chat in chats], ["user", "user"])
        self.assertEqual([len(chat.messages) for chat in chats], [2, 2])
        self.assertEqual(chats[0].messages[0].name, "alice")
        self.assertEqual(chats[0].messages[0].text, "x" * 280)
        self.assertEqual(chats[1].messages[1].text, "I can see the Moon.")

    def test_mbox_fallback_threads_keep_same_subject_for_distinct_participants(self):
        from people_graph_mcp.importers import load_chats

        source = self.root / "invoices.mbox"
        records = [
            ("alice", "bob", "Invoice", "Bcc: blind@example.invalid\n"),
            ("bob", "alice", "Re: INVOICE", ""),
            ("alice", "carol", "Invoice", ""),
            ("carol", "alice", "Invoice", ""),
            ("alice", "bob", "Invoice", "Cc: carol@example.invalid\n"),
        ]
        source.write_text("".join(
            f"From {sender}@example.invalid Fri Aug 14 21:00:00 2026\n"
            f"From: {sender}@example.invalid\nTo: {target}@example.invalid\n{extra}"
            f"Date: Fri, 14 Aug 2026 21:00:00 +0000\nSubject: {subject}\n\nBody\n\n"
            for sender, target, subject, extra in records
        ), encoding="ascii")
        chats = load_chats(source)
        self.assertEqual([[message.name for message in chat.messages] for chat in chats],
                         [["alice", "bob"], ["alice", "carol"], ["alice"]])

    def test_missing_mbox_fails_without_creating_a_file_or_database(self):
        source = self.root / "missing.mbox"
        result = self.run_cli("export_scan", source, "--db", self.db, "--quiet")
        self.assertEqual((result.returncode, result.stdout), (1, ""))
        self.assertIn("Cannot read export", result.stderr)
        self.assertNotIn(str(source), result.stderr)
        self.assertEqual(list(self.root.iterdir()), [])

    def test_mbox_decodes_plain_text_with_unusable_mime_charset(self):
        source = self.root / "charset.mbox"
        source.write_text(
            "From alice@example.invalid Fri Aug 14 21:00:00 2026\n"
            "From: alice@example.invalid\nDate: Fri, 14 Aug 2026 21:00:00 +0000\n"
            "Content-Type: text/plain; charset=idna\nContent-Transfer-Encoding: quoted-printable\n"
            "\nCrater=FF\n\n", encoding="ascii",
        )
        self.assertEqual(self.import_file(source), {"people": 1, "chats": 1, "messages": 1})
        with closing(connect(self.db, readonly=True)) as conn:
            self.assertEqual(conn.execute("SELECT value FROM facts").fetchone()[0], "Crater\ufffd")

    def import_example_with_hidden_chat(self):
        visible = {"chat_id": "visible", "chat_type": "user", "chat_title": "Moon | sky", "date": 10}
        self.import_file(self.jsonl([
            {**visible, "sender_id": 1, "sender_name": "Alice"},
            {**visible, "sender_id": 2, "sender_name": 'Bob "[[alias]]"\n---',
             "text": "---\n<script>alert(1)</script>\n![[Injected]]\n# observable"},
            {**visible, "chat_id": "second", "chat_type": "group", "sender_id": 4, "sender_name": "Dana",
             "msg_id": 1},
            {**visible, "chat_id": "second", "chat_type": "group", "sender_id": 1, "sender_name": "Alice",
             "reply_to": 1},
            {**visible, "chat_id": "hidden-key", "chat_title": "HiddenTitle", "date": 20000000000,
             "sender_id": 1, "sender_name": "HiddenAlias", "text": "HiddenQuote"},
            {**visible, "chat_id": "hidden-key", "date": 20000000000,
             "sender_id": 3, "sender_name": "HiddenPerson", "text": "HiddenOtherQuote"},
        ]))

    def test_json_readonly_export_and_allow_list(self):
        self.import_example_with_hidden_chat()
        before = self.db.read_bytes()
        out = self.root / "graph.json"
        result = self.export("json", out)
        self.assertEqual((result.returncode, result.stdout), (0, ""), result.stderr)
        full = json.loads(out.read_text(encoding="utf-8"))
        self.assertEqual(len(full["nodes"]), 4)
        self.assertEqual(len(full["edges"]), 3)
        self.assertEqual(full["edges"][0]["score"], 0)
        result = self.export("json", "-", "--allow-chat", "jsonl:visible", "--allow-chat", "jsonl:second")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertNotIn("Hidden", result.stdout)
        self.assertNotIn("hidden-key", result.stdout)
        graph = json.loads(result.stdout)
        self.assertEqual({node["id"] for node in graph["nodes"]}, {1, 2, 4})
        self.assertEqual({node["display_name"] for node in graph["nodes"]}, {"User 1", "User 2", "User 4"})
        self.assertEqual(graph["nodes"][0]["last_seen"], 10)
        self.assertEqual([(edge["chat_key"], edge["kind"], edge["score"]) for edge in graph["edges"]],
                         [("jsonl:visible", "direct", 2.0), ("jsonl:second", "reply", 1.0)])
        self.assertEqual(len(graph["portraits"]), 3)
        self.assertEqual(self.db.read_bytes(), before)

    def test_markdown_frontmatter_wikilinks_and_safe_quotes(self):
        self.import_example_with_hidden_chat()
        out = self.root / "notes"
        out.mkdir()
        existing = out / "unrelated.md"
        existing.write_text("# Existing note", encoding="utf-8")
        result = self.export("markdown", out)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(existing.read_text(encoding="utf-8"), "# Existing note")
        cards = sorted(file for file in out.glob("*.md") if file.name not in ("index.md", existing.name))
        self.assertEqual(len(cards), 4)
        by_id = {int(p.stem.rsplit("-", 1)[1]): p for p in cards}
        bob = by_id[2].read_text(encoding="utf-8")
        self.assertTrue(bob.startswith('---\nid: "2"\n'))
        self.assertEqual(bob.splitlines().count("---"), 2)
        self.assertEqual(json.loads(bob.splitlines()[2].removeprefix("display_name: ")), 'Bob "[[alias]]"\n---')
        self.assertNotIn("[[alias]]", bob)
        self.assertIn(f"[[{by_id[1].stem}]]", bob)
        self.assertIn(r"Moon \| sky", bob)
        self.assertIn(r"> \# observable", bob)
        self.assertNotIn("<script>", bob)
        self.assertNotIn("![[Injected]]", bob)

    def test_markdown_allow_list_limits_files_index_and_card_evidence(self):
        self.import_example_with_hidden_chat()
        out = self.root / "notes"
        result = self.export("markdown", out, "--allow-chat", "jsonl:visible")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual({file.name for file in out.iterdir()}, {"index.md", "user-1-1.md", "user-2-2.md"})
        index = (out / "index.md").read_text(encoding="utf-8")
        self.assertIn("[[user-1-1]] · User 1 (1 connection)", index)
        self.assertIn("[[user-2-2]] · User 2 (1 connection)", index)
        exported = "\n".join(file.read_text(encoding="utf-8") for file in out.iterdir())
        self.assertNotIn("Hidden", exported)
        self.assertNotIn("hidden-key", exported)

    def test_graphml_keys_and_filtered_endpoints(self):
        self.import_example_with_hidden_chat()
        out = self.root / "graph.graphml"
        result = self.export("graphml", out, "--allow-chat", "jsonl:visible")
        self.assertEqual(result.returncode, 0, result.stderr)
        xml = out.read_text(encoding="utf-8")
        self.assertNotIn("Hidden", xml)
        self.assertNotIn("hidden-key", xml)
        root = ET.fromstring(xml)
        keys = {key.get("id"): key.get("attr.name") for key in root.findall("g:key", NS)}
        self.assertEqual(set(keys.values()), {"display_name", "first_seen", "last_seen",
                                             "chat_key", "kind", "interactions", "score", "last_at"})
        nodes = {node.get("id") for node in root.findall("g:graph/g:node", NS)}
        self.assertEqual(len(nodes), 2)
        edge, = root.findall("g:graph/g:edge", NS)
        self.assertEqual({edge.get("source"), edge.get("target")}, nodes)
        self.assertEqual({keys[tag.get("key")]: tag.text for tag in edge}, {
            "chat_key": "jsonl:visible", "kind": "direct", "interactions": "2",
            "score": "2.0", "last_at": "10.0",
        })

    def test_jgf_v2_and_allow_list(self):
        self.import_example_with_hidden_chat()
        full = self.export("jgf")
        self.assertEqual(full.returncode, 0, full.stderr)
        self.assertEqual(json.loads(full.stdout)["graph"]["nodes"]["1"]["label"], "HiddenAlias")
        result = self.export("jgf", "-", "--allow-chat", "jsonl:visible", "--allow-chat", "jsonl:second")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertNotIn("Hidden", result.stdout)
        self.assertNotIn("hidden-key", result.stdout)
        payload = json.loads(result.stdout)
        self.assertEqual(set(payload), {"graph"})
        graph = payload["graph"]
        self.assertEqual(set(graph), {"directed", "type", "label", "nodes", "edges"})
        self.assertIs(graph["directed"], False)
        self.assertEqual(graph["type"], "people-interaction-graph")
        self.assertIsInstance(graph["label"], str)
        self.assertEqual(graph["nodes"], {
            pid: {"label": f"User {pid}", "metadata": {"first_seen": 10.0, "last_seen": 10.0}}
            for pid in ("1", "2", "4")
        })
        self.assertEqual(graph["edges"], [
            {"source": "1", "target": "2", "relation": "direct",
             "metadata": {"chat_key": "jsonl:visible", "interactions": 2, "score": 2.0, "last_at": 10.0}},
            {"source": "1", "target": "4", "relation": "reply",
             "metadata": {"chat_key": "jsonl:second", "interactions": 1, "score": 1.0, "last_at": 10.0}},
        ])

    def test_gexf_12_weights_attributes_and_allow_list(self):
        self.import_example_with_hidden_chat()
        out = self.root / "scoped.gexf"
        result = self.export("gexf", out, "--allow-chat", "jsonl:visible")
        self.assertEqual((result.returncode, result.stdout), (0, ""), result.stderr)
        xml = out.read_text(encoding="utf-8")
        self.assertNotIn("Hidden", xml)
        self.assertNotIn("hidden-key", xml)
        root = ET.fromstring(xml)
        self.assertEqual(root.tag, "{http://www.gexf.net/1.2draft}gexf")
        self.assertEqual(root.get("version"), "1.2")
        graph = root.find("g:graph", GEXF_NS)
        self.assertEqual((graph.get("mode"), graph.get("defaultedgetype")), ("static", "undirected"))
        keys = {
            group.get("class"): {attr.get("id"): attr.get("title") for attr in group}
            for group in graph.findall("g:attributes", GEXF_NS)
        }
        self.assertEqual(set(keys["node"].values()), {"first_seen", "last_seen"})
        self.assertEqual(set(keys["edge"].values()), {"chat_key", "kind", "interactions", "last_at"})
        nodes = graph.findall("g:nodes/g:node", GEXF_NS)
        self.assertEqual({node.get("label") for node in nodes}, {"User 1", "User 2"})
        for node in nodes:
            self.assertEqual({keys["node"][tag.get("for")]: tag.get("value")
                              for tag in node.findall("g:attvalues/g:attvalue", GEXF_NS)},
                             {"first_seen": "10.0", "last_seen": "10.0"})
        edge, = graph.findall("g:edges/g:edge", GEXF_NS)
        self.assertEqual({edge.get("source"), edge.get("target")}, {node.get("id") for node in nodes})
        self.assertEqual(float(edge.get("weight")), 2.0)
        self.assertEqual({keys["edge"][tag.get("for")]: tag.get("value")
                          for tag in edge.findall("g:attvalues/g:attvalue", GEXF_NS)},
                         {"chat_key": "jsonl:visible", "kind": "direct", "interactions": "2", "last_at": "10.0"})

    def test_unknown_allow_list_exports_empty_graph(self):
        self.import_file(FIXTURE)
        result = self.export("json", "-", "--allow-chat", "no-such-chat")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout), {"nodes": [], "edges": [], "portraits": []})

    def test_refuses_db_and_sidecar_destinations_and_hard_link(self):
        self.import_file(FIXTURE)
        before = self.db.read_bytes()
        alias = self.root / "linked.json"
        os.link(self.db, alias)
        sidecars = [Path(f"{self.db}{suffix}") for suffix in ("-wal", "-shm", "-journal")]
        for out in (self.db, alias, *sidecars, sidecars[0] / "nested"):
            for fmt in ("json", "graphml", "markdown"):
                with self.subTest(out=out.name, fmt=fmt):
                    result = self.export(fmt, out)
                    self.assertEqual((result.returncode, result.stdout), (1, ""))
                    self.assertIn("SQLite", result.stderr)
        self.assertEqual(self.db.read_bytes(), before)
        self.assertEqual(set(self.root.iterdir()), {self.db, alias})

    def test_filtered_markdown_refuses_stale_notes_in_destination(self):
        self.import_example_with_hidden_chat()
        out = self.root / "notes"
        result = self.export("markdown", out)
        self.assertEqual(result.returncode, 0, result.stderr)
        result = self.export("markdown", out, "--allow-chat", "jsonl:visible")
        self.assertEqual((result.returncode, result.stdout), (1, ""))
        self.assertIn("empty", result.stderr)
