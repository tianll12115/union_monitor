import base64
import gzip
import io
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch
from urllib.error import HTTPError
import zlib

from triton import dashboard, discovery, rest_cache


JOBS = "/actions/runs/12/attempts/2/jobs"
URL = JOBS + "?per_page=100&page=1"
VERSION = "2022-11-28"
TAG = 'W/"ac80"'
ROWS = {"total_count": 1, "jobs": [{"id": 876, "status": "completed", "name": "中文"}]}


def response(data=ROWS, **headers):
    stream = io.BytesIO(gzip.compress(json.dumps(data).encode()))
    stream.headers = {"Content-Encoding": "gzip", "ETag": TAG, **headers}
    return stream


def error(status=304, **headers):
    return HTTPError(dashboard.API + URL, status, "error", headers, io.BytesIO())


class RestCacheTests(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.enterContext(patch.object(dashboard, "REQUEST_INTERVAL", 0))
        self.enterContext(patch("builtins.print"))

    def source(self, *responses):
        mock = Mock()
        mock.open.side_effect = responses
        api = dashboard.GitHub(session=mock, cache=rest_cache.RestCache(self.root))
        api.token = "DO-NOT-PERSIST"
        return api

    @staticmethod
    def tags(api):
        return [call.args[0].get_header("If-none-match") for call in api.session.open.call_args_list]

    def warm(self):
        api = self.source(response(**{"Set-Cookie": "DO-NOT-PERSIST"}))
        self.assertEqual(api.pages(JOBS, "jobs"), ROWS["jobs"])
        api.cache.commit()
        self.assertEqual(self.tags(api), [None])
        self.assertNotIn(b"DO-NOT-PERSIST", api.cache.path.read_bytes())
        return api.cache.path

    def test_each_observation_revalidates_body_and_200_replaces_304(self):
        path = self.warm()
        api = self.source(error(etag='"ac80"'))
        rows = dashboard.collect_attempt_jobs(api, {"id": 12}, 2)
        self.assertEqual(self.tags(api), [TAG])
        self.assertEqual(api.calls, 1)
        self.assertEqual(rows, ROWS["jobs"])
        self.assertEqual(api.cache.stats["jobs_eligible"], 1)
        self.assertEqual(api.cache.stats["jobs_304"], 1)
        rows[0]["name"] = "local mutation"
        api.cache.commit()
        api = self.source(response({"total_count": 0, "jobs": []}, ETag='"changed"'))
        self.assertEqual(api.pages(JOBS, "jobs"), [])
        self.assertEqual(self.tags(api), [TAG])
        api.cache.commit()
        api = self.source(error(ETag='"changed"', **{"Cache-Control": "private, no-store"}))
        self.assertEqual(api.pages(JOBS, "jobs"), [])
        self.assertEqual(self.tags(api), ['"changed"'])
        api.cache.commit()
        self.assertEqual(json.loads(path.read_bytes()), {})

    def test_no_cache_substitution_when_source_fails_or_validator_is_inconsistent(self):
        self.warm()
        for headers in ({}, {"ETag": '"wrong"'}):
            api = self.source(error(**headers), response())
            self.assertEqual(api.get(URL)[0], ROWS)
            self.assertEqual(self.tags(api), [TAG, None])
        for status in (403, 404):
            api = self.source(error(status))
            with self.assertRaises(RuntimeError if status == 403 else HTTPError):
                api.get(URL)
            self.assertEqual(api.calls, 1)
        api = self.source(error(ETag=TAG))
        with self.assertRaises(HTTPError):
            api.get(URL.replace("/2/", "/3/"))
        self.assertEqual(self.tags(api), [None])

    def test_discovery_requires_next_page_even_if_304_omits_link(self):
        start = dashboard.dt("2026-12-10T00:00:00Z")
        stop = dashboard.dt("2026-12-10T23:59:59Z")
        rows = [{"id": i} for i in range(101)]
        full = {"total_count": 101, "workflow_runs": rows[:100]}
        last = {"total_count": 101, "workflow_runs": rows[100:]}
        api = self.source(response(full, Link='<https://example.invalid>; rel="next"'), response(last))
        self.assertEqual(discovery.interval_runs(api, start, stop), rows)
        api.cache.commit()
        api = self.source(error(ETag=TAG), response({"workflow_runs": []}))
        with self.assertRaisesRegex(RuntimeError, "empty page contradicts"):
            discovery.interval_runs(api, start, stop)
        self.assertEqual(self.tags(api), [TAG, None])
        self.assertEqual(api.cache.stats["history_eligible"], 1)
        self.assertEqual(api.cache.stats["history_304"], 1)
        api = self.source(error(ETag=TAG), response(last))
        self.assertEqual(discovery.interval_runs(api, start, stop), rows)

    def test_identity_version_and_attempt_isolation(self):
        self.warm()
        api = self.source(response(), response())
        api.get(URL.replace("page=1", "page=2"))
        api.get(URL.replace("runs/12", "runs/34"))
        self.assertEqual(self.tags(api), [None, None])
        self.assertFalse(api.cache.page(dashboard.API + URL, "next-version").tag)
        for target in [dashboard.API + "/pulls/1", "https://api.github.com/graphql",
                       dashboard.API + URL + "&secret=1", dashboard.API.replace("triton-lang", "another") + URL]:
            self.assertIsNone(api.cache.page(target, VERSION))

    def test_skip_nonterminal_missing_validator_no_store_and_oversized_records(self):
        for reply in (response(ETag=""), response(ETag="bad\r\nx"),
                      response({"jobs": [{"status": "queued"}]}),
                      response({"jobs": None}), response([]),
                      response(**{"cache-control": "no-store"})):
            api = self.source(reply)
            api.get(URL)
            api.cache.commit()
            self.assertEqual(json.loads(api.cache.path.read_bytes()), {})
        with patch.object(rest_cache, "_MAX_PAGE", 10):
            api = self.source(response())
            self.assertEqual(api.get(URL)[0], ROWS)
            api.cache.commit()
            self.assertEqual(json.loads(api.cache.path.read_bytes()), {})
        with patch.dict(rest_cache._LIMITS, {"jobs": 1}):
            api = self.source(response())
            self.assertEqual(api.get(URL)[0], ROWS)
            api.cache.commit()
            self.assertEqual(api.cache.stats["over_budget"], 1)
            self.assertEqual(json.loads(api.cache.path.read_bytes()), {})

    def test_invalid_disk_state_never_sends_a_validator(self):
        path = self.warm()
        original = json.loads(path.read_bytes())
        key, record = next(iter(original.items()))
        broken = [b"bad json", b"[]", b'{"other": []}']
        invalid = [17, ["x", TAG, "{}"], ["x", "bad\nheader", record[2]], ["0", TAG, record[2]]]
        for packed in (b"bad", zlib.compress(b"{}")[:-1], zlib.compress(b"not json")):
            invalid.append([rest_cache._digest(key, TAG, packed), TAG, base64.b64encode(packed).decode()])
        for raw in broken + [json.dumps({key: r}).encode() for r in invalid]:
            path.write_bytes(raw)
            api = self.source(response())
            self.assertEqual(api.get(URL)[0], ROWS)
            self.assertEqual(self.tags(api), [None])
        path.write_text(json.dumps(original), encoding="utf-8")
        with patch.object(rest_cache, "_MAX_PAGE", 12):
            api = self.source(response())
            self.assertEqual(api.get(URL)[0], ROWS)
            self.assertEqual(self.tags(api), [None])
        with patch("triton.rest_cache.atomic_json", side_effect=OSError("read only")):
            api.cache.commit()
            self.assertEqual(api.cache.stats["write_failed"], 1)

    def test_cache_opt_in_success_only_and_never_historical(self):
        with patch.dict(os.environ, {"TRITON_REST_CACHE": str(self.root)}), \
                patch.object(dashboard, "_collect") as collect:
            collect.side_effect = RuntimeError("invalid evidence")
            with self.assertRaisesRegex(RuntimeError, "invalid evidence"):
                dashboard.collect()
            self.assertEqual(list(self.root.iterdir()), [])
            collect.side_effect = None
            collect.return_value = {"ok": True}
            dashboard.collect(as_of="2026-11-11T00:00:00Z")
            self.assertIsNone(collect.call_args.args[0].cache)
            self.assertEqual(dashboard.collect(), {"ok": True})
            self.assertTrue(collect.call_args.args[0].cache.path.is_file())
