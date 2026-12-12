"""Verify the UBS snapshot bundle shared by the daily and incremental workflows.

The bundle is the exact file set both workflows exchange through the versioned
Actions cache key family ``ubs-snapshots-v1-*`` and publish to Pages:

    web/data/repositories.json   index — entry point for every UBS view
    web/data/repos/<name>.json   per-repository snapshots referenced by the index
    web/data/repos/actions/      version-bound Actions shards when indexed
    web/data/snapshot.json       ubs-engine compat snapshot (published copy)
    web/data/ubs-manifest.json   fingerprint binding index+snapshots to one artifact

Failures (exit 1, must block the deploy and the cache save):
  * the index is unreadable, invalid or has an empty repositories list
  * an entry referencing a snapshot points outside web/data, to a missing file,
    to invalid JSON, or to a snapshot whose meta.repository disagrees with the
    index entry (cross-repo borrowing / mixed versions)
  * a success/partial entry ships without a snapshot file to prove its window,
    or its snapshot's meta.start_ms/end_ms differ from the index window — a
    stale retained snapshot must never ship as current scope (REQ-021)
  * a repo-root mirror (data/...) disagrees with its web/data counterpart
  * data/snapshot.json disagrees with the current ubs-engine snapshot
  * a present ubs-manifest.json is internally inconsistent (its fingerprint
    does not match its own files table — truncated or tampered) in every mode,
    so a manifest missing files can never pass the gate
  * in verify/restore mode a present ubs-manifest.json does not match the
    fingerprint of the files on disk, so an old index can never ship with new
    snapshots (or the reverse)

Warnings (exit 0): missing compat snapshot, missing mirrors or a missing
manifest — local dev trees may carry a subset; CI restores or fetches them.

Modes:
  (default)          verify only (strict manifest binding)
  --write-manifest   verify the bundle content, then stamp a fresh manifest
                     (daily workflow). A self-consistent stale manifest left
                     over from the restored previous bundle is the expected
                      signal of a new version, not an error: the daily refresh
                     re-stamps it. An internally inconsistent manifest fails.
  --ensure-manifest  verify, then create the manifest only when it is absent
                     (incremental workflow keeps the restored provenance)
"""
import argparse
import hashlib
import json
import re
from datetime import datetime, timezone
from pathlib import Path

from monitor.publish_ubs_actions import actions_shard_path, overview_snapshot, repository_snapshot

from repository_store import atomic_write

MANIFEST_NAME = 'ubs-manifest.json'
COMPAT_REPOSITORY = 'ubs-engine'


def fail(message):
    print(f'::error::[ubs-bundle] {message}', flush=True)


def warn(message):
    print(f'::warning::[ubs-bundle] {message}', flush=True)


def info(message):
    print(f'[ubs-bundle] {message}', flush=True)


def recompute_fingerprint(files):
    """Bundle fingerprint over a {relpath: sha256} table (sorted 'rel digest\\n' lines)."""
    return 'sha256:' + hashlib.sha256(
        ''.join(f'{rel} {digest}\n' for rel, digest in sorted(files.items())).encode('utf-8')
    ).hexdigest()


def _load_index(web):
    path = web / 'repositories.json'
    try:
        raw = path.read_bytes()
        index = json.loads(raw.decode('utf-8'))
    except OSError as error:
        raise ValueError(f'cannot read the index {path}: {error}') from error
    except ValueError as error:
        raise ValueError(f'the index {path} is not valid JSON: {error}') from error
    if not isinstance(index, dict) or not isinstance(index.get('repositories'), list) or not index['repositories']:
        raise ValueError(f'the index {path} must be an object with a non-empty repositories list')
    return index, raw


def load_index(web):
    index, _ = _load_index(web)
    return index


def actions_shard_owners(index):
    """Resolve the optional Actions descriptor to canonical path-to-repository pairs."""
    if 'actions_shards' not in index:
        return {}
    overview = index.get('actions_overview')
    snapshot_id = overview.get('snapshot_id') if isinstance(overview, dict) else None
    if (index.get('actions_snapshot') is not True or not isinstance(snapshot_id, str)
            or not re.fullmatch(r'[a-f0-9]{64}', snapshot_id)):
        raise ValueError('actions_shards requires a versioned Actions overview and full snapshot')
    paths = {}
    for entry in index['repositories']:
        repository = entry.get('repository') if isinstance(entry, dict) else None
        if not isinstance(repository, str) or repository.count('/') != 1:
            raise ValueError(f'actions_shards has invalid repository identity {repository!r}')
        owner, name = repository.split('/')
        if not owner or entry.get('name') != name:
            raise ValueError(f'actions_shards has inconsistent identity for {repository!r}')
        paths['gitcode:' + repository] = actions_shard_path(repository)
    if (index['actions_shards'] != paths or len(paths) != len(index['repositories'])
            or len({path.casefold() for path in paths.values()}) != len(paths)):
        raise ValueError('actions_shards must map every indexed Actions repository to its own case-preserved path')
    return {path: identity for identity, path in paths.items()}


def bundle_targets(web, index):
    """Ordered snapshot targets: (relpath, path, required, expected_repository, expected_range)."""
    shard_owners = actions_shard_owners(index)
    targets = [('repositories.json', web / 'repositories.json', True, None, None)]
    names, snapshot_paths = set(), set()
    web_root = web.resolve()
    for entry in index['repositories']:
        if not isinstance(entry, dict) or not entry.get('name') or not entry.get('repository'):
            raise ValueError(f'index entry without name/repository identity: {entry!r}')
        if entry['name'] in names:
            raise ValueError(f"duplicate repository name in the index: {entry['name']}")
        names.add(entry['name'])
        snapshot = entry.get('snapshot')
        current_scope = entry.get('status') in ('success', 'partial')
        if snapshot is None or snapshot == '':
            if current_scope:
                raise ValueError(f"index entry {entry['name']} has status {entry.get('status')!r} but no "
                                 'snapshot file to prove its window matches the index range')
            continue  # pending or first-failed repository: no snapshot file expected yet
        if not isinstance(snapshot, str):
            raise ValueError(f"index entry {entry['name']} has a non-string snapshot reference: {snapshot!r}")
        if snapshot in snapshot_paths:
            raise ValueError(f'duplicate snapshot reference in the index: {snapshot}')
        snapshot_paths.add(snapshot)
        path = (web / snapshot).resolve()
        if web_root not in path.parents:
            raise ValueError(f"index entry {entry['name']} references a snapshot outside web/data: {snapshot}")
        expected_range = (index.get('start_ms'), index.get('end_ms')) if current_scope else None
        targets.append((snapshot, path, True, entry['repository'], expected_range))
    targets.append(('snapshot.json', web / 'snapshot.json', False, None, None))
    if index.get('actions_snapshot') is True:
        targets.append(('ubs-actions.json', web / 'ubs-actions.json', True, None, None))
    for relative in shard_owners:
        if relative in snapshot_paths:
            raise ValueError(f'duplicate snapshot reference in the index: {relative}')
        path = (web / relative).resolve()
        if web_root not in path.parents:
            raise ValueError(f'actions_shards references a snapshot outside web/data: {relative}')
        targets.append((relative, path, True, None, None))
    return targets


def valid_actions_snapshot(payload, index):
    """Check the Actions snapshot identity, repository scope, and collection outcome."""
    expected_repos = {'gitcode:' + entry['repository'] for entry in index['repositories']}
    complete = (isinstance(payload, dict) and payload.get('project_id') == 'ubs'
                and payload.get('collector') == 'gitcode-actions-v1'
                and payload.get('errors') == []
                and isinstance(payload.get('repositories'), dict)
                and set(payload['repositories']) == expected_repos)
    if not complete or 'actions_overview' not in index:
        return complete
    if not re.fullmatch(r'[a-f0-9]{64}', str(payload.get('snapshot_id'))):
        return False
    try:
        return index['actions_overview'] == overview_snapshot(payload)
    except (AttributeError, KeyError, TypeError):
        return False


def valid_actions_shard(payload, snapshot, identity):
    """Check the complete single-repository projection, including nested evidence."""
    expected = repository_snapshot(snapshot, identity)
    meta = expected['repositories'][identity].get('meta')
    if not isinstance(meta, dict) or meta.get('repository') != identity.removeprefix('gitcode:'):
        return False
    # Canonical JSON distinguishes numeric values from booleans and ignores object key order.
    try:
        return json.dumps(payload, sort_keys=True, allow_nan=False) == json.dumps(expected, sort_keys=True, allow_nan=False)
    except ValueError:
        return False


def verify(root, new_version=False):
    """Return (fingerprint, digests, manifest_state, error_count).

    new_version=True (daily --write-manifest) treats a self-consistent stale
    manifest from the restored previous bundle as the expected signal of a new
    version instead of an error; content checks stay strict either way.
    """
    web = root / 'web' / 'data'
    data = root / 'data'
    try:
        index, index_bytes = _load_index(web)
        # The first target is the index we have already read and parsed.
        _, *targets = bundle_targets(web, index)
    except ValueError as error:
        fail(str(error))
        return None, [], 'absent', 1
    referenced = sum(1 for _, _, required, _, _ in targets if required)
    info(f'index ok: {len(index["repositories"])} repositories, {referenced} snapshots referenced')
    shard_owners = {relative: identity for identity, relative in index.get('actions_shards', {}).items()}
    actions_snapshot = None
    errors = check_mirror('repositories.json', data, web, index_bytes)
    digests = [('repositories.json', hashlib.sha256(index_bytes).hexdigest())]
    for rel, path, required, expected, expected_range in targets:
        try:
            raw = path.read_bytes()
            payload = json.loads(raw.decode('utf-8'))
        except FileNotFoundError:
            if required:
                fail(f'missing snapshot {path} referenced by the index')
                errors += 1
            else:
                warn(f'{path} missing (ubs-engine compat copy; CI restores or fetches it)')
            continue
        except (OSError, ValueError) as error:
            fail(f'{path} is not valid JSON: {error}')
            errors += 1
            continue
        if rel == 'ubs-actions.json':
            if not valid_actions_snapshot(payload, index):
                fail(f'{path} is not a complete UBS Actions snapshot')
                errors += 1
                continue
            actions_snapshot = payload
        if rel in shard_owners and (actions_snapshot is None
                                    or not valid_actions_shard(payload, actions_snapshot, shard_owners[rel])):
            fail(f'{path} does not match the full UBS Actions snapshot for {shard_owners[rel]}')
            errors += 1
            continue
        if expected is not None:
            meta = payload.get('meta') if isinstance(payload, dict) else None
            repository = meta.get('repository') if isinstance(meta, dict) else None
            if repository != expected:
                fail(f'{path} belongs to {repository!r} but the index entry says {expected!r} (no cross-repo borrowing)')
                errors += 1
                continue
            if expected_range is not None:
                covered = (meta.get('start_ms'), meta.get('end_ms'))
                if covered != expected_range:
                    fail(f'{path} covers {covered[0]}–{covered[1]} but the index window is '
                         f'{expected_range[0]}–{expected_range[1]} (a stale snapshot must not ship as current scope)')
                    errors += 1
                    continue
        digests.append((rel, hashlib.sha256(raw).hexdigest()))
        if rel != 'ubs-actions.json' and rel not in shard_owners:
            errors += check_mirror(rel, data, web, raw)
    fingerprint = recompute_fingerprint({rel: digest for rel, digest in digests})
    errors += check_compat(data, web)
    manifest_state = check_manifest(web, digests, fingerprint, new_version=new_version)
    if manifest_state in ('mismatch', 'invalid'):
        errors += 1
    return fingerprint, digests, manifest_state, errors


def check_mirror(rel, data, web, published):
    """Compare the repo-root mirror with the exact published bytes we validated."""
    mirror = data / rel
    try:
        if mirror.read_bytes() != published:
            fail(f'mirror mismatch for {rel}: {mirror} differs from {web / rel} (mixed versions)')
            return 1
    except FileNotFoundError:
        warn(f'mirror {mirror} missing (local subset; the shared cache restores it in CI)')
    except OSError as error:
        fail(f'cannot read mirror {mirror}: {error}')
        return 1
    return 0


def check_compat(data, web):
    compat = data / 'snapshot.json'
    engine = web / 'repos' / (COMPAT_REPOSITORY + '.json')
    try:
        if compat.read_bytes() != engine.read_bytes():
            fail(f'{compat} does not match the current {engine} (stale compat snapshot = mixed versions)')
            return 1
    except FileNotFoundError:
        pass  # A local subset may omit one of the legacy files.
    except OSError as error:
        fail(f'cannot compare compat and engine snapshots: {error}')
        return 1
    return 0


def check_manifest(web, digests, fingerprint, new_version=False):
    """Compare the on-disk manifest against the bundle.

    A manifest must be internally consistent (its fingerprint matches its own
    files table) in every mode — a truncated or tampered table never passes.
    In strict mode (verify/restore/incremental) the table must also match the
    bundle exactly; in new-version mode (daily --write-manifest) a
    self-consistent stale manifest from the restored previous bundle is the
    expected signal of a new version and gets re-stamped, never shipped as-is.
    """
    path = web / MANIFEST_NAME
    if not path.exists():
        warn(f'{path} missing (first run or legacy bundle; version binding unavailable)')
        return 'absent'
    try:
        manifest = json.loads(path.read_text('utf-8'))
    except (OSError, ValueError) as error:
        fail(f'{path} is not valid JSON: {error}')
        return 'invalid'
    if not isinstance(manifest, dict) or not manifest.get('fingerprint'):
        fail(f'{path} has no fingerprint to compare against')
        return 'invalid'
    recorded = manifest.get('files')
    if not isinstance(recorded, dict) or not recorded:
        fail(f'{path} has no files table; a manifest must bind every artifact digest')
        return 'invalid'
    table_fingerprint = recompute_fingerprint(recorded)
    if manifest['fingerprint'] != table_fingerprint:
        fail(f'{path} is internally inconsistent: fingerprint {manifest["fingerprint"]} does not match '
             f'its own files table ({table_fingerprint}) — truncated or tampered manifest')
        return 'invalid'
    computed = {rel: digest for rel, digest in digests}
    problems = []
    if set(recorded) != set(computed):
        bundle_only = sorted(set(computed) - set(recorded))
        manifest_only = sorted(set(recorded) - set(computed))
        problems.append(f'file set differs (bundle-only: {bundle_only or "none"}, '
                        f'manifest-only: {manifest_only or "none"})')
    differing = sorted(rel for rel in set(recorded) & set(computed) if recorded[rel] != computed[rel])
    if differing:
        problems.append(f'digests differ for {differing}')
    if problems:
        detail = '; '.join(problems)
        if new_version:
            info(f'stale manifest from the previous bundle ({detail}); '
                 'new version detected — --write-manifest re-stamps this bundle')
            return 'stale'
        fail(f'manifest mismatch: {detail}')
        return 'mismatch'
    if manifest['fingerprint'] != fingerprint:
        fail(f'manifest fingerprint mismatch: expected {manifest["fingerprint"]}, bundle is {fingerprint}')
        return 'mismatch'
    info(f'manifest verified: bundle matches the recorded artifact fingerprint {fingerprint}')
    return 'verified'


def write_manifest(web, digests, fingerprint):
    payload = {
        'schema': 1,
        'fingerprint': fingerprint,
        'generated_at': datetime.now(timezone.utc).isoformat(),
        'files': {rel: digest for rel, digest in sorted(digests)},
    }
    path = web / MANIFEST_NAME
    atomic_write(path, (json.dumps(payload, ensure_ascii=False, indent=2) + '\n').encode('utf-8'))
    info(f'manifest written: {path.name} ({len(payload["files"])} files, {fingerprint})')


def main():
    parser = argparse.ArgumentParser(description='Verify the shared UBS snapshot bundle before any deploy or cache save.')
    parser.add_argument('--root', default=str(Path(__file__).resolve().parent),
                        help='repository root (defaults to the directory containing this script)')
    parser.add_argument('--write-manifest', action='store_true',
                        help='verify the bundle content, then stamp a fresh manifest (daily workflow; '
                             'a self-consistent stale manifest from the restored previous bundle is '
                             'expected here and gets re-stamped)')
    parser.add_argument('--ensure-manifest', action='store_true',
                        help='create the manifest only when absent (incremental workflow)')
    args = parser.parse_args()
    root = Path(args.root).resolve()
    fingerprint, digests, manifest_state, errors = verify(root, new_version=args.write_manifest)
    if fingerprint is None:
        return 1
    if errors == 0 and args.write_manifest:
        write_manifest(root / 'web' / 'data', digests, fingerprint)
        manifest_state = 'written'
    elif errors == 0 and args.ensure_manifest and manifest_state == 'absent':
        write_manifest(root / 'web' / 'data', digests, fingerprint)
        manifest_state = 'created'
    if errors:
        fail(f'{errors} bundle problem(s); refusing to publish or share this bundle')
        return 1
    info(f'ok files={len(digests)} fingerprint={fingerprint} manifest={manifest_state}')
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
