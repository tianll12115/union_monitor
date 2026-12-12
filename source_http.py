"""Single-origin HTTPS reads for the lifetime of a collector run."""

import http.client
import time
import urllib.error
import urllib.request
from contextlib import contextmanager
from copy import deepcopy
from queue import Empty, LifoQueue
from threading import Lock


class HTTPSGetSession:
    """Reuse fully consumed connections, never response data or credentials.

    Only the current borrower touches a socket. The caller bounds concurrency
    and must join its workers before closing the session.
    """

    def __init__(self, host, *, timeout, interval=0):
        self.host = host
        self.timeout = timeout
        self.interval = interval
        self._idle = LifoQueue()
        self._limit_lock = Lock()
        self._next = 0
        proxies = urllib.request.getproxies()
        self._proxy = bool(proxies.get("https") or proxies.get("all"))

    def cooldown(self, seconds):
        """A rate-limit response applies to all workers on this origin."""
        with self._limit_lock:
            self._next = max(self._next, time.monotonic() + seconds)

    def _reserve(self):
        while True:
            with self._limit_lock:
                now = time.monotonic()
                if now >= self._next:
                    self._next = now + self.interval
                    return
                delay = self._next - now
            # Do not hold the lock while waiting. Another response can extend
            # the common backoff, in which case the deadline must be rechecked.
            time.sleep(delay)

    @contextmanager
    def open(self, request):
        if (request.type != "https" or request.host != self.host or
                request.get_header("Host", self.host) != self.host or
                request.get_method() != "GET" or request.data is not None):
            raise ValueError("HTTPS session requires a same-origin GET")
        self._reserve()
        if self._proxy:
            # ProxyHandler rewrites the host in place. Keep retries on the
            # original URL and never forward the origin's token on redirects.
            request = deepcopy(request)
            if "Authorization" in request.headers:
                token = request.headers.pop("Authorization")
                request.add_unredirected_header("Authorization", token)
            try:
                upstream = urllib.request.urlopen(request, timeout=self.timeout)
            except urllib.error.HTTPError as error:
                error.close()
                raise
            with upstream as response:
                yield response
            return

        try:
            connection = self._idle.get_nowait()
        except Empty:
            connection = http.client.HTTPSConnection(self.host, timeout=self.timeout)
        reusable = False
        try:
            connection.request("GET", request.selector, headers=dict(request.header_items()))
            with connection.getresponse() as response:
                # Do not follow redirects or send credentials to another host.
                if not 200 <= response.status < 300:
                    with urllib.error.HTTPError(
                        request.full_url, response.status, response.reason, response.headers, response,
                    ) as error:
                        raise error
                yield response
                reusable = response.isclosed() and not response.will_close
        finally:
            if reusable:
                self._idle.put_nowait(connection)
            else:
                connection.close()

    def close(self):
        while True:
            try:
                connection = self._idle.get_nowait()
            except Empty:
                return
            connection.close()
