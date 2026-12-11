"""Serve a local graph and portrait viewer on a loopback address."""

import argparse
import base64
from contextlib import closing
import hashlib
from http.server import BaseHTTPRequestHandler
import json
import socket
from socketserver import TCPServer
import sqlite3
from urllib.parse import parse_qs, urlsplit
import webbrowser

from . import __version__
from .graph import EDGE_KINDS, MAX_EVIDENCE, MAX_NODES, edge_evidence, graph
from .people_search import MAX_CHAT_KEY, MAX_CURSOR, MAX_QUERY, MAX_RESULTS, search
from .people_store import MAX_ID, StoreAccessError, StoreError, connect
from .summary import portrait


BIND_ADDRESSES = {"localhost": "127.0.0.1", "127.0.0.1": "127.0.0.1", "::1": "::1"}
HOST_HEADERS = ("localhost", "127.0.0.1", "[::1]")
API = {
    "/api/graph": (graph, {"person_id": MAX_ID, "limit": MAX_NODES}, set()),
    "/api/portrait": (portrait, {"person_id": MAX_ID}, {"person_id"}),
    "/api/search": (
        search, {"query": MAX_QUERY, "person_id": MAX_ID, "limit": MAX_RESULTS,
                 "chat_key": MAX_CHAT_KEY, "since": None, "until": None, "cursor": MAX_CURSOR},
        {"query"},
    ),
    "/api/edge": (
        edge_evidence, {"source": MAX_ID, "target": MAX_ID, "chat_key": MAX_CHAT_KEY,
                        "kind": None, "limit": MAX_EVIDENCE},
        {"source", "target", "chat_key"},
    ),
}


def _arguments(raw, bounds, required):
    params = parse_qs(raw, keep_blank_values=True, errors="strict", max_num_fields=len(bounds))
    if not required <= params.keys() <= bounds.keys():
        raise ValueError
    args = {}
    for key, values in params.items():
        if len(values) != 1:
            raise ValueError
        value = values[0]
        if key in ("query", "chat_key", "cursor"):
            if not value.strip() or len(value) > bounds[key]:
                raise ValueError
        elif key in ("since", "until"):
            # HTTP query strings carry both Unix seconds and ISO timestamps as text.
            try:
                value = float(value)
            except ValueError:
                pass
        elif key == "kind":
            if value not in EDGE_KINDS:
                raise ValueError
        else:
            if not value.isascii() or not value.isdecimal():
                raise ValueError
            value = int(value)
            if not 1 <= value <= bounds[key]:
                raise ValueError
        args[key] = value
    return args


class _ViewerServer(TCPServer):
    def __init__(self, address, conn, allowed_chats):
        self.conn = conn
        self.allowed_chats = allowed_chats
        if address[0] == "::1":
            self.address_family = socket.AF_INET6
        # TCPServer binds the numeric loopback address directly.
        super().__init__(address, _Handler)

    def handle_error(self, request, client_address):
        # A dropped or malformed connection must not dump request details to stderr.
        pass


class _Handler(BaseHTTPRequestHandler):
    timeout = 5

    def log_message(self, format, *args):
        pass

    def parse_request(self):
        if not super().parse_request():
            return False
        if self.request_version == "HTTP/0.9":
            self.request_version = "HTTP/1.0"
        if self.command != "GET":
            self._json(405, {"error": "Method not allowed"})
            return False
        return True

    def send_error(self, code, message=None, explain=None):
        # BaseHTTPRequestHandler's detailed errors can include the request text.
        if self.request_version == "HTTP/0.9":
            self.request_version = "HTTP/1.0"
        self._json(code, {"error": "Invalid HTTP request"})

    def _respond(self, status, content_type, body):
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Referrer-Policy", "no-referrer")
        if getattr(self, "path", "").partition("?")[0] == "/":
            self.send_header("Content-Security-Policy", CSP)
        if status == 405:
            self.send_header("Allow", "GET")
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def _json(self, status, data):
        body = json.dumps(data).replace("<", r"\u003c")
        self._respond(status, "application/json; charset=utf-8", body.encode("utf-8"))

    def _valid_host(self):
        hosts = self.headers.get_all("Host")
        if hosts is None:
            return self.request_version == "HTTP/1.0"
        if len(hosts) != 1:
            return False
        host = hosts[0].lower()
        port = self.server.server_address[1]
        return host in HOST_HEADERS or host in (f"{name}:{port}" for name in HOST_HEADERS)

    def do_GET(self):
        if not self._valid_host():
            self._json(400, {"error": "Invalid Host header"})
            return
        try:
            target = urlsplit(self.path)
        except ValueError:
            self._json(400, {"error": "Invalid request target"})
            return
        if target.scheme or target.netloc or target.fragment:
            self._json(400, {"error": "Invalid request target"})
        elif target.path == "/":
            self._respond(200, "text/html; charset=utf-8", PAGE.encode("utf-8"))
        elif target.path in API:
            self._api(target.path, target.query)
        else:
            self._json(404, {"error": "Not found"})

    def _api(self, path, query):
        run, bounds, required = API[path]
        try:
            args = _arguments(query, bounds, required)
        except ValueError:
            self._json(400, {"error": "Invalid query parameters"})
            return
        conn = self.server.conn
        try:
            conn.execute("BEGIN")
            try:
                result = run(conn, **args, allowed_chats=self.server.allowed_chats)
            finally:
                conn.rollback()
        except ValueError as error:
            self._json(400, {"error": str(error)})
            return
        except sqlite3.Error:
            self._json(500, {"error": "Could not read the people graph"})
            return
        if result is None:
            self._json(404, {"error": "Person not found"})
        else:
            self._json(200, result)


def add_server_arguments(cli, *, default_port):
    cli.add_argument("--host", default="127.0.0.1", help="Loopback listening address")
    cli.add_argument("--port", type=int, default=default_port, help="Listening port (0 selects a free port)")
    cli.add_argument("--allow-chat", action="append", default=None, metavar="CHAT_KEY",
                     help="Show only this chat (repeatable)")


def parse_server_args(cli, argv):
    args = cli.parse_args(argv)
    if args.host not in BIND_ADDRESSES:
        cli.error("--host must be 127.0.0.1, localhost, or ::1")
    if not 0 <= args.port <= 65535:
        cli.error("--port must be between 0 and 65535")
    return args


def serve(cli, args, database, *, open_browser):
    try:
        conn = connect(database, readonly=True)
    except StoreAccessError:
        cli.exit(1, "Database file is missing or inaccessible.\n")
    except StoreError:
        cli.exit(1, "Database is unsupported or invalid.\n")
    host = BIND_ADDRESSES[args.host]
    allowed_chats = frozenset(args.allow_chat) if args.allow_chat else None
    with closing(conn):
        try:
            server = _ViewerServer((host, args.port), conn, allowed_chats)
        except OSError:
            cli.exit(1, "Could not start the loopback viewer.\n")
        with server:
            url_host = "[::1]" if host == "::1" else host
            url = f"http://{url_host}:{server.server_address[1]}"
            print(url, flush=True)
            if open_browser:
                try:
                    webbrowser.open(url)
                except (OSError, webbrowser.Error):
                    pass
            try:
                server.serve_forever()
            except KeyboardInterrupt:
                pass


def main(argv=None):
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("--version", action="version", version=__version__)
    cli.add_argument("--db", required=True, help="Local SQLite database path")
    add_server_arguments(cli, default_port=8765)
    cli.add_argument("--open", action="store_true", help="Open the viewer in the default browser")
    args = parse_server_args(cli, argv)
    serve(cli, args, args.db, open_browser=args.open)


PAGE = r"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>People graph</title>
<style>
  :root {
    color-scheme: dark;
    --page: #10141b;
    --surface: #181e28;
    --border: #343e4f;
    --text: #edf2fa;
    --muted: #aab8ca;
    --accent: #82e4cd;
    font: 16px/1.55 system-ui, sans-serif;
  }
  * { box-sizing: border-box; }
  body { margin: 0; background: var(--page); color: var(--text); }
  main { max-width: 1440px; margin: auto; padding: clamp(16px, 4vw, 48px); }
  h1, h2, h3, p { margin: 0; }
  h1 { margin-bottom: 20px; font-size: clamp(1.7rem, 3vw, 2.4rem); letter-spacing: -.03em; }
  h2 { font-size: 1.15rem; }
  h3 { margin-top: 16px; font-size: 1rem; }
  a { color: var(--accent); }
  .layout { display: grid; grid-template-columns: minmax(0, 3fr) minmax(0, 2fr); gap: 18px; }
  aside { display: grid; align-content: start; gap: 18px; min-width: 0; }
  .panel { background: var(--surface); border: 1px solid var(--border); border-radius: 14px; padding: 18px; min-width: 0; }
  .actions, form { display: flex; flex-wrap: wrap; align-items: center; gap: 8px; }
  .graph-header { justify-content: space-between; margin-bottom: 10px; }
  form { margin-top: 16px; }
  .filters { display: flex; flex: 1 1 100%; flex-wrap: wrap; gap: 8px; }
  .filters input { font-size: .86rem; padding: 6px 9px; }
  input, button { font: inherit; border: 1px solid var(--border); border-radius: 8px; }
  input { flex: 1 1 11rem; min-width: 0; padding: 8px 11px; background: var(--page); color: var(--text); }
  button { padding: 6px 12px; background: #222c3a; color: var(--text); cursor: pointer; }
  button:hover:not(:disabled) { border-color: var(--accent); }
  button:disabled { opacity: .5; cursor: default; }
  button[type=submit] { background: var(--accent); color: #11251f; font-weight: 650; }
  :focus-visible { outline: 2px solid var(--accent); outline-offset: 3px; }
  .canvas {
    overflow: auto;
    border: 1px solid var(--border);
    border-radius: 10px;
    background: radial-gradient(circle, #354052 1px, transparent 1px) 0 0 / 20px 20px, var(--page);
  }
  svg { display: block; width: 100%; min-width: 380px; height: auto; }
  .edge-control { cursor: pointer; outline: none; }
  .edge { stroke: #53647a; vector-effect: non-scaling-stroke; }
  .edge.active, .edge-control:hover .edge, .edge-control:focus-visible .edge { stroke: var(--accent); }
  .edge-control[aria-pressed=true] .edge { stroke: #f5cb91; stroke-width: 4px; }
  .node { cursor: pointer; outline: none; }
  .node circle { fill: #27394b; stroke: #97adc3; stroke-width: 1.5px; }
  .node.active circle, .node:hover circle, .node:focus-visible circle { fill: var(--accent); stroke: var(--accent); }
  .node text { fill: var(--text); stroke: var(--page); stroke-width: 4px; paint-order: stroke; font-size: 15px; }
  .dense .node:not(.active):not(:hover):not(:focus-visible) text { visibility: hidden; }
  .muted, .status { color: var(--muted); font-size: .9rem; }
  .status { margin-top: 8px; }
  #portrait, #evidence, #results { margin-top: 8px; overflow-wrap: anywhere; }
  #load-more { margin-top: 12px; }
  .evidence-item { margin-top: 12px; }
  .evidence-item .quote { margin-top: 4px; }
  ul { margin: 8px 0 0; padding-left: 20px; }
  li + li { margin-top: 6px; }
  .quote { border-top: 1px solid var(--border); margin-top: 12px; padding-top: 10px; }
  .quote:target { border-color: var(--accent); }
  blockquote { margin: 5px 0; padding-left: 10px; border-left: 2px solid var(--border); white-space: pre-wrap; }
  .person { color: var(--accent); border: 0; padding: 0; background: none; text-align: left; }
  @media (max-width: 820px) {
    .layout { grid-template-columns: minmax(0, 1fr); }
    .node text { font-size: 19px; }
  }
</style>
</head>
<body>
<main>
  <h1>People graph</h1>
  <div class="layout">
    <section class="panel" aria-labelledby="graph-title">
      <div class="actions graph-header">
        <h2 id="graph-title">Connections</h2>
        <div class="actions">
          <button type="button" id="focus" disabled>Focus neighborhood</button>
          <button type="button" id="reset" disabled>Reset focus</button>
        </div>
      </div>
      <div class="canvas">
        <svg id="graph" viewBox="0 0 640 440" role="group" aria-label="People and their connections"></svg>
      </div>
      <p class="status" id="graph-status" role="status"></p>
      <form id="search">
        <input id="query" type="search" aria-label="Find a name or message" placeholder="Find a name or message" required>
        <button type="submit">Search</button>
        <div class="filters">
          <input id="chat_key" type="text" aria-label="Chat key" placeholder="Chat key">
          <input id="since" type="text" aria-label="Since (UTC)" placeholder="Since (ISO date or time)">
          <input id="until" type="text" aria-label="Until (UTC)" placeholder="Until (ISO date or time)">
        </div>
      </form>
    </section>
    <aside aria-label="People and messages">
      <section class="panel" aria-labelledby="portrait-title">
        <h2 id="portrait-title">Portrait</h2>
        <div id="portrait" aria-live="polite"><p class="muted">Select a person to see their activity.</p></div>
      </section>
      <section class="panel" aria-labelledby="evidence-title">
        <h2 id="evidence-title">Edge evidence</h2>
        <div id="evidence" aria-live="polite"><p class="muted">Select a connection to see its messages.</p></div>
      </section>
      <section class="panel" aria-labelledby="results-title">
        <h2 id="results-title">Search results</h2>
        <div id="results" aria-live="polite"><p class="muted">Search names and message excerpts.</p></div>
        <p id="search-status" class="status" role="status"></p>
        <button id="load-more" type="button" hidden>Load more</button>
      </section>
    </aside>
  </div>
</main>
<script>
  "use strict";
  const byId = (id) => document.getElementById(id);
  const graphView = byId("graph");
  const graphStatus = byId("graph-status");
  const portraitView = byId("portrait");
  const edgeView = byId("evidence");
  const resultsView = byId("results");
  const searchStatus = byId("search-status");
  const loadMore = byId("load-more");
  const focusButton = byId("focus");
  const resetButton = byId("reset");
  const searchFields = ["query", "chat_key", "since", "until"];
  const svgNS = "http://www.w3.org/2000/svg";
  let selected = null;
  let selectedEdge = null;
  let focused = null;
  let graphVersion = 0;
  let portraitVersion = 0;
  let searchVersion = 0;
  let searchParams = null;
  let nextCursor = null;
  const pendingSearches = new Map();
  let drawnNodes = [];
  let drawnEdges = [];

  function element(tag, value, className) {
    const node = document.createElement(tag);
    if (value !== undefined) node.textContent = value;
    if (className) node.className = className;
    return node;
  }

  function shape(tag, attrs, value) {
    const node = document.createElementNS(svgNS, tag);
    for (const [key, attr] of Object.entries(attrs)) node.setAttribute(key, attr);
    if (value !== undefined) node.textContent = value;
    return node;
  }

  function onActivate(group, action) {
    group.addEventListener("click", action);
    group.addEventListener("keydown", (event) => {
      if (event.key === "Enter" || event.key === " ") {
        event.preventDefault();
        return action();
      }
    });
  }

  function parsePayload(source) {
    // Keep SQLite's 64-bit IDs exact. Skip JSON strings while looking for large integers.
    const tokens = /"(?:[^"\\]|\\.)*"|-?\d+(?:\.\d+)?(?:[eE][+-]?\d+)?/g;
    return JSON.parse(source.replace(tokens, (token) => {
      if (/^-?\d{16,}$/.test(token) && !Number.isSafeInteger(Number(token))) {
        return '"' + token + '"';
      }
      return token;
    }));
  }

  async function get(path, params = {}) {
    const response = await fetch(path + "?" + new URLSearchParams(params), {redirect: "error"});
    const result = parsePayload(await response.text());
    if (!response.ok) throw new Error(result.error);
    return result;
  }

  function positions(nodes, center) {
    const points = new Map();
    const others = nodes.filter(({id}) => id !== center);
    if (center !== null) points.set(center, {x: 320, y: 207});
    const rings = others.length <= 12
      ? [[12, 208, 142]]
      : [[8, 92, 63], [14, 176, 120], [28, 251, 172]];
    let offset = 0;
    for (const [capacity, rx, ry] of rings) {
      const count = Math.min(capacity, others.length - offset);
      for (let index = 0; index < count; index += 1) {
        const angle = 2 * Math.PI * index / count - Math.PI / 2;
        points.set(others[offset + index].id, {
          x: Math.round(320 + rx * Math.cos(angle)),
          y: Math.round(207 + ry * Math.sin(angle)),
        });
      }
      offset += count;
    }
    return points;
  }

  function highlight() {
    for (const {id, group} of drawnNodes) {
      group.classList.toggle("active", id === selected);
      group.setAttribute("aria-pressed", String(id === selected));
    }
    for (const {edge, group, line} of drawnEdges) {
      line.classList.toggle("active", edge.source === selected || edge.target === selected);
      group.setAttribute("aria-pressed", String(edge === selectedEdge));
    }
    focusButton.disabled = selected === null || selected === focused;
    resetButton.disabled = focused === null;
  }

  function drawEdges(edges, points, names) {
    const pairs = new Map();
    for (const edge of edges) {
      const key = edge.source + ":" + edge.target;
      if (!pairs.has(key)) pairs.set(key, []);
      pairs.get(key).push(edge);
    }
    return [...pairs.values()].flatMap((siblings) => siblings.map((edge, index) => {
      const {source, target, interactions, chat_key, kind} = edge;
      const a = points.get(source);
      const b = points.get(target);
      const dx = b.x - a.x;
      const dy = b.y - a.y;
      const distance = Math.hypot(dx, dy) || 1;
      const offset = (index - (siblings.length - 1) / 2) * Math.min(16, 72 / siblings.length);
      const x = -dy * offset / distance;
      const y = dx * offset / distance;
      const position = {x1: a.x + x, y1: a.y + y, x2: b.x + x, y2: b.y + y};
      const label = names.get(source) + " and " + names.get(target) + " · " + chat_key + " · " + kind;
      const title = shape("title", {}, label);
      const group = shape("g", {
        class: "edge-control", role: "button", tabindex: "0", "aria-label": title.textContent,
      });
      const line = shape("line", {
        ...position, class: "edge",
        "stroke-width": Math.min(5, 1 + Math.log2(Number(interactions))),
      });
      const hit = shape("line", {
        ...position, stroke: "transparent", "stroke-width": 14, "pointer-events": "stroke",
        "vector-effect": "non-scaling-stroke", "aria-hidden": "true",
      });
      group.append(title, hit, line);
      onActivate(group, () => selectEdge(edge, label));
      graphView.append(group);
      return {edge, group, line};
    }));
  }

  function drawGraph({nodes, edges}, personId) {
    selectedEdge = null;
    edgeView.replaceChildren(element("p", "Select a connection to see its messages.", "muted"));
    graphView.replaceChildren();
    graphView.classList.toggle("dense", nodes.length > 16);
    const center = personId ?? (nodes.length === 1 ? nodes[0].id : null);
    const points = positions(nodes, center);
    drawnEdges = drawEdges(edges, points, new Map(nodes.map(({id, display_name}) => [id, display_name])));
    drawnNodes = nodes.map(({id, display_name: name}) => {
      const {x, y} = points.get(id);
      const title = shape("title", {}, name);
      const group = shape("g", {
        class: "node", role: "button", tabindex: "0", "aria-label": title.textContent,
        transform: "translate(" + x + " " + y + ")",
      });
      const characters = Array.from(name);
      const label = characters.length > 17 ? characters.slice(0, 16).join("") + "…" : name;
      group.append(
        title,
        shape("rect", {
          x: -18, y: -15, width: 36, height: 47, fill: "transparent",
          "pointer-events": "all", "aria-hidden": "true",
        }),
        shape("circle", {r: id === center ? 11 : 9}),
        shape("text", {y: 28, "text-anchor": "middle", "aria-hidden": "true"}, label),
      );
      onActivate(group, () => selectPerson(id));
      group.addEventListener("dblclick", () => loadGraph(id));
      graphView.append(group);
      return {id, group};
    });
    highlight();
  }

  async function loadGraph(personId = null) {
    const version = ++graphVersion;
    focused = personId;
    highlight();
    graphStatus.textContent = "Loading connections…";
    try {
      const data = await get("/api/graph", personId === null ? {} : {person_id: personId});
      if (version !== graphVersion) return;
      drawGraph(data, personId);
      graphStatus.textContent = data.nodes.length
        ? data.nodes.length + " people · " + data.edges.length + " connections"
        : "No people to display.";
    } catch (error) {
      if (version !== graphVersion) return;
      drawGraph({nodes: [], edges: []}, personId);
      graphStatus.textContent = error.message;
    }
  }

  function personButton(id, name) {
    const button = element("button", name, "person");
    button.type = "button";
    button.addEventListener("click", () => selectPerson(id));
    return button;
  }

  function quote(fact, scope) {
    const article = element("article", undefined, "quote");
    article.id = scope + "-" + fact.chat_key + "-" + fact.msg;
    const link = element("a", fact.chat_key + " / #" + fact.msg, "muted");
    link.href = "#" + article.id;
    if (fact.display_name !== undefined) {
      article.append(personButton(fact.subject_id, fact.display_name));
    }
    article.append(element("blockquote", fact.value), link);
    return article;
  }

  function evidenceQuote(chatKey, msg, sender, name, excerpt, scope) {
    return quote({
      chat_key: chatKey, msg, subject_id: sender, display_name: name,
      value: excerpt ?? "No text excerpt is available.",
    }, scope);
  }

  function drawEvidence({chat_key: chatKey, evidence}, label) {
    edgeView.replaceChildren(element("h3", label));
    if (!evidence.length) {
      edgeView.append(element("p", "No messages found for this connection.", "muted"));
    }
    for (const row of evidence) {
      const item = element("div", undefined, "evidence-item");
      item.append(
        element("p", row.kind === "reply" ? "Reply" : "Direct message", "muted"),
        evidenceQuote(chatKey, row.msg, row.sender, row.display_name, row.excerpt, "edge-message"),
      );
      if (row.kind === "reply") {
        item.append(
          element("p", "Original message", "muted"),
          evidenceQuote(chatKey, row.reply_to, row.target_sender, row.target_display_name,
            row.target_excerpt, "edge-original-" + row.msg),
        );
      }
      edgeView.append(item);
    }
  }

  async function selectEdge(edge, label) {
    if (selectedEdge === edge) return;
    selectedEdge = edge;
    highlight();
    edgeView.replaceChildren(element("p", "Loading messages…", "muted"));
    const {source, target, chat_key, kind} = edge;
    try {
      const data = await get("/api/edge", {source, target, chat_key, kind});
      if (selectedEdge === edge) drawEvidence(data, label);
    } catch (error) {
      if (selectedEdge !== edge) return;
      selectedEdge = null;
      highlight();
      edgeView.replaceChildren(element("p", error.message, "muted"));
    }
  }

  function drawPortrait({person, activity, recent_facts: facts}) {
    portraitView.replaceChildren(element("h3", person.display_name));
    if (activity.length) {
      const list = element("ul");
      for (const chat of activity) {
        const messages = chat.messages === 1 ? "1 message" : chat.messages + " messages";
        const item = element("li", chat.title + " · " + messages);
        item.append(element("span", " (" + chat.chat_key + ")", "muted"));
        list.append(item);
      }
      portraitView.append(element("h3", "Chat activity"), list);
    }
    if (facts.length) {
      portraitView.append(element("h3", "Recent excerpts"));
      for (const fact of facts) portraitView.append(quote(fact, "portrait-message"));
    }
  }

  async function selectPerson(id) {
    if (id === selected) return;
    selected = id;
    const version = ++portraitVersion;
    highlight();
    portraitView.replaceChildren(element("p", "Loading portrait…", "muted"));
    try {
      const data = await get("/api/portrait", {person_id: id});
      if (version === portraitVersion) drawPortrait(data);
    } catch (error) {
      if (version !== portraitVersion) return;
      selected = null;
      highlight();
      portraitView.replaceChildren(element("p", error.message, "muted"));
    }
  }

  function drawResults({people, facts}, append) {
    if (!append) resultsView.replaceChildren();
    if (people.length) {
      const list = element("ul");
      for (const person of people) {
        const item = element("li");
        item.append(personButton(person.id, person.display_name));
        list.append(item);
      }
      resultsView.append(list);
    }
    for (const fact of facts) resultsView.append(quote(fact, "search-message"));
    if (!append && !people.length && !facts.length) {
      resultsView.append(element("p", "No matches.", "muted"));
    }
  }

  function requestSearch(params) {
    const key = new URLSearchParams(params).toString();
    let request = pendingSearches.get(key);
    if (!request) {
      request = get("/api/search", params).finally(() => pendingSearches.delete(key));
      pendingSearches.set(key, request);
    }
    return request;
  }

  async function loadSearchPage(cursor = null) {
    const version = searchVersion;
    const append = cursor !== null;
    const params = append ? {...searchParams, cursor} : searchParams;
    loadMore.disabled = true;
    if (append) searchStatus.textContent = "Loading more matches…";
    try {
      const data = await requestSearch(params);
      if (version !== searchVersion) return;
      drawResults(data, append);
      nextCursor = data.next_cursor;
      loadMore.hidden = !nextCursor;
      searchStatus.textContent = "";
    } catch (error) {
      if (version !== searchVersion) return;
      if (append) {
        searchStatus.textContent = error.message;
      } else {
        resultsView.replaceChildren(element("p", error.message, "muted"));
      }
    } finally {
      if (version === searchVersion) loadMore.disabled = false;
    }
  }

  byId("search").addEventListener("submit", (event) => {
    event.preventDefault();
    searchVersion += 1;
    nextCursor = null;
    loadMore.hidden = true;
    loadMore.disabled = false;
    searchStatus.textContent = "";
    searchParams = Object.fromEntries(searchFields
      .map((key) => [key, byId(key).value.trim()])
      .filter(([, value]) => value));
    if (!searchParams.query) {
      resultsView.replaceChildren(element("p", "Enter a search term.", "muted"));
      return;
    }
    resultsView.replaceChildren(element("p", "Searching…", "muted"));
    return loadSearchPage();
  });
  loadMore.addEventListener("click", () => {
    if (nextCursor && !loadMore.disabled) return loadSearchPage(nextCursor);
  });
  focusButton.addEventListener("click", () => loadGraph(selected));
  resetButton.addEventListener("click", () => loadGraph());
  loadGraph();
</script>
</body>
</html>
"""

# Include all whitespace inside the script tag in the hash.
_SCRIPT_SOURCE = PAGE.split("<script>", 1)[1].split("</script>", 1)[0]
_SCRIPT_HASH = base64.b64encode(hashlib.sha256(_SCRIPT_SOURCE.encode("utf-8")).digest()).decode("ascii")
CSP = (
    f"default-src 'none'; script-src 'sha256-{_SCRIPT_HASH}'; style-src 'unsafe-inline'; "
    "connect-src 'self'; img-src 'none'; base-uri 'none'; frame-ancestors 'none'"
)


if __name__ == "__main__":
    main()
