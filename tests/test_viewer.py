import base64
import hashlib
import http.client
import json
from contextlib import closing
from html.parser import HTMLParser
from pathlib import Path
from queue import Empty, Queue
import re
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory
from threading import Thread
import unittest
from urllib.parse import urlencode, urlsplit

from tests import FIXTURE, ROOT

from people_graph_mcp import __version__
from people_graph_mcp.export_scan import import_export
from people_graph_mcp.graph import MAX_EVIDENCE, MAX_NODES
from people_graph_mcp.people_search import MAX_CHAT_KEY, MAX_QUERY, MAX_RESULTS
from people_graph_mcp.people_store import MAX_ID, connect
from people_graph_mcp.telegram_export import load


LAUNCHER = [sys.executable, "-B", str(ROOT / "viewer.py")]
SCRIPT_TEXT = "<script>alert(1)</script>"


class PageParser(HTMLParser):
    def __init__(self):
        super().__init__()
        self.tags = []

    def handle_starttag(self, tag, attrs):
        self.tags.append((tag, dict(attrs)))


class ViewerHTTPTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        directory = TemporaryDirectory(dir=ROOT)
        cls.addClassCleanup(directory.cleanup)
        path = Path(directory.name) / "synthetic # graph.db"
        fixture = load(FIXTURE)
        fixture["chats"]["list"][1]["messages"][1]["text"] += " " + SCRIPT_TEXT
        # Two valid IDs which JavaScript's Number cannot distinguish.
        fixture["chats"]["list"][1]["messages"].extend([
            {
                "id": 5, "type": "message", "date_unixtime": "1800002500",
                "from_id": f"user{MAX_ID}", "from": "Synthetic large ID", "text": "Test",
            },
            {
                "id": 6, "type": "message", "date_unixtime": "1800002600",
                "from_id": f"user{MAX_ID - 1}", "from": "Synthetic nearby ID",
                "text": "Reply", "reply_to_message_id": 5,
            },
        ])
        with closing(connect(path)) as writable:
            import_export(writable, fixture)
        cls.db_path = path
        cls.address = cls.start_server(path)

    @classmethod
    def start_server(cls, path, *args):
        # Exercise the console entry point with default stdout buffering.
        process = subprocess.Popen(
            [sys.executable, "-B", "-E", "-c",
             "from people_graph_mcp.viewer import main; raise SystemExit(main())",
             "--db", str(path), "--port", "0", *args],
            cwd=ROOT / "src",
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        )
        cls.addClassCleanup(cls.stop_server, process)
        ready = Queue()
        Thread(target=lambda: ready.put(process.stdout.readline()), daemon=True).start()
        try:
            line = ready.get(timeout=10)
        except Empty:
            raise AssertionError("Viewer did not report its listening address") from None
        address = urlsplit(line.strip())
        if not address.port or line != f"http://127.0.0.1:{address.port}\n":
            raise AssertionError(f"Unexpected viewer listening address: {line!r}")
        return address

    @staticmethod
    def stop_server(process):
        process.terminate()
        _, stderr = process.communicate(timeout=10)
        if stderr:
            raise AssertionError(f"Viewer wrote to stderr: {stderr!r}")

    def request(self, path, method="GET", headers=None, address=None):
        address = address or self.address
        with closing(http.client.HTTPConnection(
            address.hostname, address.port, timeout=5,
        )) as conn:
            conn.request(method, path, headers=headers or {})
            response = conn.getresponse()
            body = response.read().decode("utf-8")
            self.assertEqual(response.getheader("X-Content-Type-Options"), "nosniff")
            self.assertEqual(response.getheader("Cache-Control"), "no-store")
            self.assertEqual(response.getheader("Referrer-Policy"), "no-referrer")
            return response, body

    def api(self, path, status=200, **request):
        response, body = self.request(path, **request)
        self.assertEqual(response.status, status)
        self.assertEqual(response.getheader("Content-Type"), "application/json; charset=utf-8")
        payload = json.loads(body)
        if status >= 400:
            self.assertEqual(set(payload), {"error"})
        return payload

    def test_self_contained_page(self):
        response, page = self.request("/")
        self.assertEqual(response.status, 200)
        self.assertEqual(response.getheader("Content-Type"), "text/html; charset=utf-8")
        parser = PageParser()
        parser.feed(page)
        self.assertEqual([attrs for tag, attrs in parser.tags if tag == "script"], [{}])
        scripts = re.findall(r"<script>(.*?)</script>", page, re.DOTALL)
        self.assertEqual(len(scripts), 1)
        digest = base64.b64encode(hashlib.sha256(scripts[0].encode("utf-8")).digest()).decode("ascii")
        self.assertEqual(
            response.getheader("Content-Security-Policy"),
            f"default-src 'none'; script-src 'sha256-{digest}'; style-src 'unsafe-inline'; "
            "connect-src 'self'; img-src 'none'; base-uri 'none'; frame-ancestors 'none'",
        )
        for _, attrs in parser.tags:
            for name in ("src", "href"):
                self.assertFalse(urlsplit(attrs.get(name, "")).netloc)
        self.assertNotIn("https://", page)
        self.assertNotIn("innerHTML", page)
        self.assertNotIn("insertAdjacentHTML", page)
        self.assertIn(".textContent", page)

    def test_graph_portrait_and_search(self):
        overview = self.api("/api/graph")
        self.assertEqual({node["id"] for node in overview["nodes"]}, {
            1, 2, 3, 4, MAX_ID, MAX_ID - 1,
        })
        focused = self.api("/api/graph?person_id=2")
        self.assertEqual([node["id"] for node in focused["nodes"]], [2, 1, 3])
        self.assertEqual({edge["kind"] for edge in focused["edges"]}, {"direct", "reply"})
        self.assertEqual(self.api("/api/graph?person_id=2&limit=1")["edges"], [])
        card = self.api("/api/portrait?person_id=3")
        self.assertEqual(card["person"]["display_name"], "Charlie")
        self.assertEqual(card["activity"][0]["title"], "Synthetic astronomy club")
        self.assertEqual(card["recent_facts"][0]["msg"], 2)
        self.assertEqual(
            self.api(f"/api/portrait?person_id={MAX_ID}")["person"]["id"], MAX_ID,
        )
        hits = self.api("/api/search?query=Saturn")["facts"]
        self.assertEqual({(hit["subject_id"], hit["chat_key"], hit["msg"]) for hit in hits},
                         {(2, "tg:-1", 1), (3, "tg:-1", 2)})
        scoped = self.api("/api/search?query=Saturn&person_id=3&limit=1")["facts"]
        self.assertEqual([hit["subject_id"] for hit in scoped], [3])

    def test_edge_evidence_cites_direct_messages_and_both_sides_of_reply(self):
        direct = self.api("/api/edge?source=2&target=1&chat_key=tg%3A2&kind=direct&limit=1")
        self.assertEqual((direct["source"], direct["target"], direct["chat_key"]), (1, 2, "tg:2"))
        row, = direct["evidence"]
        self.assertEqual((row["kind"], row["msg"], row["sender"], row["excerpt"]),
                         ("direct", 3, 1, "The lunar map is packed."))
        reply = self.api("/api/edge?source=3&target=2&chat_key=tg%3A-1&kind=reply")
        row, = reply["evidence"]
        self.assertEqual((reply["chat_key"], row["msg"], row["reply_to"]), ("tg:-1", 2, 1))
        self.assertEqual((row["display_name"], row["target_display_name"]), ("Charlie", "Bob"))
        self.assertEqual(row["excerpt"], f"I will sketch Saturn. {SCRIPT_TEXT}")
        self.assertEqual(row["target_excerpt"], "Saturn is on the agenda.")

    def test_search_filters_and_cursor(self):
        params = {"query": "the", "chat_key": "tg:2", "since": "2027-01-15T08:10:00Z",
                  "until": "1800001200", "limit": 1}
        path = "/api/search?" + urlencode(params)
        first = self.api(path)
        self.assertTrue(first["next_cursor"])
        second = self.api(path + "&" + urlencode({"cursor": first["next_cursor"]}))
        self.assertEqual(len(first["facts"]), 1)
        self.assertEqual(len(second["facts"]), 1)
        self.assertCountEqual([(row["chat_key"], row["msg"]) for row in first["facts"] + second["facts"]],
                              [("tg:2", 1), ("tg:2", 2)])
        self.assertIsNone(second["next_cursor"])
        self.assertEqual(self.api(path + "&cursor=broken", 400), {"error": "Invalid cursor"})
        mismatch = params | {"since": "2027-01-15", "cursor": first["next_cursor"]}
        self.assertEqual(self.api("/api/search?" + urlencode(mismatch), 400), {"error": "Invalid cursor"})
        for field in ("since", "until"):
            with self.subTest(field=field):
                self.assertEqual(self.api(f"/api/search?query=the&{field}=invalid", 400),
                                 {"error": f"Invalid {field}"})
        narrower = params | {"since": "1800000601", "limit": 20}
        hits = self.api("/api/search?" + urlencode(narrower))["facts"]
        self.assertEqual([row["msg"] for row in hits], [2])

    def test_allow_chat_scopes_all_four_routes(self):
        address = self.start_server(self.db_path, "--allow-chat", "tg:2", "--allow-chat", "missing-chat")
        overview = self.api("/api/graph", address=address)
        self.assertEqual({row["id"] for row in overview["nodes"]}, {1, 2})
        self.assertEqual([row["chat_key"] for row in overview["edges"]], ["tg:2"])
        card = self.api("/api/portrait?person_id=2", address=address)
        self.assertEqual([row["chat_key"] for row in card["activity"]], ["tg:2"])
        self.assertEqual({row["chat_key"] for row in card["recent_facts"]}, {"tg:2"})
        self.api("/api/portrait?person_id=3", 404, address=address)
        empty = {"people": [], "facts": [], "next_cursor": None}
        self.assertEqual(self.api("/api/search?query=Saturn", address=address), empty)
        self.assertEqual(self.api("/api/search?query=Saturn&chat_key=tg%3A-1", address=address), empty)
        self.assertTrue(self.api("/api/search?query=telescope", address=address)["facts"])
        denied = self.api("/api/edge?source=2&target=3&chat_key=tg%3A-1", address=address)
        self.assertEqual(denied, {"edge": None, "evidence": []})
        self.assertTrue(self.api("/api/edge?source=1&target=2&chat_key=tg%3A2", address=address)["evidence"])

    def test_graph_controls_and_search_script(self):
        node = shutil.which("node")
        if node is None:
            self.skipTest("Node.js is needed to execute the page script")

        _, page = self.request("/")
        script = re.search(r"<script>(.*?)</script>", page, re.DOTALL).group(1)
        urls = (
            "/api/graph?", "/api/portrait?person_id=1", "/api/portrait?person_id=3",
            "/api/search?query=Saturn", "/api/edge?source=2&target=3&chat_key=tg%3A-1&kind=reply",
            f"/api/edge?source={MAX_ID - 1}&target={MAX_ID}&chat_key=tg%3A-1&kind=reply",
        )
        routes = {url: self.request(url)[1] for url in urls}
        filters = {"query": "Saturn", "chat_key": "tg:-1", "since": "2027-01-15T08:10:00Z",
                   "until": "2027-01-15T08:20:00Z"}
        first_url = "/api/search?" + urlencode(filters)
        routes[first_url] = self.request(first_url + "&limit=1")[1]
        cursor = json.loads(routes[first_url])["next_cursor"]
        self.assertTrue(cursor)
        next_url = first_url + "&" + urlencode({"cursor": cursor})
        routes[next_url] = self.request(next_url + "&limit=1")[1]
        result = subprocess.run(
            [node, "-e", r"""
const assert = require("node:assert/strict");
const {script, routes, filters, first_url, next_url} = JSON.parse(require("node:fs").readFileSync(0, "utf8"));
const nodes = new Map();
const requests = [];
function makeElement(tag) {
  return {
    tag, value: "", attrs: {}, children: [], events: {}, classList: {toggle() {}},
    setAttribute(key, value) { this.attrs[key] = String(value); },
    append(...children) { this.children.push(...children); },
    replaceChildren(...children) { this.children = children; },
    addEventListener(type, handler) { (this.events[type] ??= []).push(handler); },
    async dispatch(type, key) {
      await Promise.all((this.events[type] ?? []).map((handler) => handler({key, preventDefault() {}})));
    },
  };
}
const document = {
  createElement: makeElement,
  createElementNS: (_, tag) => makeElement(tag),
  getElementById(id) {
    if (!nodes.has(id)) nodes.set(id, makeElement(id));
    return nodes.get(id);
  },
};
async function fetch(url) {
  requests.push(url);
  assert.ok(url in routes, url);
  return {ok: true, text: async () => routes[url]};
}
require("node:vm").runInNewContext(script, {document, fetch, URLSearchParams});

function citation(article) {
  const link = article.children.find(({tag}) => tag === "a");
  assert.equal(link.href, "#" + article.id);
  assert.equal(decodeURIComponent(link.href.slice(1)), article.id);
  assert.match(link.textContent, /^tg:-?\d+ \/ #\d+$/);
  return link.textContent;
}

(async () => {
  await new Promise(setImmediate);
  const graph = nodes.get("graph").children;
  const groups = graph.filter(({attrs}) => attrs.class === "node");
  const edges = graph.filter(({attrs}) => attrs.class === "edge-control");
  const {nodes: people, edges: relations} = JSON.parse(routes["/api/graph?"]);
  assert.equal(groups.length, people.length);
  assert.equal(edges.length, relations.length);
  const named = new Map();
  for (const [index, group] of groups.entries()) {
    assert.equal(group.attrs.role, "button");
    const title = group.children.find(({tag}) => tag === "title");
    const name = group.attrs["aria-label"] ??
      (title.attrs.id === group.attrs["aria-labelledby"] ? title.textContent : null);
    assert.equal(name, people[index].display_name);
    named.set(name, group);
    const hit = group.children.find(({tag}) => tag === "rect");
    assert.equal(hit?.attrs.fill, "transparent");
    assert.equal(hit.attrs["pointer-events"], "all");
    assert.ok(Number(hit.attrs.y) < 11 && Number(hit.attrs.y) + Number(hit.attrs.height) > 28);
  }
  const portrait = nodes.get("portrait");
  const activity = () => portrait.children.find(({tag}) => tag === "ul").children[0].textContent;
  await named.get("Charlie").dispatch("click");
  assert.match(activity(), /\b1 message$/);
  citation(portrait.children.find(({tag}) => tag === "article"));
  await named.get("Alice").dispatch("click");
  assert.match(activity(), /\b2 messages$/);

  for (const edge of edges) {
    assert.equal(edge.attrs.role, "button");
    assert.equal(edge.attrs.tabindex, "0");
    const hit = edge.children.find(({attrs}) => attrs.stroke === "transparent");
    assert.equal(hit?.attrs["stroke-width"], "14");
  }
  const large = edges.find(({attrs}) => attrs["aria-label"].includes("Synthetic large ID"));
  await large.dispatch("keydown", "Enter");
  assert.match(requests.at(-1), /source=9223372036854775806&target=9223372036854775807/);
  const reply = edges.find(({attrs}) => attrs["aria-label"].includes("Bob and Charlie"));
  assert.match(reply.attrs["aria-label"], /tg:-1/);
  await reply.dispatch("click");
  assert.equal(large.attrs["aria-pressed"], "false");
  assert.equal(reply.attrs["aria-pressed"], "true");
  const pair = nodes.get("evidence").children.find(({tag}) => tag === "div");
  const quotes = pair.children.filter(({tag}) => tag === "article");
  assert.deepEqual(quotes.map(citation), ["tg:-1 / #2", "tg:-1 / #1"]);
  const excerpt = (article) => article.children.find(({tag}) => tag === "blockquote").textContent;
  assert.match(excerpt(quotes[0]), /<script>alert\(1\)<\/script>/);
  assert.equal(excerpt(quotes[1]), "Saturn is on the agenda.");

  const form = nodes.get("search");
  const query = document.getElementById("query");
  const loadMore = nodes.get("load-more");
  const results = nodes.get("results");
  const matches = () => results.children.filter(({tag}) => tag === "article");
  const searchRequests = () => requests.filter((url) => url.startsWith("/api/search?"));
  query.value = "Saturn";
  await query.dispatch("input");
  await form.dispatch("click");
  assert.deepEqual(searchRequests(), []);
  await Promise.all([form.dispatch("submit"), form.dispatch("submit")]);
  assert.deepEqual(searchRequests(), ["/api/search?query=Saturn"]);
  citation(matches()[0]);
  await form.dispatch("submit");
  assert.equal(searchRequests().length, 2);

  for (const [field, value] of Object.entries(filters)) document.getElementById(field).value = value;
  await form.dispatch("submit");
  assert.equal(searchRequests().at(-1), first_url);
  assert.equal(matches().length, 1);
  assert.equal(loadMore.hidden, false);
  const firstHit = matches()[0];
  nodes.get("chat_key").value = "tg:2";
  await Promise.all([loadMore.dispatch("click"), loadMore.dispatch("click")]);
  assert.deepEqual(searchRequests().slice(2), [first_url, next_url]);
  assert.equal(matches()[0], firstHit);
  assert.deepEqual(matches().map(citation).sort(), ["tg:-1 / #1", "tg:-1 / #2"]);
  assert.equal(loadMore.hidden, true);
})().catch((error) => { console.error(error); process.exitCode = 1; });
"""],
            cwd=ROOT, input=json.dumps({"script": script, "routes": routes, "filters": filters,
                                        "first_url": first_url, "next_url": next_url}),
            capture_output=True, encoding="utf-8", timeout=10,
        )
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_invalid_queries_and_missing_routes(self):
        cases = [
            "/api/graph?person_id=0", "/api/graph?person_id=1.5",
            f"/api/graph?person_id={MAX_ID + 1}", "/api/graph?person_id=2&person_id=3",
            "/api/graph?limit=", f"/api/graph?limit={MAX_NODES + 1}",
            "/api/portrait", "/api/portrait?person_id=invalid",
            "/api/search", "/api/search?query=", "/api/search?query=%20",
            "/api/search?query=%FF", "/api/search?query=Saturn&limit=0",
            f"/api/search?query=Saturn&limit={MAX_RESULTS + 1}",
            "/api/search?" + urlencode({"query": "a" * (MAX_QUERY + 1)}),
            "/api/search?query=Saturn&chat_key=%20",
            "/api/edge?source=1&target=2", "/api/edge?source=1&chat_key=tg%3A2",
            "/api/edge?source=0&target=2&chat_key=tg%3A2",
            "/api/edge?source=1&target=2&chat_key=%20",
            "/api/edge?source=1&target=2&chat_key=tg%3A2&kind=unknown",
            f"/api/edge?source=1&target=2&chat_key=tg%3A2&limit={MAX_EVIDENCE + 1}",
            "/api/edge?source=1&target=2&chat_key=" + "a" * (MAX_CHAT_KEY + 1),
        ]
        for path in cases:
            with self.subTest(path=path):
                self.api(path, 400)
        self.assertEqual(self.api("/api/portrait?person_id=999", 404),
                         {"error": "Person not found"})
        self.api("/unknown?query=viewer-private-search", 404)

    def test_script_markup_stays_in_json(self):
        response, body = self.request("/api/search?query=script")
        self.assertEqual(response.status, 200)
        self.assertEqual(response.getheader("Content-Type"), "application/json; charset=utf-8")
        parser = PageParser()
        parser.feed(body)
        self.assertEqual(parser.tags, [])
        facts = json.loads(body)["facts"]
        self.assertEqual([fact["value"] for fact in facts],
                         [f"I will sketch Saturn. {SCRIPT_TEXT}"])
        _, page = self.request("/")
        self.assertNotIn(SCRIPT_TEXT, page)

    def test_method_rejection(self):
        for method in ("POST", "OPTIONS", "PURGE"):
            with self.subTest(method=method):
                self.api("/api/graph", 405, method=method)
        response, body = self.request("/", method="HEAD")
        self.assertEqual(response.status, 405)
        self.assertEqual(response.getheader("Allow"), "GET")
        self.assertEqual(body, "")

    def test_non_loopback_host_header_is_rejected(self):
        self.api("/api/graph", 400, headers={"Host": "untrusted.invalid"})


class ViewerCLITests(unittest.TestCase):
    def run_viewer(self, *args):
        return subprocess.run(
            [*LAUNCHER, *args], cwd=ROOT, capture_output=True, text=True, timeout=10,
        )

    def test_rejects_non_loopback_before_opening_database(self):
        for host in ("0.0.0.0", "192.168.1.5", "::", "127.0.0.2"):
            with self.subTest(host=host):
                result = self.run_viewer("--host", host, "--db", "missing-viewer.db")
                self.assertEqual(result.returncode, 2)
                self.assertEqual(result.stdout, "")
                self.assertIn("--host must be 127.0.0.1, localhost, or ::1", result.stderr)
                self.assertNotIn("missing-viewer.db", result.stderr)

    def test_missing_database_error_does_not_disclose_path(self):
        with TemporaryDirectory(dir=ROOT) as directory:
            path = Path(directory) / "private-viewer-test-name.db"
            result = self.run_viewer("--db", str(path))
            self.assertEqual(result.returncode, 1)
            self.assertEqual(result.stdout, "")
            self.assertEqual(result.stderr, "Database file is missing or inaccessible.\n")
            self.assertFalse(path.exists())

    def test_version_through_root_launcher(self):
        result = self.run_viewer("--version")
        self.assertEqual(result.returncode, 0)
        self.assertEqual(result.stdout.strip(), __version__)
        self.assertEqual(result.stderr, "")
