"""Fill gaps in the incremental workflow's UBS cache from its published site."""

import argparse
import json
import shutil
import time
from pathlib import Path, PurePosixPath
from urllib.error import HTTPError, URLError
from urllib.parse import quote
from urllib.request import urlopen

from repository_store import atomic_write
from validate_bundle import MANIFEST_NAME, bundle_targets, load_index


def download(url):
    for attempt in range(3):
        try:
            with urlopen(url, timeout=20) as response:
                return response.read()
        except HTTPError as error:
            if error.code == 404:
                return None
            if attempt == 2 or (error.code < 500 and error.code not in (408, 429)):
                raise
        except (URLError, TimeoutError) as error:
            if isinstance(getattr(error, 'reason', None), FileNotFoundError):
                return None
            if attempt == 2:
                raise
        time.sleep(2 ** attempt)


def restore(root, site):
    web = root / 'web' / 'data'
    data = root / 'data'
    base = site.rstrip('/') + '/data/'
    counts = dict(cache=0, fallback=0, mirrored=0)

    def ensure(relative, target, required=True):
        if target.is_file() and target.stat().st_size:
            counts['cache'] += 1
            return True
        body = download(base + quote(relative))
        if not body:
            if required:
                raise ValueError(f'missing or empty {base + quote(relative)}')
            return False
        atomic_write(target, body)
        counts['fallback'] += 1
        print(f'[ensure-UBS-data] restored {relative} from {base}')
        return True

    def mirror_missing(relative, source):
        mirror = data / relative
        if not mirror.exists():
            mirror.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(source, mirror)
            counts['mirrored'] += 1

    index_path = web / 'repositories.json'
    ensure('repositories.json', index_path)
    index = load_index(web)
    targets = bundle_targets(web, index)
    actions_files = {'ubs-actions.json', *index.get('actions_shards', {}).values()}
    manifest = web / MANIFEST_NAME
    recorded = {}
    if ensure(MANIFEST_NAME, manifest, required=False):
        recorded = json.loads(manifest.read_bytes())['files']
        if not isinstance(recorded, dict):
            raise ValueError('UBS manifest files must be an object')

    for relative, target, required, _, _ in targets:
        if relative == 'repositories.json':
            continue
        path = PurePosixPath(relative)
        if path.is_absolute() or '..' in path.parts or any(char in relative for char in '\\:\0'):
            raise ValueError(f'unsafe UBS snapshot path: {relative!r}')
        if required or relative in recorded:
            ensure(relative, target)
        elif not target.is_file():
            continue
        if relative not in actions_files:
            mirror_missing(relative, target)
    mirror_missing('repositories.json', index_path)
    print('[ensure-UBS-data] summary: ' + ' '.join(f'{key}={value}' for key, value in counts.items()))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--site', required=True)
    parser.add_argument('--root', type=Path, default=Path.cwd())
    args = parser.parse_args()
    try:
        restore(args.root.resolve(), args.site)
    except (OSError, ValueError, KeyError, TypeError) as error:
        print(f'::error::[ensure-UBS-data] refusing to deploy: {error}')
        return 1
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
