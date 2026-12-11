import copy
import errno
import json
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from contextlib import closing, contextmanager, redirect_stderr, redirect_stdout
from io import StringIO
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from tests import FIXTURE, ROOT

from people_graph_mcp.closeness import TAU, decay
from people_graph_mcp.export_scan import import_export, main
from people_graph_mcp.importers import load_chats
from people_graph_mcp.people_store import connect, import_transaction
from people_graph_mcp.telegram_export import ExportError, load


class ImportTests(unittest.TestCase):
    def setUp(self):
        self.conn = connect(":memory:")
        self.addCleanup(self.conn.close)
        self.data = load(FIXTURE)

    def test_import_materializes_senders_and_stable_source_keys(self):
        self.assertEqual(import_export(self.conn, self.data),
                         {"people": 4, "chats": 2, "messages": 6})
        self.assertEqual(
            [tuple(row) for row in self.conn.execute("SELECT id, display_name FROM persons ORDER BY id")],
            [(1, "Alice"), (2, "Bob"), (3, "Charlie"), (4, "Dana")],
        )
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM msg_meta WHERE msg=1").fetchone()[0], 2)
        quote = self.conn.execute(
            "SELECT value FROM facts WHERE subject_id=2 AND msg=2"
        ).fetchone()[0]
        self.assertEqual(quote, "I can bring the telescope.")

    def test_reimport_replaces_snapshot_and_prunes_stale_evidence(self):
        self.assertEqual(import_export(self.conn, self.data), import_export(self.conn, self.data, replace=True))
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM facts").fetchone()[0], 6)
        single_chat = self.data["chats"]["list"][0]
        self.assertEqual(import_export(self.conn, single_chat, replace=True),
                         {"people": 2, "chats": 1, "messages": 3})
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM relations WHERE kind='reply'").fetchone()[0], 0)
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM facts").fetchone()[0], 3)

    def test_accumulating_overlapping_archives_preserves_counts_and_newer_edits(self):
        counts = import_export(self.conn, self.data)
        direct_score = self.conn.execute("SELECT score FROM relations WHERE kind='direct'").fetchone()[0]
        group = self.data["chats"]["list"][1]
        first = group["messages"][0]
        previous_max = self.conn.execute("SELECT MAX(at) FROM msg_meta").fetchone()[0]
        later = int(previous_max + TAU)
        update = {**group, "messages": [
            {**first, "text": "Updated excerpt", "edited_unixtime": first["date_unixtime"]},
            {**group["messages"][1], "id": 100, "date_unixtime": later, "reply_to_message_id": None,
             "from": "Renamed Charlie", "text": "Later excerpt"},
        ]}
        import_export(self.conn, update)
        self.assertAlmostEqual(self.conn.execute("SELECT score FROM relations WHERE kind='direct'").fetchone()[0],
                               direct_score * decay(previous_max, later))
        tables = ("persons", "chats", "msg_meta", "facts", "names", "membership", "relations")
        before = {table: self.conn.execute(f"SELECT * FROM {table} ORDER BY 1, 2").fetchall() for table in tables}
        self.assertEqual(import_export(self.conn, self.data), counts)
        for table, rows in before.items():
            self.assertEqual(self.conn.execute(f"SELECT * FROM {table} ORDER BY 1, 2").fetchall(), rows, table)
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM msg_meta").fetchone()[0], 7)
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM facts").fetchone()[0], 7)
        self.assertEqual(self.conn.execute("SELECT SUM(n) FROM names").fetchone()[0], 7)
        self.assertEqual(self.conn.execute("SELECT SUM(messages) FROM membership").fetchone()[0], 7)
        self.assertEqual(self.conn.execute("SELECT SUM(interactions) FROM relations").fetchone()[0], 4)
        self.assertEqual(tuple(self.conn.execute("SELECT display_name, last_seen FROM persons WHERE id=3").fetchone()),
                         ("Renamed Charlie", later))
        self.assertEqual([row[0] for row in self.conn.execute(
            "SELECT value FROM facts_fts WHERE facts_fts MATCH 'Updated'"
        )], ["Updated excerpt"])

    def test_cross_archive_reply_resolves_in_the_combined_chat(self):
        chat = self.data["chats"]["list"][1]
        first, reply = chat["messages"][:2]
        import_export(self.conn, {**chat, "messages": [first]})
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM relations").fetchone()[0], 0)
        import_export(self.conn, {**chat, "messages": [reply]})
        self.assertEqual(tuple(self.conn.execute("""
            SELECT source, target, kind, interactions, score, last_at FROM relations
        """).fetchone()), (2, 3, "reply", 1, 1.0, float(reply["date_unixtime"])))

    def test_replacing_or_removing_excerpt_rebuilds_fts_without_duplicate_aliases(self):
        chat = self.data["chats"]["list"][1]
        first = chat["messages"][0]
        for changes in ({"text": "SearchableProbe"}, {"text": "", "text_entities": [], "from": "New Alias"}):
            import_export(self.conn, {**chat, "messages": [{**first, **changes}]})
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM facts").fetchone()[0], 0)
        self.assertEqual(self.conn.execute(
            "SELECT COUNT(*) FROM facts_fts WHERE facts_fts MATCH 'SearchableProbe'"
        ).fetchone()[0], 0)
        self.assertEqual(tuple(self.conn.execute("SELECT name, n FROM names").fetchone()), ("New Alias", 1))

    def test_rejects_malformed_export_without_changing_snapshot(self):
        import_export(self.conn, self.data)
        broken = copy.deepcopy(self.data)
        broken["chats"]["list"][1]["messages"] = None
        with self.assertRaises(ExportError):
            import_export(self.conn, broken)
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM facts").fetchone()[0], 6)

    def test_rejects_unidentifiable_archive(self):
        with self.assertRaises(ExportError):
            import_export(self.conn, {"contacts": {"list": []}})
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM persons").fetchone()[0], 0)

    def test_partial_group_does_not_infer_edges_for_missing_reply_targets(self):
        chat = self.data["chats"]["list"][1]
        chat["messages"] = chat["messages"][1:3]
        self.assertEqual(import_export(self.conn, chat), {"people": 2, "chats": 1, "messages": 2})
        self.assertEqual([tuple(row) for row in self.conn.execute(
            "SELECT msg, reply_to FROM msg_meta ORDER BY msg")], [(2, 1), (3, None)])
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM relations").fetchone()[0], 0)

    def test_edited_messages_use_original_timestamp_and_current_text(self):
        chat = self.data["chats"]["list"][1]
        first, second = chat["messages"][:2]
        first.update(edited="2027-01-16T00:00:00", edited_unixtime="1800100000", text="Edited first")
        second.update(edited={"unexpected": True}, edited_unixtime=[], text="Edited second")
        import_export(self.conn, chat)
        self.assertEqual([tuple(row) for row in self.conn.execute(
            "SELECT value, observed_at FROM facts ORDER BY msg LIMIT 2"
        )], [("Edited first", 1800000600), ("Edited second", 1800001200)])

    def test_rich_text_ignores_invalid_pieces_and_falls_back_to_entities(self):
        chat = self.data["chats"]["list"][1]
        first, second, third = chat["messages"][:3]
        first.update(text=["Rich ", None, 123, {"text": False}, {}, {"text": "text"}],
                     text_entities=[{"text": "Unused"}])
        second.update(text=[None, 42, {}], text_entities=[None, "Ignored", {"text": 4},
                                                             {"text": "Entity "}, {"text": "fallback"}])
        third.update(text="   ", text_entities=[{"text": "Whitespace fallback"}])
        import_export(self.conn, chat)
        self.assertEqual([row[0] for row in self.conn.execute("SELECT value FROM facts ORDER BY msg")],
                         ["Rich text", "Entity fallback", "Whitespace fallback"])

    def test_excludes_deleted_service_forwarded_and_bot_messages(self):
        chat = self.data["chats"]["list"][0]
        for msg, flags in [(8, {"type": "deleted"}), (9, {"type": "service"}),
                           (10, {"via_bot": "@synthetic_bot"}), (11, {"deleted": True})]:
            chat["messages"].append({**chat["messages"][0], "id": msg, **flags})
        self.assertEqual(import_export(self.conn, chat)["messages"], 3)
        self.assertEqual([row[0] for row in self.conn.execute("SELECT msg FROM msg_meta ORDER BY msg")],
                         [1, 2, 3])

    def test_duplicate_peer_ids_are_rejected_after_normalization(self):
        group = self.data["chats"]["list"][1]
        self.data["chats"]["list"].append({**group, "id": -group["id"]})
        with self.assertRaisesRegex(ExportError, "Duplicate chat id"):
            import_export(self.conn, self.data)

    def test_name_observations_keep_alias_counts_ranges_and_latest_display_name(self):
        chat = self.data["chats"]["list"][0]
        chat["messages"] = [
            {**chat["messages"][0], "id": msg, "from": name, "date_unixtime": at}
            for msg, name, at in [(1, "zeta", 500), (2, "Beta", 300), (3, "beta", 500),
                                  (4, "BETA", 400), (5, "Alias", 200)]
        ]
        import_export(self.conn, chat)
        person = self.conn.execute("SELECT id, display_name, first_seen, last_seen FROM persons").fetchone()
        self.assertEqual(tuple(person), (1, "beta", 200, 500))
        aliases = self.conn.execute("SELECT name, norm, first_seen, last_seen, n FROM names ORDER BY norm")
        self.assertEqual([tuple(row) for row in aliases], [
            ("Alias", "alias", 200, 200, 1), ("BETA", "beta", 300, 500, 3), ("zeta", "zeta", 500, 500, 1),
        ])

    def test_write_failure_rolls_back_previous_snapshot_and_index(self):
        import_export(self.conn, self.data)
        self.conn.execute("""
            CREATE TEMP TRIGGER reject_synthetic_sender BEFORE INSERT ON persons
            WHEN NEW.id = 7 BEGIN SELECT RAISE(ABORT, 'synthetic write failure'); END
        """)
        before = self.conn.execute("SELECT id, subject_id, value FROM facts ORDER BY id").fetchall()
        before_index = self.conn.execute(
            "SELECT rowid FROM facts_fts WHERE facts_fts MATCH 'Saturn' ORDER BY rowid"
        ).fetchall()
        chat = self.data["chats"]["list"][1]
        new_message = {**chat["messages"][0], "id": 100, "from_id": "user7"}
        with self.assertRaises(sqlite3.IntegrityError):
            import_export(self.conn, {**chat, "name": "Changed title", "messages": [new_message]})
        self.assertEqual(self.conn.execute("SELECT id, subject_id, value FROM facts ORDER BY id").fetchall(), before)
        self.assertEqual(self.conn.execute(
            "SELECT rowid FROM facts_fts WHERE facts_fts MATCH 'Saturn' ORDER BY rowid"
        ).fetchall(), before_index)

    def run_cli(self, *args):
        return subprocess.run(
            [sys.executable, "-B", "-m", "people_graph_mcp.export_scan", *map(str, args)],
            cwd=ROOT / "src", capture_output=True, encoding="utf-8", timeout=10,
        )

    def test_import_cli_creates_parent_and_standalone_database(self):
        with tempfile.TemporaryDirectory() as directory:
            database = Path(directory) / "nested" / "demo-people.db"
            result = self.run_cli(FIXTURE, "--db", database)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(json.loads(result.stdout), {"people": 4, "chats": 2, "messages": 6})
            self.assertIn("Parsed 2 chats", result.stderr)
            self.assertNotIn("Alice", result.stderr)
            conn = connect(database, readonly=True)
            try:
                self.assertEqual(conn.execute("SELECT COUNT(*) FROM facts").fetchone()[0], 6)
            finally:
                conn.close()

    def test_import_cli_counts_mixed_chat_types_and_quiet_suppresses_status(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            export = root / "synthetic.json"
            database = root / "synthetic.db"
            skipped = [{"type": kind, "name": "Synthetic private title"} for kind in
                       ("channel", "private_channel", "public_channel", "bot_chat", "bot_chat",
                        "saved_messages", "untrusted type\nwith text")]
            self.data["chats"]["list"].extend(skipped)
            export.write_text(json.dumps(self.data), encoding="utf-8")
            result = self.run_cli(export, "--db", database)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(json.loads(result.stdout), {"people": 4, "chats": 2, "messages": 6})
            self.assertIn("bot_chat=2, channel=1, other=1, private_channel=1, public_channel=1, "
                          "saved_messages=1", result.stderr)
            self.assertNotIn("Synthetic private title", result.stderr)
            self.assertNotIn("untrusted type", result.stderr)
            quiet = self.run_cli(export, "--db", database, "--quiet")
            self.assertEqual((quiet.returncode, quiet.stdout, quiet.stderr), (0, result.stdout, ""))
            export.write_text(json.dumps({"chats": {"list": skipped}}), encoding="utf-8")
            failure = self.run_cli(export, "--db", database, "--quiet")
            self.assertEqual((failure.returncode, failure.stdout), (1, ""))
            self.assertIn("bot_chat=2", failure.stderr)
            self.assertNotIn("Synthetic private title", failure.stderr)

    def test_import_cli_rejects_same_file_without_modifying_export(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            export = root / "synthetic.json"
            export.write_bytes(FIXTURE.read_bytes())
            result = self.run_cli(export, "--db", root / ".." / root.name / export.name)
            self.assertEqual((result.returncode, result.stdout), (1, ""))
            self.assertIn("different files", result.stderr)
            self.assertNotIn(str(export), result.stderr)
            self.assertEqual(export.read_bytes(), FIXTURE.read_bytes())

    def test_import_cli_preserves_export_named_like_database_sidecar(self):
        source = FIXTURE.read_bytes()
        for suffix in ("-journal", "-wal", "-shm"):
            with self.subTest(suffix=suffix), tempfile.TemporaryDirectory() as directory:
                database = Path(directory) / "synthetic.db"
                initial = self.run_cli(FIXTURE, "--db", database, "--quiet")
                self.assertEqual(initial.returncode, 0, initial.stderr)
                previous = database.read_bytes()
                export = Path(f"{database}{suffix}")
                export.write_bytes(source)
                result = self.run_cli(export, "--db", database, "--quiet")
                self.assertEqual((result.returncode, result.stdout), (1, ""))
                self.assertIn("SQLite sidecar", result.stderr)
                self.assertEqual(export.read_bytes(), source)
                self.assertEqual(database.read_bytes(), previous)

    def test_import_cli_validates_export_before_creating_database(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            export = root / "synthetic.json"
            database = root / "nested" / "synthetic.db"
            for content in ('{"chats": ', "", '{"chats": {"list": []}}'):
                with self.subTest(content=content):
                    export.write_text(content, encoding="utf-8")
                    result = self.run_cli(export, "--db", database, "--quiet")
                    self.assertEqual((result.returncode, result.stdout), (1, ""))
                    self.assertNotIn(str(export), result.stderr)
                    self.assertFalse(database.parent.exists())

    def test_streams_multichat_and_single_chat_with_split_tokens_and_bom(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "export.json"
            original = self.data["chats"]["list"][0]
            messages = [
                {**original["messages"][0], "text": 'Небо, "комета" \\ [!] ' * 60},
                *original["messages"][1:],
            ]
            # Place the messages before the metadata and put unrelated nested data after the chats.
            single = {"messages": messages, **{k: v for k, v in original.items() if k != "messages"}}
            multi = {"chats": {"list": [single, self.data["chats"]["list"][1], {"type": "bot_chat"}]},
                     "ignored": [{"text": 'braces: } ] \\"'}]}
            for name, data, count in (("single", single, 3), ("multi", multi, 6)):
                with self.subTest(name=name), patch("people_graph_mcp.telegram_export._CHUNK_SIZE", 11):
                    path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8-sig")
                    with redirect_stdout(StringIO()) as output:
                        main([str(path), "--db", str(path.with_suffix(f".{name}.db")), "--quiet"])
                    self.assertEqual(json.loads(output.getvalue())["messages"], count)
                    parsed = load_chats(path)
                    self.assertEqual(parsed[0].messages[0].text, messages[0]["text"].strip()[:280])

    def test_streams_large_single_chat_inside_multichat_export(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            export, database = root / "large.json", root / "people.db"
            base = self.data["chats"]["list"][1]["messages"][1]
            with export.open("w", encoding="utf-8") as handle:
                handle.write('{"chats":{"list":[{"messages":[')
                for msg in range(1, 6001):
                    if msg != 1:
                        handle.write(",")
                    json.dump({**base, "id": msg, "text": "synthetic " * 120}, handle)
                handle.write('],"id":456,"type":"private_group"},')
                json.dump(self.data["chats"]["list"][0], handle)
                handle.write("]}}")
            result = self.run_cli(export, "--db", database, "--quiet")
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(json.loads(result.stdout), {"people": 3, "chats": 2, "messages": 6003})

    def test_cli_replace_and_late_invalid_input_leave_atomic_snapshots(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            export, database = root / "new.json", root / "people.db"
            initial = self.run_cli(FIXTURE, "--db", database, "--quiet")
            self.assertEqual(initial.returncode, 0, initial.stderr)
            previous = database.read_bytes()
            single, group, *_ = self.data["chats"]["list"]
            valid = json.dumps(single)
            for content in (
                valid.encode() + b" trailing",
                valid.encode() + b"\xff",
                json.dumps({"chats": {"list": [single, {**group, "messages": None}]}}).encode(),
                json.dumps({"chats": {"list": [
                    single, {**group, "messages": [group["messages"][0]] * 2}
                ]}}).encode(),
            ):
                with self.subTest(content=content[-80:]):
                    export.write_bytes(content)
                    failure = self.run_cli(export, "--db", database, "--replace", "--quiet")
                    self.assertEqual((failure.returncode, failure.stdout), (1, ""))
                    self.assertEqual(database.read_bytes(), previous)
            export.write_text(valid, encoding="utf-8")
            result = self.run_cli(export, "--db", database, "--replace", "--quiet")
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(json.loads(result.stdout), {"people": 2, "chats": 1, "messages": 3})
            with closing(connect(database, readonly=True)) as conn:
                self.assertEqual(conn.execute("SELECT COUNT(*) FROM msg_meta").fetchone()[0], 3)

    def test_import_cli_preserves_missing_or_empty_database_on_transaction_failure(self):
        # JSON can decode an escaped lone surrogate, but SQLite cannot bind it as UTF-8.
        self.data["chats"]["list"][0]["messages"][0]["text"] = "\ud800"
        for exists in (False, True):
            with self.subTest(existing_empty_file=exists), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                export = root / "synthetic.json"
                export.write_text(json.dumps(self.data), encoding="utf-8")
                database = root / "synthetic.db"
                if exists:
                    database.touch()
                result = self.run_cli(export, "--db", database, "--quiet")
                self.assertEqual((result.returncode, result.stdout), (1, ""))
                expected = {export, database} if exists else {export}
                self.assertEqual(set(root.iterdir()), expected)
                if exists:
                    self.assertEqual(database.stat().st_size, 0)
                    retry = self.run_cli(FIXTURE, "--db", database, "--quiet")
                    self.assertEqual(retry.returncode, 0, retry.stderr)

    def test_import_cli_creates_database_when_hard_links_are_unavailable(self):
        for code in sorted({errno.EPERM, errno.ENOTSUP, errno.EOPNOTSUPP}):
            with self.subTest(errno=code), tempfile.TemporaryDirectory() as directory:
                database = Path(directory) / "synthetic.db"
                posix = SimpleNamespace(name="posix", link=Mock(side_effect=OSError(code, "Synthetic link failure")))
                with patch("people_graph_mcp.export_scan.os", posix), redirect_stdout(StringIO()) as output:
                    main([str(FIXTURE), "--db", str(database), "--quiet"])
                self.assertEqual(json.loads(output.getvalue()), {"people": 4, "chats": 2, "messages": 6})
                self.assertEqual(list(database.parent.iterdir()), [database])
                with closing(connect(database, readonly=True)) as conn:
                    self.assertEqual(conn.execute("SELECT COUNT(*) FROM facts").fetchone()[0], 6)

    def test_import_cli_fallback_keeps_a_concurrently_created_database(self):
        with tempfile.TemporaryDirectory() as directory:
            database = (Path(directory) / "synthetic.db").resolve()
            open_path = Path.open

            def open_after_concurrent_create(path, mode="r", *args, **kwargs):
                if path == database and mode == "xb":
                    with closing(connect(database)) as conn:
                        import_export(conn, self.data["chats"]["list"][0])
                        conn.execute("CREATE TABLE synthetic_marker (id INTEGER)")
                        conn.execute("INSERT INTO synthetic_marker VALUES (42)")
                return open_path(path, mode, *args, **kwargs)

            posix = SimpleNamespace(name="posix", link=Mock(side_effect=OSError(errno.ENOTSUP, "No hard links")))
            with patch("people_graph_mcp.export_scan.os", posix), \
                    patch.object(Path, "open", open_after_concurrent_create), redirect_stdout(StringIO()):
                main([str(FIXTURE), "--db", str(database), "--quiet"])
            with closing(connect(database, readonly=True)) as conn:
                self.assertEqual(conn.execute("SELECT COUNT(*) FROM facts").fetchone()[0], 6)
                self.assertEqual(conn.execute("SELECT id FROM synthetic_marker").fetchone()[0], 42)

    def test_import_cli_cleans_up_exclusive_reservation_on_write_failure(self):
        with tempfile.TemporaryDirectory() as directory:
            database = (Path(directory) / "synthetic.db").resolve()

            @contextmanager
            def import_with_write_failure(path):
                with import_transaction(path) as conn:
                    if path == database:
                        conn.execute("""
                            CREATE TEMP TRIGGER fail_write BEFORE INSERT ON persons
                            BEGIN SELECT RAISE(ABORT, 'synthetic write failure'); END
                        """)
                    yield conn

            posix = SimpleNamespace(name="posix", link=Mock(side_effect=OSError(errno.EPERM, "No hard links")))
            with patch("people_graph_mcp.export_scan.os", posix), \
                    patch("people_graph_mcp.export_scan.import_transaction", import_with_write_failure), \
                    redirect_stderr(StringIO()), redirect_stdout(StringIO()) as output, \
                    self.assertRaises(SystemExit) as failure:
                main([str(FIXTURE), "--db", str(database), "--quiet"])
            self.assertEqual(failure.exception.code, 1)
            self.assertEqual(output.getvalue(), "")
            self.assertEqual(list(database.parent.iterdir()), [])

    def test_import_cli_version_and_argument_errors(self):
        from people_graph_mcp import __version__
        version = self.run_cli("--version")
        self.assertEqual((version.returncode, version.stdout.strip(), version.stderr), (0, __version__, ""))
        self.assertEqual(self.run_cli(FIXTURE).returncode, 2)
