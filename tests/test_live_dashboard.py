import base64
import hashlib
import json
import tempfile
import threading
import unittest
from pathlib import Path
from urllib.error import HTTPError
from urllib.request import ProxyHandler, Request, build_opener

from pmq.api import make_server
from pmq.store import QueueStore


class LiveDashboardTest(unittest.TestCase):
    def setUp(self):
        directory = self.enterContext(tempfile.TemporaryDirectory())
        self.path = str(Path(directory) / "queue.db")
        server = make_server(self.path, port=0, token="example")
        self.http = build_opener(ProxyHandler({}))
        thread = threading.Thread(
            target=server.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True
        )
        thread.start()
        self.addCleanup(server.server_close)
        self.addCleanup(thread.join)
        self.addCleanup(server.shutdown)
        host, port = server.server_address
        self.origin = f"http://{host}:{port}"
        self.url = f"{self.origin}/dashboard?view=queue&live=1"
        self.auth = {"Authorization": "Bearer example"}

    def snapshot(self, stream):
        line = stream.readline().decode().removeprefix("data: ")
        self.assertEqual(stream.readline(), b"\n")
        return json.loads(line)["html"]

    def test_snapshot_tracks_external_commit_and_reconnect(self):
        request = Request(self.url, headers=self.auth)
        with self.http.open(request, timeout=5) as stream:
            self.assertEqual(stream.headers.get_content_type(), "text/event-stream")
            self.assertIn("Agent queue", self.snapshot(stream))
            with QueueStore(self.path) as writer:
                writer.create_task("example", "New task while watching")
            self.assertIn("New task while watching", self.snapshot(stream))
        with self.http.open(request, timeout=5) as stream:
            self.assertIn("New task while watching", self.snapshot(stream))

    def test_stream_requires_authentication_and_rejects_cross_site_requests(self):
        for headers, status in (
            ({}, 401),
            ({**self.auth, "Sec-Fetch-Site": "cross-site"}, 403),
        ):
            request = Request(self.url, headers=headers)
            with self.assertRaises(HTTPError) as denied:
                self.http.open(request, timeout=3)
            self.assertEqual(denied.exception.code, status)
            denied.exception.close()

    def test_served_script_matches_content_security_policy(self):
        with self.http.open(
            Request(self.origin + "/dashboard", headers=self.auth), timeout=3
        ) as response:
            script = response.read().split(b"<script>")[1].split(b"</script>")[0]
            digest = base64.b64encode(hashlib.sha256(script).digest()).decode()
            self.assertIn(
                "sha256-" + digest, response.headers["Content-Security-Policy"]
            )
