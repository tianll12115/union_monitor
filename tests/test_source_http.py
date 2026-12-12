"""Exercise the collector's HTTP/1.1 transport without contacting upstream."""

import http.client
import io
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch

from collect import Client
from source_http import HTTPSGetSession


HOST = "api.gitcode.com"
ORIGIN = "https://" + HOST


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    disable_nagle_algorithm = True

    def log_message(self, *args):
        pass

    def handle(self):
        try:
            super().handle()
        except (ConnectionResetError, ConnectionAbortedError):
            # The client deliberately discards unread responses.
            pass

    def do_GET(self):
        requests = self.server.requests
        requests.append((self.path, self.headers.get("Authorization")))
        if self.server.barrier:
            self.server.barrier.wait(timeout=5)
        status, headers, body = self.server.responses.pop(0) if self.server.responses else (200, {}, b"{}")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(headers.pop("Content-Length", len(body))))
        for key, value in headers.items():
            self.send_header(key, value)
        self.end_headers()
        self.wfile.write(body)


class SourceSessionTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        thread = threading.Thread(target=cls.server.serve_forever, args=(0.02,), daemon=True)
        thread.start()
        cls.addClassCleanup(cls.server.server_close)
        cls.addClassCleanup(thread.join, 2)
        cls.addClassCleanup(cls.server.shutdown)

    def setUp(self):
        self.server.requests = []
        self.server.responses = []
        self.server.barrier = None
        self.connections = []
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch("source_http.urllib.request.getproxies", return_value={}))
        self.enterContext(patch("source_http.http.client.HTTPSConnection", side_effect=self.connect))
        self.session = HTTPSGetSession(HOST, timeout=40)
        self.addCleanup(self.session.close)
        self.client = Client(self.root, gitcode_token="test-only", gitcode_session=self.session)

    def connect(self, host, *, timeout):
        self.assertEqual((host, timeout), (HOST, 40))
        connection = http.client.HTTPConnection(*self.server.server_address, timeout=5)
        self.connections.append(connection)
        return connection

    def test_reuses_one_connection_across_clients_without_reusing_auth_or_data(self):
        self.server.responses = [(200, {}, b'{"id":1}'), (200, {}, b'{"id":2}')]
        anonymous = Client(self.root / "other", gitcode_session=self.session)
        self.assertEqual(self.client.get(ORIGIN + "/runs?page=1"), {"id": 1})
        self.assertEqual(anonymous.get(ORIGIN + "/runs?page=2"), {"id": 2})
        self.assertEqual(self.server.requests, [
            ("/runs?page=1", "Bearer test-only"), ("/runs?page=2", None),
        ])
        self.assertEqual(len(self.connections), 1)
        self.assertIsNotNone(self.connections[0].sock)
        self.session.close()
        self.assertIsNone(self.connections[0].sock)

    def test_parallel_reads_never_borrow_the_same_active_socket(self):
        self.server.barrier = threading.Barrier(2)
        with ThreadPoolExecutor(max_workers=2) as pool:
            for page in range(2):
                paths = [ORIGIN + f"/runs/{page}/{index}" for index in range(2)]
                self.assertEqual(list(pool.map(self.client.get, paths)), [{}, {}])
        self.assertEqual(len(self.connections), 2)
        self.assertEqual(len(self.server.requests), 4)

    def test_redirect_is_rejected_before_following_location(self):
        self.server.responses = [(302, {"Location": "https://other.example/private"}, b"")]
        with self.assertRaises(urllib.error.HTTPError) as failure:
            self.client.get(ORIGIN + "/redirect")
        self.assertEqual(failure.exception.code, 302)
        self.assertEqual(self.server.requests, [("/redirect", "Bearer test-only")])
        self.assertIsNone(self.connections[0].sock)

    def test_proxy_stays_on_urllib_and_credentials_are_not_redirected(self):
        with patch("urllib.request.getproxies", return_value={"https": "http://proxy.example"}):
            session = HTTPSGetSession(HOST, timeout=40)
        req = urllib.request.Request(ORIGIN + "/runs", headers={"Authorization": "Bearer ephemeral"})
        def proxy(request, *, timeout):
            self.assertEqual(timeout, 40)
            self.assertEqual(request.get_header("Authorization"), "Bearer ephemeral")
            self.assertNotIn("Authorization", request.headers)
            request.set_proxy("proxy.example", "http")
            return io.BytesIO(b"proxy")

        with patch("urllib.request.urlopen", side_effect=proxy):
            for _ in range(2):
                with session.open(req) as response:
                    self.assertEqual(response.read(), b"proxy")
                self.assertEqual(req.host, HOST)
        self.assertFalse(self.connections)

    def test_rejects_untrusted_schemes_hosts_and_non_get(self):
        for request in [
            urllib.request.Request("http://api.gitcode.com/test"),
            urllib.request.Request("https://api.gitcode.com.example/test"),
            urllib.request.Request(ORIGIN, headers={"Host": "example.org"}),
            urllib.request.Request(ORIGIN, data=b"{}"),
            urllib.request.Request(ORIGIN, method="DELETE"),
        ]:
            with self.subTest(url=request.full_url, method=request.get_method()), self.assertRaises(ValueError):
                with self.session.open(request):
                    self.fail("unsafe request accepted")
        self.assertFalse(self.connections)

    def test_jenkins_never_gets_a_gitcode_socket_or_token(self):
        with patch("urllib.request.urlopen") as fallback:
            response = fallback.return_value.__enter__.return_value
            response.headers = {"Content-Type": "application/json"}
            response.read.return_value = b"{}"
            self.assertEqual(self.client.get("https://ci.openeuler.openatom.cn/test"), {})
            self.assertIsNone(fallback.call_args.args[0].get_header("Authorization"))
        self.assertFalse(self.connections)

    def test_body_failure_status_and_short_read_each_discard_socket_and_retry(self):
        self.server.responses = [
            (200, {}, b"not json"), (503, {}, b""),
            (200, {"Content-Length": "100", "Connection": "close"}, b"{}"),
            (200, {}, b'{"fresh":true}'),
        ]
        with patch("collect.time.sleep") as sleep:
            self.assertEqual(self.client.get(ORIGIN + "/retry"), {"fresh": True})
        self.assertEqual([call.args[0] for call in sleep.call_args_list], [1, 2, 4])
        self.assertEqual(len(self.connections), 4)
        self.assertTrue(all(c.sock is None for c in self.connections[:-1]))
        self.assertEqual(len(list(self.root.glob("*.json"))), 1)

    def test_unconsumed_and_server_closed_responses_cannot_return_to_the_pool(self):
        with self.session.open(urllib.request.Request(ORIGIN + "/first")):
            pass
        self.server.responses = [(200, {"Connection": "close"}, b"{}")]
        self.client.get(ORIGIN + "/last")
        self.assertEqual(len(self.connections), 2)
        self.assertTrue(all(c.sock is None for c in self.connections))

    def test_429_extends_shared_deadline_including_the_last_failed_attempt(self):
        self.session.interval = 0.1
        self.server.responses = [(429, {"Retry-After": n}, b"") for n in ("2", "bad", "0", "130", "45")]
        clock = 100.0
        delays = []

        def advance(delay):
            nonlocal clock
            delays.append(round(delay, 2))
            clock += delay
            if len(delays) == 1:
                # Another response arrives while this worker is sleeping.
                self.session.cooldown(3)
                self.session.cooldown(1)

        with patch("source_http.time") as timer:
            timer.monotonic.side_effect = lambda: clock
            timer.sleep.side_effect = advance
            with self.assertRaises(urllib.error.HTTPError) as failure:
                self.client.get(ORIGIN + "/throttled")
            self.assertEqual(failure.exception.code, 429)
            other = Client(self.root / "another", gitcode_session=self.session)
            self.assertEqual(other.get(ORIGIN + "/another"), {})
            self.assertEqual(other.get(ORIGIN + "/next"), {})
        self.assertEqual(delays, [2, 3, 60, 1, 120, 45, 0.1])
        self.assertEqual(len(self.connections), 6)

    def test_proxy_transport_timeout_and_permanent_error_keep_retry_limits(self):
        with patch("urllib.request.getproxies", return_value={"https": "http://proxy.example"}):
            self.client.gitcode_session = HTTPSGetSession(HOST, timeout=40)
        with patch("urllib.request.urlopen", side_effect=TimeoutError()), patch("collect.time.sleep") as sleep:
            with self.assertRaises(TimeoutError):
                self.client.get(ORIGIN + "/timeout")
        self.assertEqual([call.args[0] for call in sleep.call_args_list], [1, 2, 4, 8])
        error = urllib.error.HTTPError(ORIGIN, 401, "unauthorized", {}, None)
        with patch("urllib.request.urlopen", side_effect=error) as request:
            with self.assertRaises(urllib.error.HTTPError):
                self.client.get(ORIGIN + "/auth")
            self.assertEqual(request.call_count, 1)
