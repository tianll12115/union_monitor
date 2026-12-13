"""Incremental reads anchored to a successful daily publication, never another delta."""
import hashlib
import io
import json
import os
import subprocess
from datetime import timedelta
from urllib.error import HTTPError
from zipfile import ZipFile

from source_workers import ordered_reads

REUSE_WINDOW = timedelta(hours=64)


def _download(repo):
    # Use the workflow's read-only token for this repository, not the upstream PAT.
    def get(path):
        return subprocess.check_output(
            ["gh", "api", f"repos/{repo}/actions/{path}"], timeout=60,
            env={**os.environ, "GH_TOKEN": os.environ["TRITON_HISTORY_TOKEN"]},
            stderr=subprocess.DEVNULL,
        )

    rows = json.loads(get("workflows/pages.yml/runs?branch=main&status=success&per_page=1"))
    run = rows["workflow_runs"][0]
    if (run["path"] != ".github/workflows/pages.yml" or run["head_branch"] != "main"
            or run["conclusion"] != "success" or run["repository"]["full_name"] != repo):
        raise ValueError("wrong daily publication")
    rid = int(run["id"])
    name = f"triton-collection-{rid}-{run['run_attempt']}"
    artifacts = json.loads(get(f"runs/{rid}/artifacts?per_page=100"))["artifacts"]
    artifact, = [a for a in artifacts if a["name"] == name and not a["expired"]]
    if artifact["size_in_bytes"] > 64 * 1024 ** 2:
        raise ValueError("daily artifact too large")
    data = get(f"artifacts/{int(artifact['id'])}/zip")
    if "sha256:" + hashlib.sha256(data).hexdigest() != artifact["digest"]:
        raise ValueError("daily artifact digest mismatch")
    return rid, data


def restore(end):
    try:
        rid, data = _download(os.environ["GITHUB_REPOSITORY"])
        with ZipFile(io.BytesIO(data)) as archive:
            return History(rid, archive, end)
    except Exception as error:
        # Only recovery is optional. Live source failures must propagate.
        print(f"Daily baseline unavailable ({type(error).__name__}), collecting in full", flush=True)
        return None


class History:
    def __init__(self, rid, archive, end):
        from .dashboard import dt
        from .discovery import replay_discovery
        self.rid = rid
        meta = json.loads(archive.read("runs.json"))
        ledger = json.loads(archive.read("discovery-ledger.json"))
        self.cutoff = dt(meta["window_end"])
        if not (end - timedelta(days=7) <= self.cutoff < end
                and dt(meta["window_start"]) == self.cutoff - timedelta(hours=72)
                and dt(ledger["creation_cutoff"]) == self.cutoff
                and dt(ledger["creation_floor"]) == self.cutoff - timedelta(days=93)
                and ledger["rerun_lookback_days"] == 90 and not ledger.get("incremental")):
            raise ValueError("incompatible history")
        replay_discovery(meta, meta["runs"], ledger)
        self.entries = ledger["entries"]
        self.reusable = {}
        self.reused = set()
        for row in meta["runs"]:
            # Reserve two four-hour refresh intervals before rows leave the
            # window. Daily reconciliation also reads expired reusable rows.
            if (row["run_attempt"] != 1 or row["status"] != "completed"
                    or not row.get("conclusion") or not row.get("updated_at")
                    or dt(row["created_at"]) < self.cutoff - REUSE_WINDOW):
                continue
            run_id = row["id"]
            jobs = json.loads(archive.read(f"jobs/{run_id}-1.json"))
            if isinstance(jobs, list) and all(
                job["status"] == "completed" and job["run_id"] == run_id
                and job["run_attempt"] == 1 for job in jobs
            ):
                self.reusable[run_id] = row, jobs

    def cold_rows(self, origin, start, end):
        """None means the entire original range must be queried."""
        from .dashboard import dt
        if end - self.cutoff > timedelta(hours=24):
            return None
        cold = []
        for entry in self.entries:
            created = dt(entry["created_at"])
            if origin <= created < start - timedelta(days=35):
                latest = dt(entry["run_started_at"]) or created
                if entry.get("status") != "completed" or latest >= start:
                    return None
                cold.append(entry)
        return cold

    def lookup(self, row):
        record = self.reusable.get(row["id"])
        if record is None or row != record[0]:
            return None
        self.reused.add(row["id"])
        return record[1]

    def reconcile(self, api, rows, workers):
        """Compare full reads and recover corrections even after a late daily run."""
        from .dashboard import collect_attempt_jobs
        live = {r["id"]: r["jobs"] for r in rows if r["run_attempt"] == 1}
        missing = sorted(self.reusable.keys() - live.keys())

        def reread(run_id):
            try:
                return collect_attempt_jobs(api, {"id": run_id}, 1)
            except HTTPError as exc:
                exc.close()
                if exc.code != 404:
                    raise
                return None

        live.update(zip(missing, ordered_reads(reread, missing, workers)))
        changed = {str(k): live[k] for k, (_, old) in self.reusable.items() if live[k] != old}
        return {"daily_run": self.rid, "checked": len(self.reusable),
                "outside_current_evidence": missing, "changed_jobs": changed}
