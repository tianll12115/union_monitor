"""Bounded validators for public GitHub Actions pages, separate from evidence."""
import base64
import hashlib
import json
import re
import zlib
from collections import Counter
from pathlib import Path
from threading import Lock

from repository_store import atomic_json


# The full request URI and API version bind each stored representation. Never
# cache GraphQL, PRs, response headers containing credentials, or arbitrary URLs.
_PAGE = re.compile(
    r"https://api\.github\.com/repos/triton-lang/triton-ascend/actions/runs"
    r"(?:/(?P<jobs>[0-9]+)/attempts/[0-9]+/jobs\?|\?created=[0-9ATZ.%-]+&)"
    r"per_page=100&page=[1-9][0-9]*"
)
_ETAG = re.compile(r'(?:W/)?"[a-zA-Z0-9._:-]{1,128}"')
_MIB = 1024 ** 2
_LIMITS = {"jobs": 8 * _MIB, "history": 40 * _MIB}
_MAX_PAGE = 8 * _MIB


def _tag(headers):
    value = next((v for k, v in headers.items() if k.lower() == "etag"), "")
    return value if _ETAG.fullmatch(value) else ""


def _digest(key, tag, body):
    return hashlib.sha256(key.encode() + tag.encode() + body).hexdigest()


def _storable(headers):
    return not any(key.lower() == "cache-control" and "no-store" in value.lower()
                   for key, value in headers.items())


class RestCache:
    """Cache only response bodies validated by the server on every observation.

    The old generation is read-only. Only pages observed this run are retained,
    once all collectors have joined. A damaged local record is always a miss.
    """

    def __init__(self, root):
        self.path = Path(root) / "pages-v1.json"
        self._prior = {}
        self._current = {}
        self._bytes = Counter()
        self._lock = Lock()
        self.stats = Counter()
        try:
            if self.path.stat().st_size <= sum(_LIMITS.values()) + 2:
                saved = json.loads(self.path.read_bytes())
                if isinstance(saved, dict):
                    self._prior = saved
        except (OSError, ValueError, RecursionError):
            pass

    def page(self, target, version):
        match = _PAGE.fullmatch(target)
        if not match:
            return None
        kind = "jobs" if match["jobs"] else "history"
        key = hashlib.sha256((version + " " + target).encode()).hexdigest()
        return _Page(self, kind, key)

    def commit(self):
        try:
            atomic_json(self.path, self._current)
        except OSError:
            self.stats["write_failed"] += 1
        print("Triton conditional GET " + json.dumps(dict(self.stats), sort_keys=True), flush=True)


class _Page:
    def __init__(self, cache, kind, key):
        self.cache, self.kind, self.key = cache, kind, key
        self.tag = ""
        self._record = cache._prior.get(key)
        if self._record is None:
            return
        try:
            digest, tag, encoded = self._record
            if not isinstance(tag, str) or not _ETAG.fullmatch(tag):
                return
            body = base64.b64decode(encoded, validate=True)
            if digest != _digest(key, tag, body):
                return
            decoder = zlib.decompressobj()
            raw = decoder.decompress(body, _MAX_PAGE + 1)
            if not decoder.eof or decoder.unused_data or len(raw) > _MAX_PAGE:
                return
            self.data, self.has_next = json.loads(raw)
            self.tag = tag
            with cache._lock:
                cache.stats[f"{kind}_eligible"] += 1
        except (ValueError, TypeError, zlib.error, RecursionError):
            return

    def confirmed(self, headers):
        # Weak and strong forms compare equally for If-None-Match. A missing
        # or different validator warrants a fresh, unconditional request.
        if not self.tag or self.tag.removeprefix("W/") != _tag(headers).removeprefix("W/"):
            return False
        if _storable(headers):
            self._retain(self._record, "304")
        return True

    def observe(self, data, headers):
        tag = _tag(headers)
        if not tag or not isinstance(data, dict) or not _storable(headers):
            return
        if self.kind == "history":
            # A short page needs fresh Link evidence to establish the end.
            # For a full page discovery always requests the next page.
            rows = data.get("workflow_runs")
            if not isinstance(rows, list) or len(rows) != 100:
                return
        else:
            jobs = data.get("jobs")
            if not isinstance(jobs, list) or any(
                not isinstance(job, dict) or job.get("status") != "completed" for job in jobs
            ):
                return
        link = next((v for k, v in headers.items() if k.lower() == "link"), "")
        has_next = 'rel="next"' in link or "rel='next'" in link
        raw = json.dumps([data, has_next], ensure_ascii=False, separators=(",", ":")).encode()
        if len(raw) > _MAX_PAGE:
            return
        body = zlib.compress(raw, level=3)
        self._retain([_digest(self.key, tag, body), tag, base64.b64encode(body).decode()], "200")

    def _retain(self, record, status):
        cache = self.cache
        size = len(self.key) + len(json.dumps(record)) + 4
        with cache._lock:
            cache.stats[f"{self.kind}_{status}"] += 1
            if cache._bytes[self.kind] + size <= _LIMITS[self.kind]:
                cache._current[self.key] = record
                cache._bytes[self.kind] += size
            else:
                cache.stats["over_budget"] += 1
