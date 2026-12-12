"""Detect stale or inconsistent public data; this does not trigger collection.

The remote manifest is an integrity baseline, not proof of a trusted release.
Production deployment separately compares it to the exact build's manifest.
"""
import argparse
import json
import os
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path, PurePosixPath
from tempfile import TemporaryDirectory

from triton import verify_deployment
from validate_bundle import valid_actions_snapshot

SHANGHAI = timezone(timedelta(hours=8))
SITE = "https://tianll12115.github.io/union_monitor"


def deadlines(now):
    if now.tzinfo is None:
        raise ValueError("health check clock must have a timezone")
    day = now.astimezone(SHANGHAI).replace(hour=0, minute=0, second=0, microsecond=0)
    due = {}
    for project in ("ubs", "triton"):
        slots = [(7, 30, 195)]  # daily build timeout 180 min + publication allowance
        if project == "triton":
            slots += [(hour, 0, 105) for hour in range(0, 24, 4)]  # refresh + publication allowance
        candidates = []
        for offset in (-1, 0):
            for hour, minute, grace in slots:
                slot = day + timedelta(days=offset, hours=hour, minutes=minute)
                if slot + timedelta(minutes=grace) <= now:
                    candidates.append(slot)
        due[project] = max(candidates)
    return due


def _timestamp(value, now):
    stamp = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if stamp.tzinfo is None or stamp > now + timedelta(minutes=5):
        raise ValueError("timestamp is naive or in the future")
    return stamp


def check_freshness(timestamps, now, *, triton_window=None):
    errors = []
    for project, due in deadlines(now).items():
        try:
            cutoff = _timestamp(timestamps[project], now)
            if project == "triton" and triton_window is not None:
                observed = _timestamp(triton_window.get("collected_at"), now)
                if cutoff > observed:
                    raise ValueError("window_end follows collected_at")
                if "window_start" in triton_window and _timestamp(triton_window["window_start"], now) >= cutoff:
                    raise ValueError("window_start must precede window_end")
        except (KeyError, TypeError, AttributeError, ValueError) as error:
            errors.append(f"{project}: invalid collection time ({error})")
            continue
        if cutoff < due:
            errors.append(f"{project}: last data {cutoff.isoformat()}, overdue planned slot {due.isoformat()}")
    return errors


def inspect_site(site, now):
    base = site.rstrip("/") + "/data/"
    with TemporaryDirectory(prefix="dashboard-health-") as directory:
        inspected = {base + rel for rel in ("repositories.json", "triton.json", "ubs-actions.json")}
        verified_bytes = {}

        def fetch_resource(url):
            if url in verified_bytes:
                return verified_bytes[url]
            data = verify_deployment.fetch(url)
            if url in inspected:
                verified_bytes[url] = data
            return data

        manifests = {}
        for name in ("ubs", "triton"):
            url = base + name + "-manifest.json"
            raw = verify_deployment.fetch(url)
            verified_bytes[url] = raw
            manifests[name] = json.loads(raw)
            Path(directory, name + "-manifest.json").write_bytes(raw)
        # A remote manifest must not navigate out of the public data directory.
        for rel in manifests["ubs"].get("files", {}):
            path = PurePosixPath(rel)
            if path.is_absolute() or ".." in path.parts or "\\" in rel or ":" in rel:
                raise ValueError(f"unsafe manifest path: {rel!r}")
        records, problems = verify_deployment.check_all(
            site, Path(directory, "triton-manifest.json"), Path(directory, "ubs-manifest.json"),
            fetch_resource=fetch_resource)
        if problems:
            return {"site": site, "checked_at": now.isoformat(), "scope": "public integrity and freshness",
                    "timestamps": {}, "checks": records, "problems": problems, "success": False}
        index = json.loads(verified_bytes[base + "repositories.json"])
        payload = json.loads(verified_bytes[base + "triton.json"])
        actions_snapshot = index.get("actions_snapshot") is True
        if actions_snapshot:
            actions = json.loads(verified_bytes[base + "ubs-actions.json"])
            if not valid_actions_snapshot(actions, index):
                problems.append("ubs: incomplete Actions snapshot")
            window = actions.get("window") if isinstance(actions, dict) else None
            # A newly collected or republished snapshot can still cover an older window.
            ubs_timestamp = window.get("end_at") if isinstance(window, dict) else None
        else:
            ubs_timestamp = index.get("generated_at")
        # Selection ends when discovery starts, even if observation finishes in
        # a later slot. Only legacy documents with no window contract can fall
        # back to observation time. A broken modern window must fail closed.
        legacy = not ({"window_start", "window_end", "discovery", "e2e_metric_version"} & payload.keys())
        observed = payload.get("collected_at")
        timestamps = {"ubs": ubs_timestamp, "triton": observed if legacy else payload.get("window_end")}
        problems.extend(check_freshness(timestamps, now, triton_window=None if legacy else payload))
        entries = index.get("repositories")
        if not isinstance(entries, list) or not entries:
            problems.append("ubs: no repository entries")
        elif not actions_snapshot:
            for entry in entries:
                if entry.get("status") != "success" or entry.get("meta", {}).get("errors"):
                    problems.append(f"ubs/{entry.get('name')}: collection not successful")
                # An updated index must not hide old per-repository data.
                errors = check_freshness({"ubs": entry.get("meta", {}).get("collected_at"),
                                          "triton": timestamps["triton"]}, now)
                problems.extend(f"ubs/{entry.get('name')}: {error}" for error in errors if error.startswith("ubs:"))
        return {"site": site, "checked_at": now.isoformat(), "scope": "public integrity and freshness",
                "timestamps": timestamps, "triton_collected_at": observed,
                "triton_freshness_basis": "legacy_observation_only" if legacy else "window_end",
                "checks": records, "problems": problems,
                "success": not problems}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--site", default=SITE)
    parser.add_argument("--output", default="test-results/published-health.json")
    args = parser.parse_args()
    report = None
    for attempt in range(1, 4):
        now = datetime.now(timezone.utc)
        try:
            report = inspect_site(args.site, now)
        except Exception as error:
            report = {"site": args.site, "checked_at": now.isoformat(), "success": False,
                      "problems": [f"public health check error: {error}"]}
        if report["success"]:
            break
        if attempt < 3:
            time.sleep(5)
    target = Path(args.output)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    result = "PASS" if report["success"] else "FAIL"
    lines = [f"Published dashboard health: {result}",
             "Public fingerprints and planned freshness; this is not source completeness or release promotion proof."]
    if report.get("triton_freshness_basis") == "legacy_observation_only":
        lines.append("Legacy Triton snapshot has no window. Only observation time was checked.")
    lines += report["problems"]
    print("\n".join(lines))
    if os.environ.get("GITHUB_STEP_SUMMARY"):
        with open(os.environ["GITHUB_STEP_SUMMARY"], "a", encoding="utf-8") as handle:
            handle.write("\n".join(lines) + "\n")
    return 0 if report["success"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
