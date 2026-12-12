"""REQ-013: cold/warm cache and daily→incremental chain acceptance.

These tests replay the production sequence against the real artifacts: the
workflow's Python restore command and bundle gate are executed in temporary trees.

  warm cache A → daily update B → incremental publish ends at B (AC01)
  cold cache → fallback-site restore → complete bundle only (AC02)
  cache hit carrying an invalid artifact → publish blocked (AC03)

Restore logs successful fallback sources, cache hits and mirrored files.
The bundle gate records the exact fingerprint of the restored bytes.
"""
import json
import io
import shutil
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import MagicMock, patch
from urllib.error import HTTPError, URLError

from scripts.restore_ubs_snapshot import download, main, restore

from test_bundle_verifier import (SHARED_CACHE_PATHS, fingerprint_of, run_verifier,
                                  sharded_actions_files, write_actions_files, write_bundle)

A_GENERATED_AT = '2026-10-08T03:01:57+00:00'
B_GENERATED_AT = '2026-10-09T03:01:57+00:00'


def run_ensure(workspace, fallback_url):
    output = io.StringIO()
    with patch('sys.argv', ['restore_ubs_snapshot', '--root', str(workspace), '--site', fallback_url]), \
            redirect_stdout(output):
        code = main()
    return code, output.getvalue()


def copy_shared(source, target):
    """Move exactly the workflow's shared-cache path set between trees."""
    for rel in SHARED_CACHE_PATHS:
        src, dst = source / rel, target / rel
        if src.is_dir():
            if dst.exists():
                shutil.rmtree(dst)
            shutil.copytree(src, dst)
        elif src.exists():
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src, dst)


def publish_site(bundle, site):
    """Lay out a bundle's web/data as the fallback site (<site>/data/...)."""
    (site / 'data').mkdir(parents=True, exist_ok=True)
    shutil.copytree(bundle / 'web' / 'data', site / 'data', dirs_exist_ok=True)


class CacheChainTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix='ubs-chain-'))
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)

    def site_url(self, site):
        return site.resolve().as_uri()

    def test_warm_cache_daily_update_publishes_b_not_a(self):
        # REQ-013 AC01: warm cache A → daily update B → incremental publishes B.
        bundle_a, bundle_b = self.tmp / 'A', self.tmp / 'B'
        write_bundle(bundle_a, generated_at=A_GENERATED_AT)
        write_bundle(bundle_b, generated_at=B_GENERATED_AT, pr_count=2)
        _, out = run_verifier(bundle_a, '--write-manifest')
        fp_a = fingerprint_of(out)
        _, out = run_verifier(bundle_b, '--write-manifest')
        fp_b = fingerprint_of(out)
        self.assertNotEqual(fp_a, fp_b)

        cache = self.tmp / 'cache'
        copy_shared(bundle_a, cache)          # yesterday's daily saved A
        copy_shared(bundle_b, cache)          # today's daily saved B over it
        site = self.tmp / 'site'
        publish_site(bundle_a, site)          # the live site still serves A

        workspace = self.tmp / 'incremental'
        copy_shared(cache, workspace)         # the incremental restores the cache
        code, log = run_ensure(workspace, self.site_url(site))
        self.assertEqual(code, 0, log)
        self.assertIn('summary: cache=5 fallback=0 mirrored=0', log)
        code, out = run_verifier(workspace, '--ensure-manifest')
        self.assertEqual(code, 0, out)
        self.assertIn('manifest=verified', out)
        self.assertEqual(fingerprint_of(out), fp_b)
        print(f'[chain] AC01 warm-cache: A={fp_a} B={fp_b} published={fingerprint_of(out)}')
        self.assertEqual((workspace / 'web/data/repositories.json').read_bytes(),
                         (bundle_b / 'web/data/repositories.json').read_bytes())
        self.assertNotEqual((workspace / 'web/data/repositories.json').read_bytes(),
                            (bundle_a / 'web/data/repositories.json').read_bytes())
        for name in ('ubs-engine', 'ubs-comm'):
            self.assertEqual((workspace / f'web/data/repos/{name}.json').read_bytes(),
                             (bundle_b / f'web/data/repos/{name}.json').read_bytes())

    def test_cold_start_restores_complete_bundle_from_fallback_site(self):
        # REQ-013 AC02: cold cache → the fallback restore must pass the bundle
        # gate before anything publishes.
        bundle = self.tmp / 'B'
        write_bundle(bundle, generated_at=B_GENERATED_AT, pr_count=2)
        _, out = run_verifier(bundle, '--write-manifest')
        fp = fingerprint_of(out)
        site = self.tmp / 'site'
        publish_site(bundle, site)
        workspace = self.tmp / 'incremental'
        workspace.mkdir()                     # cold: nothing restored from cache
        code, log = run_ensure(workspace, self.site_url(site))
        self.assertEqual(code, 0, log)
        self.assertIn('summary: cache=0 fallback=5 mirrored=4', log)
        code, out = run_verifier(workspace, '--ensure-manifest')
        self.assertEqual(code, 0, out)
        self.assertIn('manifest=verified', out)
        self.assertEqual(fingerprint_of(out), fp)
        print(f'[chain] AC02 cold-start: site={fp} published={fingerprint_of(out)}')

    def test_cold_start_missing_snapshot_blocks_deploy_beyond_non_empty_index(self):
        # REQ-013 AC02: a non-empty index alone must not count as success when
        # a referenced snapshot is unavailable.
        bundle = self.tmp / 'B'
        write_bundle(bundle, generated_at=B_GENERATED_AT)
        run_verifier(bundle, '--write-manifest')
        site = self.tmp / 'site'
        publish_site(bundle, site)
        (site / 'data/repos/ubs-comm.json').unlink()
        workspace = self.tmp / 'incremental'
        workspace.mkdir()
        code, log = run_ensure(workspace, self.site_url(site))
        self.assertEqual(code, 1, log)
        self.assertIn('refusing to deploy', log)
        self.assertIn('/data/repos/ubs-comm.json', log)
        code, out = run_verifier(workspace, '--ensure-manifest')
        self.assertNotEqual(code, 0)          # ...but the bundle gate blocks the deploy
        self.assertIn('ubs-comm', out)
        print('[chain] AC02 negative: missing snapshot → deploy blocked despite non-empty index')

    def test_missing_index_after_fallback_refuses_to_deploy(self):
        # REQ-013 AC02: with no index from cache or fallback the run fails loud.
        bundle = self.tmp / 'B'
        write_bundle(bundle)
        workspace = self.tmp / 'incremental'
        copy_shared(bundle, workspace)
        (workspace / 'web/data/repositories.json').unlink()
        (workspace / 'data/repositories.json').unlink()
        code, log = run_ensure(workspace, self.site_url(self.tmp / 'void'))
        self.assertEqual(code, 1, log)
        self.assertIn('refusing to deploy', log)
        print('[chain] AC02 guard: index missing everywhere → exit 1')

    def test_cache_hit_with_invalid_artifact_blocks_publish(self):
        # REQ-013 AC03: a cache hit carrying a mixed-version artifact (B index +
        # stale A-vintage snapshot pair) must not publish — the fingerprint gate
        # blocks it even though every file parses and the mirrors agree.
        bundle_a, bundle_b = self.tmp / 'A', self.tmp / 'B'
        write_bundle(bundle_a, generated_at=A_GENERATED_AT)
        write_bundle(bundle_b, generated_at=B_GENERATED_AT, pr_count=2)
        run_verifier(bundle_a, '--write-manifest')
        _, out = run_verifier(bundle_b, '--write-manifest')
        fp_b = fingerprint_of(out)
        cache = self.tmp / 'cache'
        copy_shared(bundle_b, cache)
        for rel in ('web/data/repos/ubs-comm.json', 'data/repos/ubs-comm.json'):
            shutil.copy2(bundle_a / rel, cache / rel)  # coherent old-vintage pair
        workspace = self.tmp / 'incremental'
        copy_shared(cache, workspace)
        code, log = run_ensure(workspace, self.site_url(self.tmp / 'void'))
        self.assertEqual(code, 0, log)        # ensure sees complete files...
        self.assertIn('summary: cache=5 fallback=0 mirrored=0', log)
        code, out = run_verifier(workspace, '--ensure-manifest')
        self.assertNotEqual(code, 0)          # ...but the manifest gate blocks the deploy
        self.assertIn('manifest mismatch', out)
        self.assertIn('repos/ubs-comm.json', out)
        print(f'[chain] AC03 invalid-cache: expected {fp_b} → blocked (mixed ubs-comm vintage)')

    def test_cold_start_empty_snapshot_file_blocks_deploy(self):
        # REQ-020 AC01: a fallback site serving a 0-byte snapshot "restores"
        # as HTTP 200. An empty body is rejected before collection.
        bundle = self.tmp / 'B'
        write_bundle(bundle, generated_at=B_GENERATED_AT, pr_count=2)
        run_verifier(bundle, '--write-manifest')
        site = self.tmp / 'site'
        publish_site(bundle, site)
        (site / 'data/repos/ubs-comm.json').write_bytes(b'')
        workspace = self.tmp / 'incremental'
        workspace.mkdir()
        code, log = run_ensure(workspace, self.site_url(site))
        self.assertEqual(code, 1, log)
        self.assertIn('missing or empty', log)
        code, out = run_verifier(workspace, '--ensure-manifest')
        self.assertNotEqual(code, 0)
        self.assertIn('ubs-comm', out)
        self.assertIn('missing', out)
        print('[chain] REQ-020 AC01: empty restored snapshot → deploy blocked')

    def test_pending_and_first_failed_entries_restore_without_fake_success(self):
        # REQ-020 AC02: pending / first-failed repositories have no snapshot
        # on the site and should remain uncollected without fallback calls.
        bundle = self.tmp / 'B'
        write_bundle(bundle, generated_at=B_GENERATED_AT, pr_count=2)
        index_path = bundle / 'web/data/repositories.json'
        index = json.loads(index_path.read_text('utf-8'))
        index['repositories'] += [
            {'name': 'ubs-virt', 'repository': 'openeuler/ubs-virt',
             'status': 'pending', 'snapshot': None, 'meta': None},
            {'name': 'ubs-io', 'repository': 'openeuler/ubs-io',
             'status': 'failed', 'snapshot': None, 'meta': None,
             'error': 'collect failed'},
        ]
        updated = json.dumps(index, ensure_ascii=False)
        index_path.write_text(updated, 'utf-8')
        (bundle / 'data/repositories.json').write_text(updated, 'utf-8')
        code, out = run_verifier(bundle, '--write-manifest')
        self.assertEqual(code, 0, out)
        site = self.tmp / 'site'
        publish_site(bundle, site)
        workspace = self.tmp / 'incremental'
        workspace.mkdir()
        code, log = run_ensure(workspace, self.site_url(site))
        self.assertEqual(code, 0, log)
        self.assertIn('summary: cache=0 fallback=5 mirrored=4', log)
        self.assertNotIn('ubs-virt.json', log)
        self.assertNotIn('ubs-io.json', log)
        code, out = run_verifier(workspace, '--ensure-manifest')
        self.assertEqual(code, 0, out)
        self.assertIn('manifest=verified', out)
        self.assertFalse((workspace / 'web/data/repos/ubs-virt.json').exists())
        self.assertFalse((workspace / 'web/data/repos/ubs-io.json').exists())
        print('[chain] REQ-020 AC02: pending/first-failed restore without fabricated snapshots')

    def test_warm_actions_only_snapshot_makes_zero_network_calls(self):
        web = self.tmp / 'web' / 'data'
        web.mkdir(parents=True)
        index = {'actions_snapshot': True, 'repositories': [
            {'name': f'ubs-{number}', 'repository': f'openeuler/ubs-{number}',
             'status': 'pending', 'snapshot': None}
            for number in range(9)
        ]}
        (web / 'repositories.json').write_text(json.dumps(index), 'utf-8')
        (web / 'ubs-actions.json').write_text(json.dumps({
            'project_id': 'ubs', 'collector': 'gitcode-actions-v1', 'errors': [],
            'repositories': {'gitcode:' + row['repository']: {} for row in index['repositories']},
        }), 'utf-8')
        code, output = run_verifier(self.tmp, '--write-manifest')
        self.assertEqual(code, 0, output)
        with patch('scripts.restore_ubs_snapshot.download') as fetch:
            restore(self.tmp, 'https://example.test/monitor')
        fetch.assert_not_called()

    def test_actions_shards_restore_from_a_cold_site_and_reuse_a_warm_cache(self):
        bundle = self.tmp / 'actions'
        files = sharded_actions_files()
        write_actions_files(bundle, files)
        code, output = run_verifier(bundle, '--write-manifest')
        self.assertEqual(code, 0, output)
        manifest = (bundle / 'web/data/ubs-manifest.json').read_bytes()
        site = self.tmp / 'site'
        publish_site(bundle, site)
        cold = self.tmp / 'cold'
        code, output = run_ensure(cold, self.site_url(site))
        self.assertEqual(code, 0, output)
        self.assertIn('cache=0 fallback=5 mirrored=1', output)
        for relative, body in files.items():
            self.assertEqual((cold / 'web/data' / relative).read_bytes(), body)
        self.assertFalse((cold / 'data/repos/actions').exists())
        self.assertEqual((cold / 'web/data/ubs-manifest.json').read_bytes(), manifest)
        warm = self.tmp / 'warm'
        copy_shared(cold, warm)
        with patch('scripts.restore_ubs_snapshot.download') as download_file:
            restore(warm, self.site_url(site))
        download_file.assert_not_called()
        code, output = run_verifier(warm, '--ensure-manifest')
        self.assertEqual(code, 0, output)
        self.assertEqual((warm / 'web/data/ubs-manifest.json').read_bytes(), manifest)

    def test_actions_shards_are_restored_when_missing_and_not_replaced_by_the_monolith(self):
        bundle = self.tmp / 'actions'
        files = sharded_actions_files()
        write_actions_files(bundle, files)
        code, output = run_verifier(bundle, '--write-manifest')
        self.assertEqual(code, 0, output)
        site = self.tmp / 'site'
        publish_site(bundle, site)
        warm = self.tmp / 'warm'
        copy_shared(bundle, warm)
        relative = 'repos/actions/OmniStateStore.json'
        target = warm / 'web/data' / relative
        target.unlink()
        code, output = run_ensure(warm, self.site_url(site))
        self.assertEqual(code, 0, output)
        self.assertIn('fallback=1', output)
        self.assertEqual(target.read_bytes(), files[relative])
        target.unlink()
        (site / 'data' / relative).unlink()
        code, output = run_ensure(warm, self.site_url(site))
        self.assertEqual(code, 1, output)
        self.assertIn(f'missing or empty {self.site_url(site)}/data/{relative}', output)
        self.assertTrue((warm / 'web/data/ubs-actions.json').is_file())

    def test_legacy_bundle_can_start_without_a_manifest_or_compat_file(self):
        old = self.tmp / 'old'
        write_bundle(old, compat=False, mirrors=False)
        site = self.tmp / 'site'
        publish_site(old, site)
        target = self.tmp / 'target'
        self.assertEqual(run_ensure(target, self.site_url(site))[0], 0)
        code, output = run_verifier(target, '--ensure-manifest')
        self.assertEqual(code, 0, output)
        self.assertIn('manifest=created', output)

    def test_warm_incomplete_cache_with_unavailable_file_blocks_deploy(self):
        # REQ-020 AC03: the cache path runs the same integrity check as the
        # fallback path — a cache hit missing one referenced snapshot, with
        # the site also lacking it, blocks the deploy identically.
        bundle = self.tmp / 'B'
        write_bundle(bundle, generated_at=B_GENERATED_AT, pr_count=2)
        run_verifier(bundle, '--write-manifest')
        cache = self.tmp / 'cache'
        copy_shared(bundle, cache)
        for rel in ('web/data/repos/ubs-comm.json', 'data/repos/ubs-comm.json'):
            (cache / rel).unlink()
        site = self.tmp / 'site'
        publish_site(bundle, site)
        (site / 'data/repos/ubs-comm.json').unlink()
        workspace = self.tmp / 'incremental'
        copy_shared(cache, workspace)
        code, log = run_ensure(workspace, self.site_url(site))
        self.assertEqual(code, 1, log)
        self.assertIn('missing or empty', log)
        self.assertIn('repos/ubs-comm.json', log)
        code, out = run_verifier(workspace, '--ensure-manifest')
        self.assertNotEqual(code, 0)
        self.assertIn('ubs-comm', out)
        self.assertIn('missing', out)
        print('[chain] REQ-020 AC03: warm incomplete cache → same bundle gate blocks')


class RestoreDownloadTests(unittest.TestCase):
    def test_permanent_http_errors_do_not_retry(self):
        url = 'https://example.test/data/missing.json'
        with patch('scripts.restore_ubs_snapshot.urlopen') as request, patch('scripts.restore_ubs_snapshot.time.sleep') as wait:
            request.side_effect = HTTPError(url, 404, 'Not Found', {}, None)
            self.assertIsNone(download(url))
            request.side_effect = HTTPError(url, 403, 'Forbidden', {}, None)
            with self.assertRaises(HTTPError):
                download(url)
            self.assertEqual(request.call_count, 2)
            wait.assert_not_called()

    def test_transient_http_and_transport_errors_retry(self):
        url = 'https://example.test/data/snapshot.json'
        response = MagicMock()
        response.__enter__.return_value.read.return_value = b'{}'
        with patch('scripts.restore_ubs_snapshot.urlopen', side_effect=[
            HTTPError(url, 503, 'Unavailable', {}, None), URLError('reset'), response,
        ]) as request, patch('scripts.restore_ubs_snapshot.time.sleep') as wait:
            self.assertEqual(download(url), b'{}')
            self.assertEqual(request.call_count, 3)
            self.assertEqual([entry.args[0] for entry in wait.call_args_list], [1, 2])

    def test_transient_error_exhausts_the_retry_budget(self):
        for error in (URLError('reset'), HTTPError('https://example.test', 429, 'Limit', {}, None)):
            with self.subTest(error=error), patch('scripts.restore_ubs_snapshot.urlopen', side_effect=error) as request, \
                    patch('scripts.restore_ubs_snapshot.time.sleep') as wait:
                with self.assertRaises(type(error)):
                    download('https://example.test')
                self.assertEqual(request.call_count, 3)
                self.assertEqual(wait.call_count, 2)

    def test_unsafe_paths_and_invalid_manifest_are_rejected(self):
        with tempfile.TemporaryDirectory() as home:
            root = Path(home)
            web = root / 'web' / 'data'
            write_bundle(root)
            (web / 'ubs-manifest.json').write_text('{"files":[]}', 'utf-8')
            code, log = run_ensure(root, 'https://example.test')
            self.assertEqual(code, 1, log)
            self.assertIn('manifest files must be an object', log)
            index_path = web / 'repositories.json'
            index = json.loads(index_path.read_bytes())
            index['repositories'][0]['snapshot'] = 'repos/special:alias.json'
            index_path.write_text(json.dumps(index), 'utf-8')
            (web / 'ubs-manifest.json').write_text('{"files":{}}', 'utf-8')
            code, log = run_ensure(root, 'https://example.test')
            self.assertEqual(code, 1, log)
            self.assertIn('unsafe UBS snapshot path', log)


if __name__ == '__main__':
    unittest.main()
