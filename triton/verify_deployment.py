"""Post-deployment verification: every published data file must match this exact build (REQ-022)."""
import argparse
import hashlib
import json
import os
import re
import time
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path

import validate_bundle
from .quality import fingerprint

RETRIES = 8
RETRY_SLEEP = 20
UBS_FETCH_WORKERS = 6


class DeploymentMismatch(RuntimeError):
    """Published files disagree with this build's manifests."""


def fetch(url):
    with urllib.request.urlopen(url, timeout=30) as response:
        return response.read()


def sha256_bytes(data):
    return hashlib.sha256(data).hexdigest()


def verify_triton(site, triton_manifest, *, fetch_resource=None):
    """The page loads /data/triton.json at runtime — verify that real entry, not embedded HTML (REQ-022 AC02)."""
    fetch_resource = fetch_resource if fetch_resource is not None else fetch
    manifest = json.loads(triton_manifest.read_text(encoding="utf-8"))
    url = site.rstrip("/") + "/data/triton.json"
    payload = json.loads(fetch_resource(url).decode("utf-8"))
    if fingerprint(payload) != manifest["sha256"]:
        raise DeploymentMismatch(
            f"triton.json at {url}: published data differs from this build (expected fingerprint {manifest['sha256']})")
    record = {"file": "triton.json", "url": url, "fingerprint": manifest["sha256"],
              "collected_at": manifest.get("collected_at")}
    # Presence is versioned: legacy manifests do not claim qualification
    # verification, while a new manifest cannot silently skip a missing file.
    if 'qualifications_sha256' in manifest:
        filename = manifest.get('qualifications_file', 'triton-qualifications-v1.json')
        expected = manifest['qualifications_sha256']
        if filename != 'triton-qualifications-v1.json' or not isinstance(expected, str) or not re.fullmatch(r'[0-9a-f]{64}', expected):
            raise DeploymentMismatch('qualifications manifest filename or sha256 is invalid')
        qualification_url = site.rstrip('/') + '/data/' + filename
        actual = sha256_bytes(fetch_resource(qualification_url))
        if actual != expected:
            raise DeploymentMismatch(f'{filename} at {qualification_url}: published sha256 {actual}, this build recorded {expected}')
        record['qualifications'] = {'file': filename, 'url': qualification_url, 'sha256': expected}
    return record


def _index_requirements(index_bytes, url):
    """Derive the required file set from the published index itself (A03).

    The manifest's declared table must cover everything the index references,
    so a truncated manifest can never shrink what gets verified. An index that
    cannot be derived from yields no requirements plus a problem — every
    manifest-recorded file is still digest-checked by the caller.
    """
    try:
        index = json.loads(index_bytes.decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as error:
        return {}, set(), {}, [f"repositories.json at {url} is not valid JSON: {error}"]
    repositories = index.get("repositories") if isinstance(index, dict) else None
    if not isinstance(repositories, list) or not repositories:
        return {}, set(), {}, [f"repositories.json at {url} has no repositories list "
                               "to derive the required files from"]
    required = {"repositories.json"}
    if index.get("actions_snapshot") is True:
        required.add("ubs-actions.json")
    for entry in repositories:
        snapshot = entry.get("snapshot") if isinstance(entry, dict) else None
        if snapshot:
            required.add(snapshot)
    try:
        shards = validate_bundle.actions_shard_owners(index)
    except ValueError as error:
        return index, required, {}, [f"repositories.json at {url}: {error}"]
    return index, required | shards.keys(), shards, []


def verify_ubs(site, ubs_manifest, *, fetch_resource=None):
    """The published index, every manifest-recorded file and every snapshot the
    published index references must match this build (REQ-022 AC01)."""
    fetch_resource = fetch_resource if fetch_resource is not None else fetch
    manifest = json.loads(ubs_manifest.read_text(encoding="utf-8"))
    files = manifest.get("files")
    if not isinstance(files, dict) or not files:
        raise DeploymentMismatch(f"{ubs_manifest} carries no file digests to verify against")
    recorded_fingerprint = manifest.get("fingerprint")
    table_fingerprint = validate_bundle.recompute_fingerprint(files)
    if recorded_fingerprint != table_fingerprint:
        raise DeploymentMismatch(
            f"{ubs_manifest} is internally inconsistent: fingerprint {recorded_fingerprint} does not "
            f"match its own files table ({table_fingerprint}) — truncated or tampered manifest")
    base = site.rstrip("/") + "/data/"
    index_url = base + "repositories.json"
    index_bytes = fetch_resource(index_url)
    index, required, shards, problems = _index_requirements(index_bytes, index_url)
    captured = {"repositories.json": index_bytes}
    actions_snapshot = None
    if shards:
        actions_url = base + "ubs-actions.json"
        try:
            raw = fetch_resource(actions_url)
            payload = json.loads(raw.decode("utf-8"))
        except (OSError, ValueError) as error:
            raise DeploymentMismatch(f"ubs-actions.json at {actions_url}: cannot load full UBS Actions snapshot ({error})") from error
        captured["ubs-actions.json"] = raw
        if validate_bundle.valid_actions_snapshot(payload, index):
            actions_snapshot = payload
        else:
            problems.append(f"ubs-actions.json at {actions_url}: not a complete UBS Actions snapshot")

    def digest_file(rel):
        url = base + rel
        try:
            raw = captured[rel] if rel in captured else fetch_resource(url)
        except OSError as error:
            return rel, None, f"{rel} at {url}: cannot fetch published file ({error})"
        if rel in shards and actions_snapshot is not None:
            try:
                matches = validate_bundle.valid_actions_shard(json.loads(raw.decode("utf-8")), actions_snapshot, shards[rel])
            except ValueError:
                matches = False
            if not matches:
                return rel, None, f"{rel} at {url}: does not match the full UBS Actions snapshot for {shards[rel]}"
        return rel, sha256_bytes(raw), None

    checked = []
    with ThreadPoolExecutor(max_workers=UBS_FETCH_WORKERS) as pool:
        for rel, actual, problem in pool.map(digest_file, sorted(set(files) | required)):
            url = base + rel
            digest = files.get(rel)
            if problem is not None:
                problems.append(problem)
            elif digest is None:
                problems.append(f"{rel} at {url}: required by the published index "
                                "but absent from this build's manifest")
            elif actual != digest:
                problems.append(f"{rel} at {url}: published sha256 {actual}, this build recorded {digest}")
            else:
                checked.append({"file": rel, "url": url, "sha256": digest})
    if problems:
        raise DeploymentMismatch("; ".join(problems))
    return {"files": checked, "file_count": len(checked), "fingerprint": recorded_fingerprint,
            "generated_at": manifest.get("generated_at")}


def verify_published_manifests(site, triton_manifest, ubs_manifest, catalog=None, *, fetch_resource=None):
    """Compare the published manifests and any supplied catalog against this build."""
    fetch_resource = fetch_resource if fetch_resource is not None else fetch
    manifests = {"triton-manifest.json": triton_manifest, "ubs-manifest.json": ubs_manifest}
    expected_paths = manifests.copy()
    if catalog is not None:
        expected_paths["catalog.json"] = catalog
    verified = {}
    problems = []
    for rel, path in expected_paths.items():
        url = site.rstrip("/") + "/data/" + rel
        try:
            actual = sha256_bytes(fetch_resource(url))
        except OSError as error:
            problems.append(f"{rel} at {url}: cannot fetch published file ({error})")
            continue
        expected = sha256_bytes(path.read_bytes())
        if actual != expected:
            problems.append(f"{rel} at {url}: published sha256 {actual} differs from this build's {expected}")
        else:
            verified[rel] = {"file": rel, "url": url, "sha256": actual}
    if problems:
        raise DeploymentMismatch("; ".join(problems))
    receipt = {"published_manifests": list(manifests)}
    if catalog is not None:
        receipt["catalog"] = verified["catalog.json"]
    return receipt


def check_all(site, triton_manifest, ubs_manifest, *, catalog=None, fetch_resource=None):
    """Run every verifier, allowing at most eight requests in flight.

    An injected fetch function may be called concurrently. Reported mismatches
    accumulate in verifier order.
    """
    checks = (
        ("triton", verify_triton, (triton_manifest,)),
        ("ubs", verify_ubs, (ubs_manifest,)),
        ("manifests", verify_published_manifests, (triton_manifest, ubs_manifest, catalog)),
    )
    problems, records = [], {}
    with ThreadPoolExecutor(max_workers=len(checks)) as pool:
        pending = {name: pool.submit(verify, site, *arguments, fetch_resource=fetch_resource)
                   for name, verify, arguments in checks}
        for name, result in pending.items():
            try:
                records[name] = result.result()
            except DeploymentMismatch as error:
                problems.extend(str(error).split("; "))
    return records, problems


def record_success(site, records):
    record = {"run_id": os.environ.get("GITHUB_RUN_ID"), "run_number": os.environ.get("GITHUB_RUN_NUMBER"),
              "workflow": os.environ.get("GITHUB_WORKFLOW"), "site": site.rstrip("/"),
              "verified_at": datetime.now(timezone.utc).isoformat(),
              "triton": records.get("triton"), "ubs": records.get("ubs")}
    catalog = records.get("manifests", {}).get("catalog")
    if catalog is not None:
        record["catalog"] = catalog
    print("[verify-deployment] PASS " + json.dumps(record, ensure_ascii=False), flush=True)
    write_summary(success_markdown(record))
    return record


def success_markdown(record):
    triton, ubs = record["triton"], record["ubs"]
    lines = ["## 部署后数据验证通过（REQ-022）",
             f"- 运行：{record.get('workflow') or 'workflow'} run {record.get('run_number') or '-'}（ID {record.get('run_id') or '-'}）",
             f"- 校验时刻：{record['verified_at']}",
             f"- Triton：{triton['url']} 指纹 `{triton['fingerprint']}`（采集时间 {triton.get('collected_at')}）",
             f"- UBS：{ubs['file_count']} 个公开文件逐一比对通过，束指纹 `{ubs['fingerprint']}`",
             "- 公开 manifest：triton-manifest.json 与 ubs-manifest.json 与本次构建逐字节一致"]
    if triton.get('qualifications'):
        qualification = triton['qualifications']
        lines.append(f"- Triton 指标资格：{qualification['url']} 逐字节指纹 `{qualification['sha256']}`")
    if record.get("catalog"):
        catalog = record["catalog"]
        lines.append(f"- 项目目录：{catalog['url']} 逐字节指纹 `{catalog['sha256']}`")
    return "\n".join(lines) + "\n"


def fail(site, problems):
    message = ("deployment verification FAILED — published files disagree with this build: " + "; ".join(problems)
               + ". The workflow fails; no rollback is claimed or performed "
                 "(Pages keeps serving the deployed version until a later run replaces it).")
    print(f"::error::[verify-deployment] {message}", flush=True)
    lines = (["## 部署后数据验证失败（REQ-022）", "不一致文件："] + [f"- {problem}" for problem in problems]
             + ["", "本次运行已失败；未执行也不会宣称自动回滚，Pages 继续提供当前已部署版本。"])
    write_summary("\n".join(lines) + "\n")
    raise DeploymentMismatch(message)


def write_summary(markdown):
    path = os.environ.get("GITHUB_STEP_SUMMARY")
    if path:
        with open(path, "a", encoding="utf-8") as handle:
            handle.write(markdown + "\n")


def run(site, triton_manifest, ubs_manifest, *, catalog=None):
    """Verify until consistent or retries run out; return the success record (REQ-022 AC04)."""
    problems = []
    for attempt in range(1, RETRIES + 1):
        try:
            records, problems = check_all(site, triton_manifest, ubs_manifest, catalog=catalog)
        except Exception as error:  # network/parse failures retry like mismatches
            problems = [f"verification error: {error!r}"]
        if not problems:
            return record_success(site, records)
        print(f"[verify-deployment] attempt {attempt}/{RETRIES}: " + "; ".join(problems), flush=True)
        if attempt < RETRIES:
            time.sleep(RETRY_SLEEP)
    fail(site, problems)


def main():
    parser = argparse.ArgumentParser(
        description="Verify published dashboard data against this build's manifests (REQ-022)")
    parser.add_argument("url", help="published site base URL, e.g. https://user.github.io/repo")
    parser.add_argument("--triton-manifest", default="web/data/triton-manifest.json")
    parser.add_argument("--ubs-manifest", default="web/data/ubs-manifest.json")
    parser.add_argument("--catalog", type=Path, help="this build's staged catalog.json")
    args = parser.parse_args()
    triton_manifest, ubs_manifest = Path(args.triton_manifest), Path(args.ubs_manifest)
    for kind, path in (("manifest", triton_manifest), ("manifest", ubs_manifest), ("catalog", args.catalog)):
        if path is not None and not path.is_file():
            print(f"::error::[verify-deployment] {kind} missing: {path} "
                  "— cannot verify without this build's baseline", flush=True)
            return 1
    try:
        run(args.url, triton_manifest, ubs_manifest, catalog=args.catalog)
    except DeploymentMismatch:
        return 1  # details already reported via ::error:: and the run summary
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
