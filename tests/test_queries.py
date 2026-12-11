import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path

from tests import FIXTURE

from people_graph_mcp.export_scan import import_export
from people_graph_mcp.graph import edge_evidence, graph
from people_graph_mcp.people_search import search
from people_graph_mcp.people_store import StoreError, connect
from people_graph_mcp.summary import portrait
from people_graph_mcp.telegram_export import load


class QueryTests(unittest.TestCase):
    def setUp(self):
        self.conn = connect(":memory:")
        self.addCleanup(self.conn.close)
        import_export(self.conn, load(FIXTURE))

    def test_fact_search_requires_all_terms_and_preserves_provenance(self):
        found = search(self.conn, "BRING Telescope", person_id=2)
        self.assertEqual(found["people"], [])
        self.assertEqual([(row["chat_key"], row["msg"], row["kind"]) for row in found["facts"]],
                         [("tg:2", 2, "message_excerpt")])
        self.assertEqual(search(self.conn, "telescope saturn")["facts"], [])

    def test_name_and_fact_queries_treat_syntax_as_text(self):
        self.assertEqual([p["display_name"] for p in search(self.conn, "bOB")["people"]], ["Bob"])
        self.assertEqual(search(self.conn, "\" OR *")["facts"], [])
        self.assertEqual(search(self.conn, "orbit atlas")["facts"], [])

    def test_search_filters_facts_by_chat_and_inclusive_utc_bounds(self):
        found = search(self.conn, "the", chat_key="tg:2",
                       since="2027-01-15T08:10:00Z", until=1800001200.0)
        self.assertCountEqual([(row["chat_key"], row["msg"]) for row in found["facts"]],
                              [("tg:2", 1), ("tg:2", 2)])
        self.assertEqual(search(self.conn, "Alice", chat_key="tg:-1")["people"], [])
        found = search(self.conn, "telescope", since="2027-01-15",
                       until="2027-01-15T08:10:00")
        self.assertEqual([row["msg"] for row in found["facts"]], [1])
        found = search(self.conn, "telescope", since=1800000600.5)
        self.assertEqual([row["msg"] for row in found["facts"]], [2])

    def test_search_cursor_is_bound_to_all_filters(self):
        args = {"query": "the", "chat_key": "tg:2", "since": 1800000600, "until": 1800001200}
        first = search(self.conn, **args, limit=1)
        cursor = first["next_cursor"]
        second = search(self.conn, **args, cursor=cursor, limit=1)
        self.assertEqual({row["msg"] for row in first["facts"] + second["facts"]}, {1, 2})
        self.assertEqual(second["people"], [])
        self.assertIsNone(second["next_cursor"])
        for change in ({"query": "telescope"}, {"person_id": 2}, {"chat_key": "tg:-1"},
                       {"since": 1800000601}, {"until": None}, {"allowed_chats": {"tg:2"}}):
            with self.subTest(change=change), self.assertRaisesRegex(ValueError, "^Invalid cursor$"):
                search(self.conn, **(args | change), cursor=cursor)
        with self.assertRaisesRegex(ValueError, "^Invalid cursor$"):
            search(self.conn, **args, cursor="%%%")

    def test_empty_allowed_chats_hide_all_query_results(self):
        scope = {"allowed_chats": frozenset()}
        self.assertEqual(search(self.conn, "Bob", **scope),
                         {"people": [], "facts": [], "next_cursor": None})
        self.assertEqual(graph(self.conn, **scope), {"nodes": [], "edges": []})
        self.assertIsNone(portrait(self.conn, 2, **scope))
        self.assertEqual(edge_evidence(self.conn, 1, 2, "tg:2", **scope),
                         {"edge": None, "evidence": []})

    def test_reply_evidence_keeps_message_metadata_when_excerpts_are_missing(self):
        data = load(FIXTURE)
        for message in data["chats"]["list"][1]["messages"][:2]:
            message["text"] = ""
        import_export(self.conn, data)
        evidence, = edge_evidence(self.conn, 2, 3, "tg:-1", kind="reply")["evidence"]
        self.assertEqual((evidence["msg"], evidence["sender"], evidence["excerpt"]), (2, 3, None))
        self.assertEqual((evidence["reply_to"], evidence["target_sender"], evidence["target_excerpt"]),
                         (1, 2, None))
        self.assertEqual(edge_evidence(self.conn, 2, 2, "tg:-1"), {"edge": None, "evidence": []})

    def test_portrait_contains_activity_and_cited_observations(self):
        card = portrait(self.conn, 3)
        self.assertEqual(card["person"]["display_name"], "Charlie")
        self.assertEqual(card["activity"][0]["messages"], 1)
        self.assertEqual(card["recent_facts"][0]["msg"], 2)
        self.assertIsNone(portrait(self.conn, 999))

    def test_graph_reports_observed_direct_and_reply_edges(self):
        focus = graph(self.conn, person_id=2)
        self.assertEqual({p["id"] for p in focus["nodes"]}, {1, 2, 3})
        self.assertEqual({(e["source"], e["target"], e["kind"], e["interactions"])
                          for e in focus["edges"]}, {(1, 2, "direct", 3), (2, 3, "reply", 1)})
        self.assertEqual([p["id"] for p in graph(self.conn, person_id=4)["nodes"]], [4])
        self.assertEqual(graph(self.conn, person_id=2, limit=1)["nodes"][0]["id"], 2)
        self.assertEqual(graph(self.conn, person_id=2, limit=1)["edges"], [])

    def test_store_foreign_keys_and_readonly_mode(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "demo # graph.db"
            with closing(connect(path)) as writable:
                import_export(writable, load(FIXTURE))
                self.assertEqual(writable.execute("PRAGMA foreign_key_check").fetchall(), [])
                with self.assertRaises(sqlite3.IntegrityError):
                    writable.execute("UPDATE facts SET subject_id=999")
            with closing(connect(path, readonly=True)) as readonly:
                self.assertEqual(len(search(readonly, "Alice")["people"]), 1)
                with self.assertRaises(sqlite3.OperationalError):
                    readonly.execute("DELETE FROM facts")

    def test_incompatible_database_is_rejected(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "other.db"
            with closing(sqlite3.connect(path)) as other:
                other.execute("CREATE TABLE unrelated (id INTEGER)")
            with self.assertRaises(StoreError):
                connect(path)

    def test_database_with_missing_required_column_is_rejected_on_open(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "synthetic.db"
            with closing(connect(path)) as conn:
                conn.execute("DROP TABLE persons")
                conn.execute("CREATE TABLE persons (id INTEGER PRIMARY KEY, first_seen REAL, last_seen REAL)")
            with self.assertRaises(StoreError):
                with closing(connect(path, readonly=True)):
                    self.fail("Opened a database without persons.display_name")
