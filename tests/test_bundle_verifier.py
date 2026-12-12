from contextlib import redirect_stdout
import hashlib
from io import StringIO
import json
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import validate_bundle
from monitor.publish_ubs_actions import overview_snapshot

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / 'validate_bundle.py'

SHARED_CACHE_PATHS = (
    'web/data/repositories.json', 'web/data/repos', 'web/data/snapshot.json',
    'web/data/ubs-manifest.json', 'web/data/ubs-actions.json', 'data/repositories.json',
    'data/repos', 'data/snapshot.json',
)


def write_bundle(root, repos=('ubs-engine', 'ubs-comm'), *, compat=True, mirrors=True,
                 generated_at='2026-10-08T03:01:57+00:00', pr_count=1):
    web = root / 'web' / 'data'
    (web / 'repos').mkdir(parents=True, exist_ok=True)
    entries = []
    for name in repos:
        repository = 'openeuler/' + name
        snapshot = {
            'meta': {'repository': repository, 'collected_at': '2026-10-08T02:54:55+00:00',
                     'start_ms': 1, 'end_ms': 2, 'expected_prs': pr_count},
            'prs': [{'number': number, 'state': 'merged', 'batches': []}
                    for number in range(1, pr_count + 1)],
        }
        (web / 'repos' / (name + '.json')).write_text(json.dumps(snapshot, ensure_ascii=False), 'utf-8')
        entries.append({'name': name, 'repository': repository, 'status': 'success',
                        'snapshot': 'repos/' + name + '.json'})
    index = {'schema_version': 3, 'start_ms': 1, 'end_ms': 2,
             'generated_at': generated_at, 'repositories': entries}
    (web / 'repositories.json').write_text(json.dumps(index, ensure_ascii=False), 'utf-8')
    if compat:
        (web / 'snapshot.json').write_bytes((web / 'repos' / 'ubs-engine.json').read_bytes())
    if mirrors:
        data = root / 'data'
        (data / 'repos').mkdir(parents=True, exist_ok=True)
        (data / 'repositories.json').write_bytes((web / 'repositories.json').read_bytes())
        for name in repos:
            (data / 'repos' / (name + '.json')).write_bytes((web / 'repos' / (name + '.json')).read_bytes())
        (data / 'snapshot.json').write_bytes((web / 'snapshot.json').read_bytes())


def sharded_actions_files(names=('ubs-engine', 'OmniStateStore'), snapshot_id='a' * 64):
    repositories = [{'name': name, 'repository': 'openeuler/' + name, 'status': 'pending'} for name in names]
    snapshot = {
        'project_id': 'ubs', 'collector': 'gitcode-actions-v1', 'errors': [],
        'snapshot_id': snapshot_id, 'collected_at': '2026-10-09T00:00:00Z',
        'window': {'start_at': '2026-10-08T00:00:00Z', 'end_at': '2026-10-09T00:00:00Z'},
        'repositories': {'gitcode:' + entry['repository']: {
            'meta': {'repository': entry['repository']},
            'prs': [{'number': number, 'runs': [{'id': number, 'jobs': [
                {'name': 'check', 'duration_ms': 1}]}]}],
        } for number, entry in enumerate(repositories, 1)},
    }
    paths = {'gitcode:' + entry['repository']: f"repos/actions/{entry['name']}.json" for entry in repositories}
    index = {'actions_snapshot': True, 'repositories': repositories,
             'actions_overview': overview_snapshot(snapshot), 'actions_shards': paths}
    files = {'repositories.json': index, 'ubs-actions.json': snapshot}
    for identity, relative in paths.items():
        files[relative] = {**snapshot, 'repositories': {identity: snapshot['repositories'][identity]}}
    return {relative: json.dumps(payload).encode('utf-8') for relative, payload in files.items()}


def write_actions_files(root, files):
    web = root / 'web' / 'data'
    for relative, body in files.items():
        path = web / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(body)


def run_verifier(root, *flags):
    proc = subprocess.run([sys.executable, '-X', 'utf8', str(SCRIPT), '--root', str(root), *flags],
                          capture_output=True, text=True, encoding='utf-8')
    return proc.returncode, proc.stdout + proc.stderr


def verify_in_process(root):
    with redirect_stdout(StringIO()) as output:
        fingerprint, _, _, errors = validate_bundle.verify(root)
    return int(fingerprint is None or errors > 0), output.getvalue()


def fingerprint_of(output):
    match = re.search(r'fingerprint=sha256:[0-9a-f]{64}', output)
    return match.group(0) if match else None


class BundleVerifierTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix='ubs-bundle-'))
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)

    def test_actions_pointer_requires_and_binds_actions_snapshot(self):
        write_bundle(self.tmp, mirrors=False)
        web = self.tmp / 'web' / 'data'
        index_path = web / 'repositories.json'
        index = json.loads(index_path.read_text('utf-8'))
        index['actions_snapshot'] = True
        index_path.write_text(json.dumps(index), 'utf-8')
        code, output = run_verifier(self.tmp, '--write-manifest')
        self.assertNotEqual(code, 0, output)
        self.assertIn('ubs-actions.json', output)
        paths = ['gitcode:' + row['repository'] for row in index['repositories']]
        (web / 'ubs-actions.json').write_text(json.dumps({
            'project_id': 'ubs', 'collector': 'gitcode-actions-v1', 'errors': [],
            'repositories': dict.fromkeys(paths, {'prs': [], 'meta': {}}),
        }), 'utf-8')
        code, output = run_verifier(self.tmp, '--write-manifest')
        self.assertEqual(code, 0, output)
        manifest = json.loads((web / 'ubs-manifest.json').read_text('utf-8'))
        self.assertIn('ubs-actions.json', manifest['files'])

    def test_actions_overview_must_match_the_full_snapshot_before_publishing(self):
        write_bundle(self.tmp, mirrors=False)
        web = self.tmp / 'web' / 'data'
        index_path = web / 'repositories.json'
        index = json.loads(index_path.read_bytes())
        index['actions_snapshot'] = True
        snapshot = {
            'project_id': 'ubs', 'collector': 'gitcode-actions-v1', 'errors': [],
            'snapshot_id': 'a' * 64, 'collected_at': '2026-10-09T00:00:00Z',
            'window': {'start_at': '2026-10-08T00:00:00Z', 'end_at': '2026-10-09T00:00:00Z'},
            'repositories': {'gitcode:' + row['repository']: {'prs': [], 'meta': {}}
                             for row in index['repositories']},
        }
        actions_path = web / 'ubs-actions.json'
        actions_path.write_text(json.dumps(snapshot), 'utf-8')
        index['actions_overview'] = overview_snapshot(snapshot)
        index_path.write_text(json.dumps(index), 'utf-8')
        self.assertEqual(verify_in_process(self.tmp)[0], 0)
        for update in ({'window': {}}, {'snapshot_id': None}, {'repositories': {
            key: {'meta': {}} for key in snapshot['repositories']
        }}):
            with self.subTest(update=update):
                actions_path.write_text(json.dumps({**snapshot, **update}), 'utf-8')
                code, logs = verify_in_process(self.tmp)
                self.assertEqual(code, 1)
                self.assertIn('not a complete UBS Actions snapshot', logs)

    def test_actions_shards_are_required_and_bound_to_the_full_snapshot(self):
        files = sharded_actions_files()
        write_actions_files(self.tmp, files)
        fingerprint, digests, _, errors = validate_bundle.verify(self.tmp)
        self.assertEqual(errors, 0)
        self.assertEqual(dict(digests), {rel: hashlib.sha256(raw).hexdigest() for rel, raw in files.items()})
        web = self.tmp / 'web' / 'data'
        validate_bundle.write_manifest(web, digests, fingerprint)
        relative = 'repos/actions/OmniStateStore.json'
        shard = web / relative
        shard.unlink()
        code, logs = verify_in_process(self.tmp)
        self.assertEqual(code, 1)
        self.assertIn('missing snapshot', logs)
        self.assertIn(shard.name, logs)

    def test_actions_shard_must_have_the_same_generation_identity_and_jobs(self):
        files = sharded_actions_files()
        relative = 'repos/actions/ubs-engine.json'
        for reason in ('version', 'full-cohort', 'job type', 'wrong repo metadata', 'nonfinite duration'):
            with self.subTest(reason=reason):
                shard = json.loads(files[relative])
                if reason == 'version':
                    shard['snapshot_id'] = 'b' * 64
                elif reason == 'full-cohort':
                    shard = json.loads(files['ubs-actions.json'])
                elif reason == 'job type':
                    shard['repositories']['gitcode:openeuler/ubs-engine']['prs'][0]['runs'][0]['jobs'][0]['duration_ms'] = True
                elif reason == 'nonfinite duration':
                    shard['repositories']['gitcode:openeuler/ubs-engine']['prs'][0]['runs'][0]['jobs'][0]['duration_ms'] = float('nan')
                else:
                    shard['repositories']['gitcode:openeuler/ubs-engine']['meta']['repository'] = 'openeuler/ubs-comm'
                write_actions_files(self.tmp, files | {relative: json.dumps(shard).encode()})
                code, logs = verify_in_process(self.tmp)
                self.assertEqual(code, 1)
                self.assertIn('does not match the full UBS Actions snapshot', logs)
                self.assertIn('ubs-engine.json', logs)

    def test_actions_shard_descriptor_rejects_invalid_mappings(self):
        files = sharded_actions_files()
        expected_paths = json.loads(files['repositories.json'])['actions_shards']
        for marker, paths, overview in (
            (False, expected_paths, True),
            (True, expected_paths, False),
            (True, [], True),
            (True, {}, True),
            (True, expected_paths | {'gitcode:openeuler/openeuler-unknown': 'repos/actions/unknown.json'}, True),
            (True, expected_paths | {'gitcode:openeuler/ubs-engine': 'repos/actions/ubs-comm.json'}, True),
            (True, expected_paths | {'gitcode:openeuler/OmniStateStore': 'repos/actions/omnistatestore.json'}, True),
        ):
            with self.subTest(marker=marker, paths=paths, overview=overview):
                index = json.loads(files['repositories.json'])
                index['actions_snapshot'] = marker
                index['actions_shards'] = paths
                if not overview:
                    index.pop('actions_overview')
                write_actions_files(self.tmp, files | {'repositories.json': json.dumps(index).encode()})
                code, logs = verify_in_process(self.tmp)
                self.assertEqual(code, 1)
                self.assertIn('actions_shards', logs)

    def test_actions_shards_cannot_share_a_path_with_a_legacy_snapshot(self):
        files = sharded_actions_files()
        index = json.loads(files['repositories.json'])
        index['repositories'][0]['snapshot'] = 'repos/actions/ubs-engine.json'
        write_actions_files(self.tmp, files | {'repositories.json': json.dumps(index).encode()})
        code, logs = verify_in_process(self.tmp)
        self.assertEqual(code, 1)
        self.assertIn('duplicate snapshot reference', logs)

    def test_actions_shards_require_consistent_repository_identity_and_metadata(self):
        files = sharded_actions_files()
        relative = 'repos/actions/ubs-engine.json'
        index = json.loads(files['repositories.json'])
        for repository, detail in ((None, 'invalid repository identity'), ('/ubs-engine', 'inconsistent identity')):
            with self.subTest(repository=repository):
                altered = {**index, 'repositories': [{**index['repositories'][0], 'repository': repository},
                                                      index['repositories'][1]]}
                write_actions_files(self.tmp, files | {'repositories.json': json.dumps(altered).encode()})
                code, logs = verify_in_process(self.tmp)
                self.assertEqual(code, 1)
                self.assertIn(detail, logs)
        snapshot = json.loads(files['ubs-actions.json'])
        identity = 'gitcode:openeuler/ubs-engine'
        snapshot['repositories'][identity]['meta']['repository'] = 'openeuler/wrong'
        index['actions_overview'] = overview_snapshot(snapshot)
        shard = {**snapshot, 'repositories': {identity: snapshot['repositories'][identity]}}
        write_actions_files(self.tmp, files | {'repositories.json': json.dumps(index).encode(),
                                             'ubs-actions.json': json.dumps(snapshot).encode(),
                                             relative: json.dumps(shard).encode()})
        code, logs = verify_in_process(self.tmp)
        self.assertEqual(code, 1)
        self.assertIn('does not match the full UBS Actions snapshot', logs)

    def test_actions_shard_cannot_resolve_outside_public_data(self):
        write_actions_files(self.tmp, sharded_actions_files())
        relative = self.tmp / 'web/data/repos/actions/ubs-engine.json'
        resolve = Path.resolve

        def resolved(path, *args, **kwargs):
            return self.tmp / 'external.json' if path == relative else resolve(path, *args, **kwargs)

        with patch.object(Path, 'resolve', resolved):
            code, logs = verify_in_process(self.tmp)
        self.assertEqual(code, 1)
        self.assertIn('actions_shards references a snapshot outside web/data', logs)

    def test_consistent_bundle_passes_with_fingerprint(self):
        write_bundle(self.tmp)
        code, out = run_verifier(self.tmp)
        self.assertEqual(code, 0, out)
        self.assertIn('[ubs-bundle] ok', out)
        self.assertTrue(fingerprint_of(out), out)

    def test_validates_and_hashes_the_same_index_and_snapshot_bytes(self):
        write_bundle(self.tmp)
        web = self.tmp / 'web' / 'data'
        watched = {web / 'repositories.json', web / 'repos' / 'ubs-comm.json'}
        reads = dict.fromkeys(watched, 0)
        original = Path.read_bytes

        def read(path):
            if path in watched:
                reads[path] += 1
                if reads[path] > 1:
                    return b'{"changed": true}'
            return original(path)

        with patch.object(Path, 'read_bytes', read):
            fingerprint, digests, _, errors = validate_bundle.verify(self.tmp)
        self.assertEqual(errors, 0)
        for path in watched:
            self.assertEqual(reads[path], 1)
            self.assertEqual(dict(digests)[path.relative_to(web).as_posix()],
                             hashlib.sha256(original(path)).hexdigest())

        validate_bundle.write_manifest(web, digests, fingerprint)
        self.assertEqual(validate_bundle.verify(self.tmp)[-2:], ('verified', 0))

    def test_invalid_repository_metadata_reports_the_invalid_snapshot(self):
        write_bundle(self.tmp)
        payload = self.tmp / 'web' / 'data' / 'repos' / 'ubs-comm.json'
        payload.write_text('{"meta": null}', 'utf-8')
        code, output = run_verifier(self.tmp)
        self.assertEqual(code, 1, output)
        self.assertIn('ubs-comm.json', output)
        self.assertIn('belongs to None', output)
        self.assertNotIn('Traceback', output)

    def test_unreadable_mirrored_compat_file_reports_bundle_failure(self):
        write_bundle(self.tmp)
        mirror = self.tmp / 'data' / 'snapshot.json'
        mirror.unlink()
        mirror.mkdir()
        code, output = verify_in_process(self.tmp)
        self.assertEqual(code, 1, output)
        self.assertIn('cannot read mirror', output)
        self.assertIn('cannot compare compat and engine snapshots', output)
        self.assertNotIn('Traceback', output)

    def test_write_manifest_then_plain_run_verifies(self):
        write_bundle(self.tmp)
        code, out = run_verifier(self.tmp, '--write-manifest')
        self.assertEqual(code, 0, out)
        self.assertTrue((self.tmp / 'web/data/ubs-manifest.json').exists())
        code, out = run_verifier(self.tmp)
        self.assertEqual(code, 0, out)
        self.assertIn('manifest=verified', out)

    def test_cache_roundtrip_preserves_fingerprint(self):
        # REQ-012 AC02: the daily run produces bundle B and stamps its manifest...
        daily = self.tmp / 'daily'
        write_bundle(daily)
        code, out = run_verifier(daily, '--write-manifest')
        self.assertEqual(code, 0, out)
        daily_fp = fingerprint_of(out)
        # ...the shared Actions cache stores exactly the shared path set...
        cache = self.tmp / 'cache'
        for rel in SHARED_CACHE_PATHS:
            source, target = daily / rel, cache / rel
            if source.is_dir():
                shutil.copytree(source, target)
            elif source.exists():
                target.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(source, target)
        # ...and the incremental workflow restores it into a fresh tree.
        incremental = self.tmp / 'incremental'
        for rel in SHARED_CACHE_PATHS:
            source, target = cache / rel, incremental / rel
            if source.is_dir():
                shutil.copytree(source, target)
            elif source.exists():
                target.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(source, target)
        code, out = run_verifier(incremental)
        self.assertEqual(code, 0, out)
        self.assertEqual(fingerprint_of(out), daily_fp)
        self.assertIn('manifest=verified', out)

    def test_missing_referenced_snapshot_fails(self):
        write_bundle(self.tmp)
        (self.tmp / 'web/data/repos/ubs-comm.json').unlink()
        code, out = run_verifier(self.tmp)
        self.assertNotEqual(code, 0)
        self.assertIn('ubs-comm', out)
        self.assertIn('missing', out)

    def test_cross_repo_identity_mismatch_fails(self):
        write_bundle(self.tmp)
        path = self.tmp / 'web/data/repos/ubs-comm.json'
        snapshot = json.loads(path.read_text('utf-8'))
        snapshot['meta']['repository'] = 'openeuler/ubs-virt'
        path.write_text(json.dumps(snapshot, ensure_ascii=False), 'utf-8')
        code, out = run_verifier(self.tmp)
        self.assertNotEqual(code, 0)
        self.assertIn('ubs-comm', out)

    def test_mirror_mismatch_fails_but_missing_mirror_only_warns(self):
        write_bundle(self.tmp)
        (self.tmp / 'data/repositories.json').write_text('{"tampered": true}', 'utf-8')
        code, out = verify_in_process(self.tmp)
        self.assertNotEqual(code, 0)
        self.assertIn('mirror', out)
        (self.tmp / 'data/repositories.json').unlink()
        (self.tmp / 'data/snapshot.json').unlink()
        code, out = verify_in_process(self.tmp)
        self.assertEqual(code, 0, out)
        self.assertIn('warn', out)

    def test_stale_manifest_blocks_mixed_bundle(self):
        # REQ-012 AC03: a newer snapshot must not ship behind an old index/manifest.
        write_bundle(self.tmp)
        self.assertEqual(run_verifier(self.tmp, '--write-manifest')[0], 0)
        path = self.tmp / 'web/data/repos/ubs-comm.json'
        snapshot = json.loads(path.read_text('utf-8'))
        snapshot['prs'].append({'number': 2, 'state': 'open', 'batches': []})
        path.write_text(json.dumps(snapshot, ensure_ascii=False), 'utf-8')
        code, out = run_verifier(self.tmp)
        self.assertNotEqual(code, 0)
        self.assertIn('manifest mismatch', out)
        self.assertIn('ubs-comm', out)
        # --ensure-manifest must not silently bless the mixed bundle.
        code, out = run_verifier(self.tmp, '--ensure-manifest')
        self.assertNotEqual(code, 0)

    def test_daily_refresh_restamps_stale_restored_manifest(self):
        # REQ-012/REQ-013 (A02): the daily workflow restores yesterday's cache
        # (manifest of bundle A included), collects bundle B into the same
        # workspace, then runs --write-manifest. A's self-consistent manifest
        # is the expected signal of a new version — content checks stay strict
        # and the tool must stamp B's manifest, not exit 1.
        workspace = self.tmp / 'daily'
        write_bundle(workspace, generated_at='2026-10-08T03:01:57+00:00')
        self.assertEqual(run_verifier(workspace, '--write-manifest')[0], 0)
        fp_a = json.loads((workspace / 'web/data/ubs-manifest.json').read_text('utf-8'))['fingerprint']
        # 今日采集仅推进 generated_at 并新增 PR：结构合法的新版本 B
        write_bundle(workspace, generated_at='2026-10-09T03:01:57+00:00', pr_count=2)
        code, out = run_verifier(workspace, '--write-manifest')
        self.assertEqual(code, 0, out)
        self.assertIn('stale manifest from the previous bundle', out)
        stamped = json.loads((workspace / 'web/data/ubs-manifest.json').read_text('utf-8'))
        self.assertNotEqual(stamped['fingerprint'], fp_a)
        code, out = run_verifier(workspace)
        self.assertEqual(code, 0, out)
        self.assertIn('manifest=verified', out)
        self.assertEqual(fingerprint_of(out), 'fingerprint=' + stamped['fingerprint'])

    def test_truncated_manifest_files_fail_in_every_mode(self):
        # REQ-012 AC03 (A03): a manifest whose files table was truncated while
        # keeping the original fingerprint is internally inconsistent — it must
        # fail verify, --ensure-manifest AND --write-manifest.
        write_bundle(self.tmp)
        self.assertEqual(run_verifier(self.tmp, '--write-manifest')[0], 0)
        path = self.tmp / 'web/data/ubs-manifest.json'
        manifest = json.loads(path.read_text('utf-8'))
        manifest['files'] = {'repositories.json': manifest['files']['repositories.json']}
        path.write_text(json.dumps(manifest, ensure_ascii=False, indent=2), 'utf-8')
        for flags in ((), ('--ensure-manifest',), ('--write-manifest',)):
            code, out = run_verifier(self.tmp, *flags)
            self.assertNotEqual(code, 0, f'flags={flags}')
            self.assertIn('internally inconsistent', out)
            self.assertIn('truncated or tampered', out)

    def test_edited_manifest_digest_is_internally_inconsistent(self):
        # A single edited digest breaks the fingerprint↔table binding even
        # when the file set is unchanged.
        write_bundle(self.tmp)
        self.assertEqual(run_verifier(self.tmp, '--write-manifest')[0], 0)
        path = self.tmp / 'web/data/ubs-manifest.json'
        manifest = json.loads(path.read_text('utf-8'))
        manifest['files']['repositories.json'] = 'b' * 64
        path.write_text(json.dumps(manifest, ensure_ascii=False, indent=2), 'utf-8')
        code, out = run_verifier(self.tmp)
        self.assertNotEqual(code, 0)
        self.assertIn('internally inconsistent', out)

    def test_invalid_index_fails(self):
        write_bundle(self.tmp)
        (self.tmp / 'web/data/repositories.json').write_text('{bad json', 'utf-8')
        self.assertNotEqual(run_verifier(self.tmp)[0], 0)
        (self.tmp / 'web/data/repositories.json').write_text('{"repositories": []}', 'utf-8')
        self.assertNotEqual(run_verifier(self.tmp)[0], 0)

    def test_fingerprint_tracks_content(self):
        write_bundle(self.tmp)
        _, first = run_verifier(self.tmp)
        # Drop the mirrors so the tampered web copy cannot also trip a mirror
        # error — this test isolates the fingerprint itself.
        shutil.rmtree(self.tmp / 'data')
        path = self.tmp / 'web/data/repos/ubs-comm.json'
        snapshot = json.loads(path.read_text('utf-8'))
        snapshot['prs'][0]['state'] = 'closed'
        path.write_text(json.dumps(snapshot, ensure_ascii=False), 'utf-8')
        code, second = run_verifier(self.tmp)
        self.assertEqual(code, 0, second)
        self.assertIsNotNone(fingerprint_of(second), second)
        self.assertNotEqual(fingerprint_of(first), fingerprint_of(second))

    def test_stale_compat_snapshot_fails(self):
        write_bundle(self.tmp)
        (self.tmp / 'data/snapshot.json').write_text('{"stale": true}', 'utf-8')
        code, out = verify_in_process(self.tmp)
        self.assertNotEqual(code, 0)
        self.assertIn('compat', out)

    def test_ensure_manifest_creates_when_absent_and_preserves_when_present(self):
        write_bundle(self.tmp)
        code, out = run_verifier(self.tmp, '--ensure-manifest')
        self.assertEqual(code, 0, out)
        manifest = self.tmp / 'web/data/ubs-manifest.json'
        self.assertTrue(manifest.exists())
        original = json.loads(manifest.read_text('utf-8'))
        original['note'] = 'restored provenance must survive'
        manifest.write_text(json.dumps(original, ensure_ascii=False, indent=2), 'utf-8')
        code, out = run_verifier(self.tmp, '--ensure-manifest')
        self.assertEqual(code, 0, out)
        self.assertIn('note', json.loads(manifest.read_text('utf-8')))  # untouched, not rewritten
        code, out = run_verifier(self.tmp, '--write-manifest')
        self.assertEqual(code, 0, out)
        self.assertNotIn('note', json.loads(manifest.read_text('utf-8')))  # daily stamps fresh

    def test_pending_entry_without_snapshot_is_legal(self):
        write_bundle(self.tmp)
        index_path = self.tmp / 'web/data/repositories.json'
        index = json.loads(index_path.read_text('utf-8'))
        index['repositories'].append({'name': 'ubs-new', 'repository': 'openeuler/ubs-new',
                                      'status': 'pending', 'snapshot': None, 'meta': None})
        updated = json.dumps(index, ensure_ascii=False)
        index_path.write_text(updated, 'utf-8')
        # publish_index writes both copies at once; keep the mirror consistent.
        (self.tmp / 'data/repositories.json').write_text(updated, 'utf-8')
        code, out = run_verifier(self.tmp)
        self.assertEqual(code, 0, out)

    def test_empty_index_and_empty_snapshot_files_fail(self):
        # REQ-020 AC01: an empty file is a restore failure, not "index
        # non-empty" — 0-byte index and 0-byte referenced snapshot both fail.
        empty_index = self.tmp / 'empty-index'
        write_bundle(empty_index)
        (empty_index / 'web/data/repositories.json').write_bytes(b'')
        code, out = run_verifier(empty_index)
        self.assertNotEqual(code, 0)
        self.assertIn('not valid JSON', out)
        empty_snapshot = self.tmp / 'empty-snapshot'
        write_bundle(empty_snapshot)
        (empty_snapshot / 'web/data/repos/ubs-comm.json').write_bytes(b'')
        code, out = run_verifier(empty_snapshot)
        self.assertNotEqual(code, 0)
        self.assertIn('ubs-comm', out)
        self.assertIn('not valid JSON', out)

    def test_index_without_repositories_object_structure_fails(self):
        # REQ-020 AC01: valid JSON that is not an object with a repositories
        # list is a structural failure, never a restore success.
        write_bundle(self.tmp)
        index_path = self.tmp / 'web/data/repositories.json'
        index_path.write_text('[]', 'utf-8')
        self.assertNotEqual(run_verifier(self.tmp)[0], 0)
        index_path.write_text('{"schema_version": 3}', 'utf-8')
        code, out = run_verifier(self.tmp)
        self.assertNotEqual(code, 0)
        self.assertIn('non-empty repositories list', out)

    def test_failed_entry_without_snapshot_is_legal_like_pending(self):
        # REQ-020 AC02: a first-failed repository has no snapshot file; the
        # gate treats it like pending — 未获取, never fabricated success data.
        write_bundle(self.tmp)
        index_path = self.tmp / 'web/data/repositories.json'
        index = json.loads(index_path.read_text('utf-8'))
        index['repositories'].append({'name': 'ubs-new', 'repository': 'openeuler/ubs-new',
                                      'status': 'failed', 'snapshot': None, 'meta': None,
                                      'error': 'collect failed'})
        updated = json.dumps(index, ensure_ascii=False)
        index_path.write_text(updated, 'utf-8')
        # publish_index writes both copies at once; keep the mirror consistent.
        (self.tmp / 'data/repositories.json').write_text(updated, 'utf-8')
        code, out = run_verifier(self.tmp)
        self.assertEqual(code, 0, out)

    def test_current_scope_snapshot_must_match_index_range(self):
        # REQ-021 AC01/AC03: a snapshot shipping a different window would
        # masquerade stale data as current scope — the gate fails and says why.
        write_bundle(self.tmp)
        path = self.tmp / 'web/data/repos/ubs-comm.json'
        snapshot = json.loads(path.read_text('utf-8'))
        snapshot['meta']['start_ms'] = 999
        tampered = json.dumps(snapshot, ensure_ascii=False)
        path.write_text(tampered, 'utf-8')
        (self.tmp / 'data/repos/ubs-comm.json').write_text(tampered, 'utf-8')
        code, out = verify_in_process(self.tmp)
        self.assertNotEqual(code, 0)
        self.assertIn('index window', out)
        self.assertIn('ubs-comm', out)
        # partial is current scope too: relabeling the entry must not bypass the gate
        index_path = self.tmp / 'web/data/repositories.json'
        index = json.loads(index_path.read_text('utf-8'))
        index['repositories'][1]['status'] = 'partial'
        updated = json.dumps(index, ensure_ascii=False)
        index_path.write_text(updated, 'utf-8')
        (self.tmp / 'data/repositories.json').write_text(updated, 'utf-8')
        code, out = run_verifier(self.tmp)
        self.assertNotEqual(code, 0)
        self.assertIn('index window', out)

    def test_failed_retained_snapshot_with_old_range_is_legal(self):
        # REQ-021 AC02: a failed repo may keep its last snapshot with an old
        # window, but relabeling the very same bundle as success must fail.
        write_bundle(self.tmp)
        path = self.tmp / 'web/data/repos/ubs-comm.json'
        snapshot = json.loads(path.read_text('utf-8'))
        snapshot['meta']['start_ms'] = 999
        snapshot['meta']['end_ms'] = 1998
        tampered = json.dumps(snapshot, ensure_ascii=False)
        path.write_text(tampered, 'utf-8')
        (self.tmp / 'data/repos/ubs-comm.json').write_text(tampered, 'utf-8')
        index_path = self.tmp / 'web/data/repositories.json'
        index = json.loads(index_path.read_text('utf-8'))
        index['repositories'][1]['status'] = 'failed'
        updated = json.dumps(index, ensure_ascii=False)
        index_path.write_text(updated, 'utf-8')
        (self.tmp / 'data/repositories.json').write_text(updated, 'utf-8')
        code, out = run_verifier(self.tmp)
        self.assertEqual(code, 0, out)
        index['repositories'][1]['status'] = 'success'
        restored = json.dumps(index, ensure_ascii=False)
        index_path.write_text(restored, 'utf-8')
        (self.tmp / 'data/repositories.json').write_text(restored, 'utf-8')
        code, out = run_verifier(self.tmp)
        self.assertNotEqual(code, 0)
        self.assertIn('index window', out)

    def test_current_scope_entry_without_snapshot_fails(self):
        # REQ-021 AC01: success without a snapshot file cannot prove range
        # consistency — it must not slip into cross-repo aggregation.
        write_bundle(self.tmp)
        index_path = self.tmp / 'web/data/repositories.json'
        index = json.loads(index_path.read_text('utf-8'))
        index['repositories'][1]['snapshot'] = None
        updated = json.dumps(index, ensure_ascii=False)
        index_path.write_text(updated, 'utf-8')
        (self.tmp / 'data/repositories.json').write_text(updated, 'utf-8')
        code, out = run_verifier(self.tmp)
        self.assertNotEqual(code, 0)
        self.assertIn('ubs-comm', out)
        self.assertIn('no snapshot', out)


if __name__ == '__main__':
    unittest.main()
