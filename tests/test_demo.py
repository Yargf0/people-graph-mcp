from contextlib import closing, redirect_stdout
import http.client
from importlib.resources import files
from io import StringIO
import json
import os
from pathlib import Path
from queue import Empty, Queue
import subprocess
import sys
from tempfile import TemporaryDirectory
from threading import Thread
import unittest
from unittest.mock import patch
from urllib.parse import urlencode, urlsplit

from tests import FIXTURE, ROOT

from people_graph_mcp import __version__, demo, viewer
from people_graph_mcp.people_store import connect


LAUNCHER = ROOT / "demo.py"
# Let the parent trigger Python's Ctrl+C path on both Windows and POSIX.
GRACEFUL_LAUNCH = """
import _thread
import runpy
import sys
from threading import Thread

def interrupt_on_input():
    sys.stdin.readline()
    _thread.interrupt_main()

sys.argv = sys.argv[1:]
Thread(target=interrupt_on_input, daemon=True).start()
runpy.run_path(sys.argv[0], run_name="__main__")
"""


class DemoCLITests(unittest.TestCase):
    def run_demo(self, *args):
        return subprocess.run(
            [sys.executable, "-B", str(LAUNCHER), *args], cwd=ROOT,
            capture_output=True, text=True, timeout=10,
        )

    def test_version_through_root_launcher(self):
        result = self.run_demo("--version")
        self.assertEqual((result.returncode, result.stdout.strip(), result.stderr), (0, __version__, ""))

    def test_rejects_non_loopback_host(self):
        result = self.run_demo("--host", "0.0.0.0")
        self.assertEqual((result.returncode, result.stdout), (2, ""))
        self.assertIn("--host must be 127.0.0.1, localhost, or ::1", result.stderr)

    def test_packaged_fixture_is_readable(self):
        bundled = files("people_graph_mcp").joinpath("telegram-demo.json")
        self.assertEqual(bundled.read_bytes(), FIXTURE.read_bytes())

    def test_existing_database_opens_in_browser_by_default(self):
        with TemporaryDirectory() as directory:
            database = Path(directory) / "existing.sqlite"
            with closing(connect(database)):
                original = database.read_bytes()
            with (redirect_stdout(StringIO()) as stdout,
                  patch.object(viewer.webbrowser, "open") as open_browser,
                  patch.object(viewer._ViewerServer, "serve_forever", side_effect=KeyboardInterrupt)):
                demo.main(["--db", str(database)])
            url = stdout.getvalue().strip()
            self.assertTrue(urlsplit(url).port)
            open_browser.assert_called_once_with(url)
            self.assertEqual(database.read_bytes(), original)

    def test_ephemeral_demo_from_another_directory(self):
        with TemporaryDirectory() as directory:
            env = dict(os.environ, TMPDIR=directory, TEMP=directory, TMP=directory)
            with subprocess.Popen(
                [sys.executable, "-B", "-E", "-c", GRACEFUL_LAUNCH, str(LAUNCHER), "--no-open"],
                cwd=directory, env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                stderr=subprocess.PIPE, text=True,
            ) as process:
                ready = Queue()
                Thread(target=lambda: ready.put(process.stdout.readline()), daemon=True).start()
                try:
                    try:
                        line = ready.get(timeout=10)
                    except Empty:
                        self.fail("Demo did not report its listening address")
                    address = urlsplit(line.strip())
                    self.assertTrue(address.port)
                    self.assertEqual(line, f"http://127.0.0.1:{address.port}\n")
                    databases = list(Path(directory).glob("people-graph-demo-*/demo.sqlite"))
                    self.assertEqual(len(databases), 1)

                    overview = self.api(address, "/api/graph")
                    people = {node["display_name"]: node["id"] for node in overview["nodes"]}
                    self.assertEqual(set(people), {"Alice", "Bob", "Charlie", "Dana"})
                    edge = next(edge for edge in overview["edges"]
                                if {edge["source"], edge["target"]} == {people["Alice"], people["Bob"]})
                    query = urlencode({key: edge[key] for key in ("source", "target", "chat_key", "kind")})
                    evidence = self.api(address, "/api/edge?" + query)
                    excerpts = [row["excerpt"] for row in evidence["evidence"]]
                    self.assertIn("Can you bring the telescope?", excerpts)
                    self.assertIn("I can bring the telescope.", excerpts)

                    stdout, stderr = process.communicate(input="stop\n", timeout=10)
                    self.assertEqual((process.returncode, stdout, stderr), (0, "", ""))
                    self.assertEqual(list(Path(directory).iterdir()), [])
                finally:
                    if process.poll() is None:
                        process.kill()
                        process.wait(timeout=10)

    def api(self, address, path):
        with closing(http.client.HTTPConnection(address.hostname, address.port, timeout=5)) as client:
            client.request("GET", path)
            with client.getresponse() as response:
                self.assertEqual(response.status, 200)
                return json.load(response)
