from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
import json
import sqlite3
import tempfile
import unittest
from pathlib import Path
from threading import Barrier
from unittest.mock import patch

import repository_store
from repository_store import atomic_json, save_database


def snapshot(name, number=1, build=1):
    repo = 'openeuler/' + name
    url = f'https://ci.example/job/{name}/{build}/'
    return {'meta': {'repository': repo}, 'prs': [{'number': number, 'repository': repo,
        'title': name, 'metrics': {'e2e_ms': build}, 'events': [{'id': 'create'}],
        'batches': [{'url': url, 'trigger': {'url': url}, 'children': []}]}]}


class MultiStorageTests(unittest.TestCase):
    def test_concurrent_atomic_writers_use_separate_staging_files(self):
        with tempfile.TemporaryDirectory() as directory:
            target = Path(directory) / 'snapshot.json'
            replace = Path.replace
            ready = Barrier(2, timeout=5)
            staged = set()

            def synchronized_replace(source, destination):
                if source not in staged:
                    staged.add(source)
                    ready.wait()
                return replace(source, destination)

            snapshots = [{'prs': [1]}, {'prs': [2]}]
            with patch.object(Path, 'replace', synchronized_replace), ThreadPoolExecutor(2) as pool:
                writes = [pool.submit(atomic_json, target, value) for value in snapshots]
                for write in writes:
                    write.result()
            self.assertIn(json.loads(target.read_bytes()), snapshots)
            self.assertEqual(len(staged), 2)
            self.assertEqual(list(target.parent.iterdir()), [target])

    def test_atomic_replace_failure_preserves_old_file_and_cleans_staging(self):
        with tempfile.TemporaryDirectory() as directory:
            target = Path(directory) / 'snapshot.json'
            atomic_json(target, {'value': '旧'})
            with patch.object(Path, 'replace', side_effect=PermissionError('replace failed')):
                with self.assertRaisesRegex(PermissionError, 'replace failed'):
                    atomic_json(target, {'value': '新'})
            self.assertEqual(json.loads(target.read_bytes()), {'value': '旧'})
            self.assertEqual(list(target.parent.iterdir()), [target])

    def test_windows_replace_share_violation_has_bounded_retries(self):
        with tempfile.TemporaryDirectory() as directory:
            target = Path(directory) / 'snapshot.json'
            atomic_json(target, {'value': 1})
            denied = PermissionError('target is busy')
            denied.winerror = 32
            with patch.object(Path, 'replace', side_effect=denied) as replace, \
                 patch.object(repository_store, 'sleep') as backoff:
                with self.assertRaisesRegex(PermissionError, 'target is busy'):
                    atomic_json(target, {'value': 2})
            self.assertEqual(replace.call_count, 5)
            self.assertEqual(backoff.call_count, 4)
            self.assertEqual(json.loads(target.read_bytes()), {'value': 1})
            self.assertEqual(list(target.parent.iterdir()), [target])

    def test_snapshot_and_index_publish_identical_public_and_private_copies(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            engine = snapshot('ubs-engine')
            comm = snapshot('ubs-comm')
            entries = [{'name': 'ubs-engine', 'snapshot': 'repos/ubs-engine.json'}]
            with patch.object(repository_store, 'ROOT', root):
                repository_store.publish_snapshot(engine)
                repository_store.publish_snapshot(comm)
                repository_store.publish_index(entries, 10, 20)
            by_path = {name: (root / 'data' / name).read_bytes() for name in (
                'repos/ubs-engine.json', 'repos/ubs-comm.json', 'snapshot.json', 'repositories.json')}
            for name, body in by_path.items():
                self.assertEqual((root / 'web' / 'data' / name).read_bytes(), body)
            self.assertEqual(by_path['snapshot.json'], by_path['repos/ubs-engine.json'])
            self.assertEqual(json.loads(by_path['snapshot.json']), engine)
            self.assertEqual(json.loads(by_path['repos/ubs-comm.json']), comm)
            self.assertEqual(json.loads(by_path['repositories.json'])['repositories'], entries)

    def test_same_pr_and_event_numbers_are_isolated_and_update_is_idempotent(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'test.sqlite'
            engine, comm = snapshot('ubs-engine'), snapshot('ubs-comm')
            save_database(engine, path)
            save_database(comm, path)
            save_database(comm, path)
            save_database(snapshot('ubs-engine', build=2), path)
            with closing(sqlite3.connect(path)) as db, db:
                self.assertEqual(db.execute('select count(*) from prs').fetchone()[0], 2)
                self.assertEqual(db.execute('select count(*) from events').fetchone()[0], 2)
                self.assertEqual(db.execute('select count(*) from batches').fetchone()[0], 2)
                payload = db.execute('select payload from prs where repository=?', ('openeuler/ubs-comm',)).fetchone()[0]
                self.assertEqual(json.loads(payload)['metrics']['e2e_ms'], 1)
                self.assertEqual(db.execute('pragma integrity_check').fetchone()[0], 'ok')

    def test_legacy_migration_backs_up_and_preserves_engine(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'test.sqlite'
            with closing(sqlite3.connect(path)) as db, db:
                for sql in ['create table prs(number integer primary key,payload text)',
                            'create table events(pr integer,id text,payload text,primary key(pr,id))',
                            'create table batches(url text primary key,pr integer,payload text)',
                            'create table jobs(url text primary key,payload text)',
                            'create table metadata(key text primary key,payload text)']:
                    db.execute(sql)
                db.execute('insert into prs values(1,?)', ('{"title":"legacy"}',))
                db.execute('insert into events values(1,"create","{}")')
                db.execute('insert into batches values("legacy-build",1,"{}")')
                db.execute('insert into metadata values("snapshot","{}")')
            save_database(snapshot('ubs-comm'), path)
            backups = list(Path(directory).glob('*-before-multi-*.sqlite'))
            self.assertEqual(len(backups), 1)
            with closing(sqlite3.connect(backups[0])) as db:
                self.assertNotIn('repository', [r[1] for r in db.execute('pragma table_info(prs)')])
                self.assertEqual(db.execute('select count(*) from prs').fetchone()[0], 1)
            with closing(sqlite3.connect(path)) as db, db:
                self.assertEqual(db.execute('select repository from batches where url="legacy-build"').fetchone()[0], 'openeuler/ubs-engine')
                self.assertEqual(db.execute('select count(*) from prs').fetchone()[0], 2)

    def test_shared_build_cannot_be_reassigned_to_another_repository(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'test.sqlite'
            first, second = snapshot('ubs-engine'), snapshot('ubs-comm')
            second['prs'][0]['batches'] = first['prs'][0]['batches']
            save_database(first, path)
            with self.assertRaises(sqlite3.IntegrityError):
                save_database(second, path)
            with closing(sqlite3.connect(path)) as db, db:
                self.assertEqual(db.execute('select count(*) from prs').fetchone()[0], 1)
                self.assertEqual(db.execute('select repository from batches').fetchone()[0], 'openeuler/ubs-engine')


if __name__ == '__main__':
    unittest.main()
