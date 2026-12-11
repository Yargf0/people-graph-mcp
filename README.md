# people-graph-mcp

Search Telegram, WhatsApp, and email exports offline. In the graph viewer, click a connection to read message excerpts of up to 280 characters. Profiles and graphs can be exported to Markdown, GraphML, GEXF, JGF, or JSON.

Status: Early alpha. Local demo and tests work; formats and CLI flags may still change.

Clone the repo and run the included sample archive (Python 3.10+, standard library only):

```sh
git clone https://github.com/Yargf0/people-graph-mcp.git
cd people-graph-mcp
python -B demo.py
```

![Interactive People Graph viewer clicking Alice and Bob to inspect their telescope messages](docs/graph-demo.gif)

Importing, searching, and browsing in the local viewer stay on your machine. An AI client connected over MCP receives its query results, with message text limited to excerpts. By default, the MCP server can query the entire imported database unless a chat filter is passed.

## Importing a Telegram chat

Install the commands with `python -m pip install .` from the repository root if needed.

In Telegram Desktop, open the chat, select Export chat history from the `⋮` menu, choose JSON, and uncheck media.

Import the chat with `people-graph-import "path/to/result.json" --db "../my-chat.sqlite3"`. Open the viewer with `people-graph-viewer --db "../my-chat.sqlite3" --open`.

## Import your own archive

Run `people-graph-import` again with the same `--db` to combine archives. The importer deduplicates messages by chat key and message ID. Use `--replace` to replace the entire snapshot and search index with one archive.

| Format | What to import |
| --- | --- |
| Telegram | Telegram Desktop JSON (`result.json` or a single chat) |
| WhatsApp | A `.txt` export |
| Email | An `mbox` archive |
| JSONL | One message per line, with `chat_id`, `sender_id`, and `date` required |

The importer detects the format from the filename. Override it with `--format telegram`, `--format whatsapp`, `--format mbox`, or `--format jsonl`.

These commands import all four formats into one database. Use a different `--db` path for each archive to keep it in a separate database.

```sh
people-graph-import src/people_graph_mcp/telegram-demo.json --db "../people-graph-demo.sqlite3"
people-graph-import fixtures/whatsapp-demo.txt --db "../people-graph-demo.sqlite3" --chat-title "Astronomy Club"
people-graph-import fixtures/email-demo.mbox --db "../people-graph-demo.sqlite3"
people-graph-import fixtures/universal-demo.jsonl --db "../people-graph-demo.sqlite3"
```

For WhatsApp, give different chats different `--chat-title` values. Reuse the same title for each export of a chat. The title defaults to the filename without its extension.

In JSONL, keep `chat_id` stable across exports. Give messages that may be edited or referenced by `reply_to` an explicit, stable integer `msg_id`. This message is from [the JSONL fixture](fixtures/universal-demo.jsonl).

```json
{"chat_id":"saturn","chat_type":"user","sender_id":"bob","sender_name":"Bob","date":1786741260,"text":"I aligned the telescope with Vega."}
```

The importer streams and validates Telegram JSON before updating the database. It reads personal chats, private groups, and private or public supergroups. It skips channels, bot chats, Saved Messages, and deleted, service, forwarded, or via-bot messages. It uses the current text and original send time for edited messages. Direct chats with two observed senders and group replies with a visible parent create edges. Edge scores give more weight to recent interactions relative to the newest indexed message.

For mbox, each message needs a valid `From` and `Date`. The importer takes excerpts from plain-text bodies. `Message-ID` identifies the message. `References` and `In-Reply-To` group messages into threads. `In-Reply-To` links a reply to its parent, even if the parent arrives in a later import to the same database. Mail without those three headers is grouped by normalized subject and the addresses in `From`, `To`, and `Cc`. Threads with two observed senders, two participants, and no `Cc` create direct edges. Other threads can create reply edges when the parent is present. [mbox format](https://www.rfc-editor.org/rfc/rfc4155) · [Email message format](https://www.rfc-editor.org/rfc/rfc5322)

The importer prints counts for the input archive as JSON on stdout. Progress and warnings go to stderr. Use `--quiet` to suppress them. Exit codes are `0` for success, `1` for import or database errors, and `2` for invalid command-line arguments.

## Connect over MCP

The server connects to the client over stdio and reads one database. Use a database from [the import examples](#import-your-own-archive) or another database you imported. Replace the placeholders with absolute paths and include the executable extension where needed. In the configuration examples, use forward slashes in Windows paths.

### Claude Desktop

Add the server to `claude_desktop_config.json`. [Claude Desktop setup](https://modelcontextprotocol.io/docs/develop/connect-local-servers)

```json
{
  "mcpServers": {
    "people-graph": {
      "command": "<absolute-path-to-people-graph-mcp>",
      "args": ["--db", "<absolute-path-to-db>"]
    }
  }
}
```

### Codex

```sh
codex mcp add people-graph -- "<absolute-path-to-people-graph-mcp>" --db "<absolute-path-to-db>"
```

The command adds this entry to `~/.codex/config.toml`. You can also add it by hand.

```toml
[mcp_servers.people-graph]
command = "<absolute-path-to-people-graph-mcp>"
args = ["--db", "<absolute-path-to-db>"]
```

### Cursor

Put this entry in the project's `.cursor/mcp.json` or in `~/.cursor/mcp.json`. It launches directly from a checkout. [Cursor setup](https://cursor.com/guides/coding-agent-mcp)

```json
{
  "mcpServers": {
    "people-graph": {
      "command": "<absolute-path-to-python>",
      "args": ["-B", "<absolute-path-to-server.py>", "--db", "<absolute-path-to-db>"]
    }
  }
}
```

### Hermes Agent

Add this entry to `~/.hermes/config.yaml`. [Hermes MCP setup](https://hermes-agent.nousresearch.com/docs/user-guide/features/mcp)

```yaml
mcp_servers:
  people-graph:
    command: "<absolute-path-to-people-graph-mcp>"
    args: ["--db", "<absolute-path-to-db>"]
```

| Tool | What it returns |
| --- | --- |
| `people_search` | Finds senders and excerpts by `query`, with optional `person_id`, `chat_key`, `since`, `until`, `cursor`, and `limit`. Results include `chat_key`, `msg`, and `next_cursor`. |
| `people_graph` | Returns observed edges and their people, optionally narrowed by `person_id` and `limit`. |
| `people_portrait` | Takes a `person_id` and returns identity, up to 10 active chats, and up to 10 recent cited excerpts. |
| `people_edge_evidence` | Takes `source`, `target`, and `chat_key`, with optional `kind` and `limit`, and returns the direct messages or reply pairs behind an edge. |

MCP returns person IDs as decimal strings so Node.js and other JavaScript clients can parse them with `JSON.parse` without losing precision. Tools accept decimal strings or integers for person IDs.

Search for `telescope` in the sample archive. Use a returned person ID to open a portrait or find connections. For edge evidence, pass the endpoints and chat key from a graph result. The viewer supports chat and date filters and cursor pagination.

The server supports MCP revisions `2025-06-18`, `2025-03-26`, and `2024-11-05`. Newer revisions fall back to `2025-06-18`. Batch requests are supported on `2025-03-26`, and tool annotations are available on both 2025 revisions. [MCP stdio specification](https://modelcontextprotocol.io/specification/2025-06-18/basic/transports)

## Export the graph

The exporter opens the database read-only. Markdown produces Obsidian cards. GraphML works with Gephi, yEd, and Cytoscape. Gephi can also read GEXF. JSON includes portraits.

```sh
people-graph-export --db "../people-graph-demo.sqlite3" --format markdown --out "../people-graph-obsidian"
people-graph-export --db "../people-graph-demo.sqlite3" --format graphml --out "../people-graph.graphml"
people-graph-export --db "../people-graph-demo.sqlite3" --format gexf --out "../people-graph.gexf"
people-graph-export --db "../people-graph-demo.sqlite3" --format jgf --out "../people-graph.jgf"
people-graph-export --db "../people-graph-demo.sqlite3" --format json --out -
```

[JSON Graph Format v2 schema](https://github.com/jsongraph/json-graph-specification/blob/master/json-graph-schema_v2.json) · [GEXF 1.2 schema](https://github.com/gephi/gexf/blob/master/specs/1.2draft/gexf.xsd)

## Run from a clone

Run these commands from the repository root with a Python build that supports SQLite FTS5. To call the server's tools, start it through an MCP client.

```sh
python -B demo.py
python -B server.py --db "../people-graph-demo.sqlite3"
python -B viewer.py --db "../people-graph-demo.sqlite3" --open
```

The demo imports a sample Telegram chat export into a temporary database and opens the viewer in your browser. Use `--no-open` to open the printed URL yourself, `--db` to view an existing database, or `--port` to choose a port. The default `--port 0` picks a free port. Press Ctrl+C to stop the demo and clean up its temporary database.

All three scripts support `--version`. So do the five installed commands `people-graph-mcp`, `people-graph-import`, `people-graph-export`, `people-graph-viewer`, and `people-graph-demo`.

## Data and privacy

Import and browsing use local files and SQLite. The package has no runtime dependencies. The viewer binds to loopback and renders chat text as plain text. An MCP client may pass tool results to its model provider or logs.

The database holds sender names, selected chat titles, interaction metadata, and excerpts of up to 280 characters. The importer skips address books, profile sections, attachments, and service messages. Keep real exports and databases outside the repository and give them the same access controls as the source chats. Repeat `--allow-chat <chat_key>` with the server, viewer, demo, or exporter to expose only specific chats.

To remove an imported snapshot, stop any process using it and remove that database and its adjacent `-wal`, `-shm`, or `-journal` files.

## Tests

The tests use fictional senders and in-memory or temporary databases.

```sh
python -B -m unittest tests.test_import tests.test_mcp tests.test_queries tests.test_universal_io tests.test_viewer tests.test_demo
```

## License

[MIT](LICENSE)
