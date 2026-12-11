"""Open the local people graph viewer with a synthetic Telegram export."""

import argparse
from contextlib import closing
from importlib.resources import files
import json
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory

from . import __version__, viewer
from .export_scan import import_export
from .people_store import StoreError, connect


def main(argv=None):
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("--version", action="version", version=__version__)
    cli.add_argument("--db", help="Existing SQLite database (default: a temporary demo database)")
    cli.add_argument("--no-open", action="store_true", help="Do not open the default browser")
    viewer.add_server_arguments(cli, default_port=0)
    args = viewer.parse_server_args(cli, argv)

    if args.db is not None:
        viewer.serve(cli, args, args.db, open_browser=not args.no_open)
        return

    with TemporaryDirectory(prefix="people-graph-demo-") as directory:
        database = Path(directory) / "demo.sqlite"
        try:
            with files(__package__).joinpath("telegram-demo.json").open(encoding="utf-8") as source:
                export = json.load(source)
            with closing(connect(database)) as conn:
                import_export(conn, export)
        except (OSError, sqlite3.Error, StoreError, ValueError):
            cli.exit(1, "Could not initialize the demo database. Check temporary directory access and SQLite FTS5.\n")
        viewer.serve(cli, args, database, open_browser=not args.no_open)
