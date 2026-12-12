import re
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PAGES = (ROOT / '.github' / 'workflows' / 'pages.yml').read_text(encoding='utf-8')
REFRESH = (ROOT / '.github' / 'workflows' / 'triton-refresh.yml').read_text(encoding='utf-8')

SHARED_PATHS = [
    'web/data/repositories.json',
    'web/data/repos',
    'web/data/snapshot.json',
    'web/data/ubs-manifest.json',
    'web/data/ubs-actions.json',
    'data/repositories.json',
    'data/repos',
    'data/snapshot.json',
]
COLLECTION_PATHS = ['data/raw', 'data/efficiency.sqlite', 'evidence/triton']
REST_PATH = '.tmp/triton-rest-v1'
REST_PREFIX = 'triton-rest-v1-${{ runner.os }}-'
REST_KEY = REST_PREFIX + '${{ github.run_id }}'
SHARED_KEY = 'ubs-snapshots-v1-${{ runner.os }}-${{ github.run_id }}'
SHARED_RESTORE_KEYS = 'ubs-snapshots-v1-${{ runner.os }}-'
COLLECTION_KEY = 'ubs-collection-v1-${{ runner.os }}-${{ github.run_id }}'
COLLECTION_RESTORE_KEYS = 'ubs-collection-v1-${{ runner.os }}-'


def cache_steps(text):
    """Parse every workflow step into uses/key/restore-keys/paths."""
    steps = []
    for chunk in re.split(r'(?m)^      - name: ', text)[1:]:
        uses = re.search(r'(?m)^        uses: (.+?)\s*$', chunk)
        key = re.search(r'(?m)^          key: (.+?)\s*$', chunk)
        restore = re.search(r'(?m)^          restore-keys: \|\n((?:            .+\n)+)', chunk)
        paths = re.search(r'(?m)^          path: \|\n((?:            .+\n)+)', chunk)
        steps.append({
            'uses': uses.group(1) if uses else None,
            'key': key.group(1) if key else None,
            'restore_keys': restore.group(1).strip() if restore else None,
            'paths': [line.strip() for line in paths.group(1).splitlines()] if paths else [],
            'body': chunk,
        })
    return steps


class SharedSnapshotCacheConfigTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.pages_steps = cache_steps(PAGES)
        cls.refresh_steps = cache_steps(REFRESH)

    def assert_cache_families(self, steps, families):
        for operation in ('restore', 'save'):
            actions = [s for s in steps if s['uses'] == f'actions/cache/{operation}@v4']
            self.assertCountEqual([s['key'] for s in actions], list(families))
            for action in actions:
                paths, prefix = families[action['key']]
                self.assertEqual(action['paths'], paths)
                self.assertEqual(action['restore_keys'], prefix if operation == 'restore' else None)

    def test_daily_restores_and_saves_all_three_cache_families(self):
        self.assert_cache_families(self.pages_steps, {
            SHARED_KEY: (SHARED_PATHS, SHARED_RESTORE_KEYS),
            COLLECTION_KEY: (COLLECTION_PATHS, COLLECTION_RESTORE_KEYS),
            REST_KEY: ([REST_PATH], REST_PREFIX),
        })

    def test_incremental_shares_the_exact_snapshot_cache_identity(self):
        self.assert_cache_families(self.refresh_steps, {
            SHARED_KEY: (SHARED_PATHS, SHARED_RESTORE_KEYS),
            REST_KEY: ([REST_PATH], REST_PREFIX),
        })

    def test_only_triton_collector_and_its_cache_steps_use_the_dedicated_path(self):
        for text in (PAGES, REFRESH):
            self.assertEqual(text.count(REST_PATH), 3)
            self.assertEqual(text.count('TRITON_REST_CACHE:'), 1)
            self.assertIn('          GH_TOKEN: ${{ secrets.GH_TOKEN || github.token }}\n'
                          f'          TRITON_REST_CACHE: {REST_PATH}\n'
                          '        run: python -X utf8 -m triton.dashboard --hours 72', text)
            self.assertNotIn(REST_PATH, text.split('\n  deploy:', 1)[1])

    def test_rest_cache_is_restored_after_ubs_and_saved_only_after_successful_checks(self):
        for text, prerequisite, bundle in (
            (PAGES, 'monitor.publish_ubs_actions', 'validate_bundle.py --write-manifest'),
            (REFRESH, 'validate_bundle.py --ensure-manifest', 'validate_bundle.py --ensure-manifest'),
        ):
            build = text.split('\n  build:', 1)[1].split('\n  deploy:', 1)[0]
            steps = cache_steps(build)
            caches = [i for i, step in enumerate(steps) if step['key'] == REST_KEY]
            self.assertEqual(len(caches), 2)
            restore, save = caches
            self.assertEqual(steps[restore]['uses'], 'actions/cache/restore@v4')
            self.assertEqual(steps[save]['uses'], 'actions/cache/save@v4')
            self.assertIn('TRITON_REST_CACHE:', steps[restore + 1]['body'])
            self.assertLess(build.index(prerequisite), build.index(steps[restore]['body']))
            save_at = build.index(steps[save]['body'])
            for required in ('triton.dashboard --hours 72', 'python -m unittest discover -s tests',
                             'node --test tests/*.test.cjs', bundle):
                self.assertLess(build.index(required), save_at)
            self.assertLess(save_at, build.index('uses: actions/upload-pages-artifact@v3'))
            # Explicit status overrides could publish a partial cache on failure.
            self.assertNotIn('continue-on-error:', build)
            for i in (restore, restore + 1, save):
                self.assertNotIn('if:', steps[i]['body'])

    def test_collection_cache_stays_daily_only_and_disjoint(self):
        # REQ-012: raw responses, SQLite and Triton evidence never mix into the
        # shared snapshot version, and the incremental flow never touches them.
        self.assertNotIn('ubs-collection-', REFRESH)
        self.assertFalse(set(COLLECTION_PATHS) & set(SHARED_PATHS))
        self.assertNotIn('evidence/triton', SHARED_PATHS)
        for step in self.refresh_steps:
            self.assertNotEqual(step['key'], COLLECTION_KEY)

    def test_no_wholesale_web_data_and_no_legacy_prefix(self):
        # Caching all of web/data would pull Triton outputs into the shared UBS
        # artifact; the legacy unversioned prefix must be gone from both flows.
        for step in self.pages_steps + self.refresh_steps:
            self.assertNotIn('web/data', step['paths'])
        self.assertNotIn('pages-data-', PAGES)
        self.assertNotIn('pages-data-', REFRESH)

    def test_bundle_verification_precedes_every_upload(self):
        self.assertIn('python -X utf8 validate_bundle.py --write-manifest', PAGES)
        self.assertIn('python -X utf8 validate_bundle.py --ensure-manifest', REFRESH)
        for text, flag in ((PAGES, '--write-manifest'), (REFRESH, '--ensure-manifest')):
            self.assertLess(text.index('validate_bundle.py ' + flag),
                            text.index('uses: actions/upload-pages-artifact@v3'))
        # The daily audit still runs before the bundle check.
        self.assertLess(PAGES.index('python -X utf8 -m monitor.publish_ubs_actions'),
                        PAGES.index('validate_bundle.py --write-manifest'))

    def test_cache_uses_the_same_action_versions_in_both_flows(self):
        for text in (PAGES, REFRESH):
            self.assertIn('uses: actions/cache/restore@v4', text)
            self.assertIn('uses: actions/cache/save@v4', text)
            self.assertNotIn('uses: actions/cache@v4', text)

    def test_failed_restore_never_saves_cache_or_deploys(self):
        # REQ-020 AC04: a failed restore must never poison the shared cache a
        # retry would restore, and the deploy job must wait for the verifying
        # build job — the last published page survives incomplete restores.
        for text in (PAGES, REFRESH):
            chunks = re.split(r'(?m)^(?:      - name: |  [a-z-]+:$)', text)
            for chunk in chunks:
                if 'uses: actions/cache/save@v4' in chunk:
                    self.assertNotIn('if:', chunk)
            self.assertRegex(text, r'(?m)^  deploy:\n    needs: build')


if __name__ == '__main__':
    unittest.main()
