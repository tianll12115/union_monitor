"""Collect the UBS Actions cohort and stage it for Pages."""

import hashlib
import json
import os
import re
from datetime import datetime, timezone
from pathlib import Path
from tempfile import TemporaryDirectory

from repository_store import atomic_json
from .adapters.gitcode_actions import collect
from .context import RunContext, iso_utc


def overview_snapshot(snapshot):
    """Project the same window, PR feedback and run totals without job evidence."""
    overview = {key: snapshot[key] for key in (
        "project_id", "collector", "collected_at", "window", "errors", "snapshot_id",
    )}
    repositories = {}
    for identity, repo in snapshot["repositories"].items():
        prs = []
        for pr in repo["prs"]:
            row = {key: pr[key] for key in (
                "repository", "number", "state", "base_branch", "created_ms", "merged_ms", "feedback",
            ) if key in pr}
            row["runs"] = [{**{key: run[key] for key in (
                "id", "status", "outcome", "number", "start_ms", "end_ms",
            ) if key in run}, "jobs": []} for run in pr["runs"]]
            prs.append(row)
        repositories[identity] = {"meta": repo["meta"], "prs": prs}
    return {**overview, "repositories": repositories}


def actions_shard_path(repository):
    name = repository.rsplit("/", 1)[-1] if isinstance(repository, str) else ""
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]*", name):
        raise ValueError(f"Invalid Actions repository name: {name!r}")
    return f"repos/actions/{name}.json"


def actions_shard_paths(snapshot):
    paths = {}
    for identity, repo in snapshot["repositories"].items():
        repository = repo["meta"]["repository"]
        if identity != f"gitcode:{repository}":
            raise ValueError(f"Actions repository identity mismatch: {identity!r}")
        paths[identity] = actions_shard_path(repository)
    if len({path.casefold() for path in paths.values()}) != len(paths):
        raise ValueError("Actions repository shard paths overlap")
    return paths


def repository_snapshot(snapshot, identity):
    return {**snapshot, "repositories": {identity: snapshot["repositories"][identity]}}


def refresh(root, project, cutoff, collector=collect):
    context = RunContext(
        run_id=os.environ.get("GITHUB_RUN_ID", "local"),
        code_sha=os.environ.get("GITHUB_SHA", "local"),
        cutoff_at=cutoff,
    )
    project = {**project, "collector": "gitcode-actions-v1"}
    with TemporaryDirectory(prefix="ubs-actions-publish-") as work:
        report = collector(project, context, work)
        if report["collection_status"] != "success" or report.get("validation_status") != "passed":
            raise RuntimeError(report.get("error") or "Actions repository validation failed")
        raw = (Path(work) / "ubs" / "snapshot.json").read_bytes()
        snapshot = json.loads(raw)
        snapshot["snapshot_id"] = hashlib.sha256(raw).hexdigest()
    web = root / "web" / "data"
    index_file = web / "repositories.json"
    if index_file.exists():
        index = json.loads(index_file.read_text("utf-8"))
    else:
        index = {"repositories": []}
        for repo in project["repositories"]:
            slug = repo["repository_id"].split(":", 1)[1]
            index["repositories"].append({
                "name": slug.split("/")[-1], "repository": slug, "status": "pending",
            })
    index["actions_snapshot"] = True
    index["actions_overview"] = overview_snapshot(snapshot)
    index["actions_shards"] = actions_shard_paths(snapshot)
    for identity, relative in index["actions_shards"].items():
        atomic_json(web / relative, repository_snapshot(snapshot, identity))
    atomic_json(web / "ubs-actions.json", snapshot)
    atomic_json(index_file, index)
    mirror = root / "data" / "repositories.json"
    if mirror.exists():
        atomic_json(mirror, index)
    return report


def main():
    # Keep one cutoff at the same precision as GitCode's PR timestamps.
    cutoff = iso_utc(datetime.now(timezone.utc).replace(microsecond=0))
    root = Path(__file__).resolve().parents[1]
    catalog = json.loads((root / "catalog.json").read_text("utf-8"))
    project = next(project for project in catalog["projects"] if project["project_id"] == "ubs")
    report = refresh(root, project, cutoff)
    print(json.dumps(report, ensure_ascii=False))


if __name__ == "__main__":
    main()
