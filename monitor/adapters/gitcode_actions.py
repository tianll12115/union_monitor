"""Calculate PR feedback from verified GitCode Actions runs."""

from bisect import bisect_left
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor, as_completed
from fnmatch import fnmatchcase
from threading import Lock
from urllib.parse import urlencode


def summarize(created_ms, runs, required_workflows):
    """Report the first decision and first pass, keeping PR revisions separate."""
    required = set(required_workflows)
    decisions = []
    passed_at = None
    successful = defaultdict(set)
    attempts = defaultdict(int)
    for run in runs:
        if run["workflow"] in required and run["sha"]:
            attempts[run["sha"], run["workflow"]] += max(1, run.get("attempt") or 1)
    terminal = sorted(
        (run for run in runs if run["workflow"] in required and run["sha"]
         and run["status"] in {"passed", "failed"}
         and run["feedback_ms"] is not None and run["feedback_ms"] >= created_ms),
        key=lambda run: (run["feedback_ms"], run["status"] != "failed", run["id"]),
    )
    for run in terminal:
        timestamp = run["feedback_ms"]
        workflow = run["workflow"]
        workflows = successful[run["sha"]]
        if run["status"] == "failed":
            workflows.discard(workflow)
            decisions.append((timestamp, "failed", run["id"]))
        else:
            workflows.add(workflow)
            if required <= workflows:
                decisions.append((timestamp, "passed", run["id"]))
                if passed_at is None:
                    passed_at = timestamp
    timestamp, status, run_id = decisions[0] if decisions else (None, None, None)
    # A partial rerun can overwrite the first attempt in the API. If it
    # could precede the first recorded decision, the original latency is unknown.
    if timestamp is not None and any(
        run["sha"] and (run.get("attempt") or 1) > 1
        and (run.get("start_ms") or created_ms) <= timestamp for run in runs
    ):
        timestamp, status, run_id = None, None, None
    return {
        "feedback_ms": timestamp - created_ms if timestamp is not None else None,
        "feedback_status": status,
        "feedback_run_id": run_id,
        "pass_ms": passed_at - created_ms if passed_at is not None else None,
        "rerun": any(count > 1 for count in attempts.values()) or any(
            run["workflow"] in required and run["sha"] and run.get("event") == "Note" for run in runs
        ),
    }


def elapsed(start, end):
    """Subtract observed Unix millisecond timestamps with a valid order."""
    if type(start) is int and type(end) is int and 0 < start <= end:
        return end - start
    return None


def normalize_run(raw, pr, revisions, cutoff_ms, *, required_jobs=()):
    """Project the Actions detail into evidence fields safe to publish."""
    started = raw.get("start_time")
    ended = raw.get("end_time")
    sha = raw.get("head_sha")
    same_pr = str(raw.get("pull_request_id")) == str(pr["number"])
    association = same_pr and bool(sha)
    if association and sha != (pr.get("head") or {}).get("sha"):
        association = any(revision["sha"] == sha and started
                          and revision["time_ms"] <= started for revision in revisions)
    jobs = {}
    failed_at = []
    for stage in raw.get("stages") or []:
        for job in stage.get("jobs") or []:
            job_start = job.get("start_time")
            job_end = job.get("end_time")
            observed = type(job_end) is int and 0 < job_end <= cutoff_ms
            job_started = type(job_start) is int and 0 < job_start <= cutoff_ms
            job_status = job.get("status") if observed else "PENDING"
            identity = (job["id"], job.get("exec_id"))
            jobs[identity] = {
                "id": job["id"],
                "execution_id": job.get("exec_id"),
                "name": job["identifier"],
                "display_name": job.get("name") or job["identifier"],
                "status": job_status,
                "start_ms": job_start if job_started else None,
                "end_ms": job_end if observed else None,
                "queue_ms": elapsed(job.get("apply_time"), job_start)
                if job_started else None,
                "duration_ms": elapsed(job_start, job_end) if observed else None,
            }
            if (job_status == "FAILED" and not job.get("continue_on_error")
                    and (not required_jobs or job["identifier"] in required_jobs)
                    and not job.get("is_shadow") and elapsed(started, job_end) is not None):
                failed_at.append(job_end)
    revision_sha = sha if association else None
    # A comment-triggered run can report the workflow base SHA. The bound PR,
    # completed comment-association job and a unique virtual merge near the
    # run start corroborate the revision actually checked out by the workflow.
    if (revision_sha is None and same_pr and sha and raw["event"] == "Note"
            and sha == (pr.get("base") or {}).get("sha")
            and any(job["name"] == "associate_pr_comment" and job["status"] == "COMPLETED"
                    for job in jobs.values())):
        merges = [item for item in revisions if item.get("source") == "virtual_merge"
                  and type(started) is int and 0 <= started - item["time_ms"] <= 10000]
        if len(merges) == 1:
            revision_sha = merges[0]["sha"]
    # Run outcomes require PR identity. Feedback also requires a verified revision.
    outcome = "pending"
    feedback = None
    if not same_pr:
        outcome = "unassociated"
    elif elapsed(started, ended) is not None and ended <= cutoff_ms:
        outcome = {
            "COMPLETED": "passed", "FAILED": "failed",
            "CANCELED": "cancelled", "IGNORED": "skipped", "SKIPPED": "skipped",
        }.get(raw.get("status"), "pending")
        if outcome == "passed":
            completed = {job["name"] for job in jobs.values() if job["status"] == "COMPLETED"}
            if set(required_jobs) <= completed:
                feedback = ended
            elif failed_at:
                outcome, feedback = "failed", min(failed_at)
            else:
                outcome = "unverified"
        elif outcome == "failed":
            feedback = min((time for time in failed_at if time <= ended), default=ended)
    return {
        "id": raw["workflow_run_id"], "sha": revision_sha,
        "reported_sha": sha, "workflow": raw["file_path"], "event": raw["event"],
        "attempt": raw.get("attempt"), "number": raw.get("run_number"), "outcome": outcome,
        "status": outcome if revision_sha is not None else "unassociated",
        "feedback_ms": feedback if revision_sha is not None else None,
        "start_ms": started, "end_ms": ended if type(ended) is int and ended <= cutoff_ms else None,
        "jobs": list(jobs.values()),
    }


def action_pages(client, path, filters=None):
    """Require a complete, duplicate-free listing before trusting an empty scope."""
    seen = set()
    expected = None
    for page in range(1, 1001):
        query = urlencode(dict(filters or {}, per_page=100, page=page))
        payload = client.get(f"{path}?{query}", mutable=True)
        rows = payload.get("workflow_runs")
        total = payload.get("total_count")
        if not isinstance(rows, list):
            raise ValueError("Actions pagination has no usable workflow_runs array")
        if type(total) is not int or total < 0 or (expected is not None and total != expected):
            raise ValueError("Actions pagination reported an invalid or changing total_count")
        expected = total
        for row in rows:
            run_id = row["workflow_run_id"]
            if run_id in seen:
                raise ValueError("Actions pagination repeated a run")
            seen.add(run_id)
            yield row
        if len(seen) == total:
            return
        if not rows or len(seen) > total:
            raise ValueError("Actions pagination does not account for total_count")
    raise ValueError("Actions pagination exceeded the page budget")


def revision_evidence(pr, logs, candidates, cutoff_ms):
    """Resolve only unique source prefixes and PR-specific virtual merge SHAs."""
    import re
    from metrics import extract_events, ms

    logs = [(log, timestamp) for log in logs
            if (timestamp := ms(log.get("created_at"))) is not None and timestamp <= cutoff_ms]
    candidates = sorted(set(candidates))
    revisions = []
    for event in extract_events(pr, (log for log, _ in logs), []):
        sha = event.get("sha")
        if not sha:
            continue
        index = bisect_left(candidates, sha)
        match = candidates[index] if index < len(candidates) and candidates[index].startswith(sha) else None
        ambiguous = index + 1 < len(candidates) and candidates[index + 1].startswith(sha)
        if len(sha) == 40:
            ambiguous = ambiguous or (match is not None and match != sha)
            match = sha
        if match is not None and not ambiguous:
            revisions.append({"sha": match, "time_ms": event["time_ms"]})
    virtual_merge = re.compile(
        r"^(?:create|update) merge request\[project id:\s*\d+,\s*iid:\s*(\d+),"
        r"\s*commit_id:\s*([0-9a-f]{40})\][, ]+virtual merging success$",
        re.IGNORECASE,
    )
    for log, timestamp in logs:
        match = virtual_merge.fullmatch(log.get("content") or "")
        if log.get("action") == "commit" and match and int(match[1]) == pr["number"]:
            revisions.append({
                "sha": match[2].lower(), "time_ms": timestamp, "source": "virtual_merge",
            })
    return revisions


def _select_prs(rows, branches, start_ms, cutoff_ms):
    from metrics import ms

    selected = {}
    for pr in rows:
        created = ms(pr["created_at"])
        branch = pr["base"]["ref"]
        if start_ms <= created < cutoff_ms and any(fnmatchcase(branch, pattern) for pattern in branches):
            number = pr["number"]
            if type(number) is not int or number < 1:
                raise ValueError("PR pagination has an invalid repository PR number")
            if number in selected:
                raise ValueError("PR pagination repeated a repository PR number")
            selected[number] = pr
    return selected


def _complete_pr_projection(pr):
    """Require the live list to carry every field consumed from PR detail."""
    for parent, field in (("base", "sha"), ("head", "sha"), ("user", "login")):
        value = pr.get(parent)
        if not isinstance(value, dict) or not isinstance(value.get(field), str) or not value[field]:
            return False
    return (
        all(isinstance(pr.get(field), str) for field in ("title", "state"))
        and all(field in pr and (pr[field] is None or isinstance(pr[field], str))
                for field in ("closed_at", "merged_at"))
    )


def _read_records(read_record, ordered, workers):
    if workers <= 1 or len(ordered) <= 1:
        return list(map(read_record, ordered))

    records = [None] * len(ordered)
    remaining = iter(enumerate(ordered))
    lock = Lock()
    stopped = False

    def observe():
        nonlocal stopped
        while True:
            with lock:
                task = None if stopped else next(remaining, None)
            if task is None:
                return
            index, item = task
            try:
                records[index] = read_record(item)
            except Exception:
                with lock:
                    stopped = True
                raise

    # Workers refill independently, without leaving queued PRs after a failure.
    # All reads still use the same Client and its aggregate rate limit.
    with ThreadPoolExecutor(max_workers=workers) as pool:
        try:
            completions = as_completed(pool.submit(observe) for _ in range(min(workers, len(ordered))))
            for future in completions:
                future.result()
        finally:
            with lock:
                stopped = True
    return records


def collect_repository(client, repository, config, start, cutoff, *, workers=1):
    """Read the PR cohort independently from the Actions run population."""
    from metrics import ms

    api = "https://api.gitcode.com/api"
    pulls = f"{api}/v5/repos/{repository}/pulls"
    actions = f"{api}/v8/repos/{repository}/actions/runs"
    cutoff_ms = ms(cutoff)
    start_ms = max(ms(start), ms(config["effective_at"]))
    branches = set(config["target_branches"])
    workflows = set(config["workflow_paths"])
    filters = {"state": "all", "created_after": start, "created_before": cutoff, "sort": "created"}
    listed = client.pages(pulls, filters) if start_ms < cutoff_ms else []
    selected = _select_prs(listed, branches, start_ms, cutoff_ms)

    indexed = defaultdict(list)
    unidentified = 0
    if selected:
        for run in action_pages(client, actions, {"startTime": start_ms, "endTime": cutoff_ms}):
            pr_number = str(run.get("pull_request_id") or "")
            started = run.get("start_time")
            if (run["file_path"] not in workflows or run["event"] not in {"MR", "Note"}
                    or (started is not None and started > cutoff_ms)):
                continue
            if not pr_number.isdecimal():
                unidentified += 1
            elif int(pr_number) in selected:
                indexed[int(pr_number)].append(run)

    # A second list costs one request per 100 rows, plus an empty page for
    # exact multiples. A different sort direction has a distinct cache key.
    verified = {}
    complete = sum(_complete_pr_projection(selected[number]) for number in indexed)
    if complete > len(listed) // 100 + 1:
        refreshed = _select_prs(
            client.pages(pulls, dict(filters, direction="asc")), branches, start_ms, cutoff_ms,
        )
        if refreshed.keys() != selected.keys():
            raise ValueError("PR cohort changed identity or base during collection")
        for number, pr in refreshed.items():
            first = selected[number]
            if pr["base"]["ref"] != first["base"]["ref"] or ms(pr["created_at"]) != ms(first["created_at"]):
                raise ValueError(f"PR #{number} changed identity or base during collection")
            if number in indexed and _complete_pr_projection(pr):
                verified[number] = pr

    def read_record(item):
        number, pr = item
        detail_url = f"{pulls}/{number}"
        revisions = []
        related = indexed.get(number, ())
        if related:
            if number in verified:
                pr = verified[number]
            else:
                detail = client.get(detail_url, mutable=True)
                if detail["number"] != number or detail["base"]["ref"] != pr["base"]["ref"]:
                    raise ValueError(f"PR #{number} changed identity or base during collection")
                pr = detail
            candidates = {entry["head_sha"] for entry in related if entry.get("head_sha")}
            head = (pr.get("head") or {}).get("sha")
            if candidates - {head}:
                revisions = revision_evidence(
                    pr, client.pages(f"{detail_url}/operate_logs"), candidates | {head or ""},
                    cutoff_ms,
                )

        normalized = []
        for entry in related:
            run_id = entry["workflow_run_id"]
            raw = client.get(f"{actions}/{run_id}", mutable=True)
            for field in ("workflow_run_id", "pull_request_id", "head_sha", "file_path", "event"):
                if raw.get(field) != entry.get(field):
                    raise ValueError(f"Actions list/detail mismatch for {run_id}: {field}")
            required_jobs = config.get("required_jobs", {}).get(raw["file_path"], ())
            normalized.append(normalize_run(raw, pr, revisions, cutoff_ms, required_jobs=required_jobs))

        # Historical workflow paths represent successive implementations of the same gate.
        created = ms(pr["created_at"])
        feedback = summarize(created, [dict(run, workflow="pr-gate") for run in normalized], ["pr-gate"])
        return {
            "number": number, "title": pr["title"], "state": pr["state"],
            "repository": repository, "base_branch": pr["base"]["ref"],
            "created_ms": created, "url": f"https://gitcode.com/{repository}/pull/{number}",
            "author": (pr.get("user") or {}).get("login"),
            "head_sha": (pr.get("head") or {}).get("sha"),
            "merged_ms": ms(pr.get("merged_at")), "closed_ms": ms(pr.get("closed_at")),
            "feedback": feedback, "runs": normalized,
        }

    records = _read_records(read_record, sorted(selected.items()), workers)

    return {
        "meta": {
            "repository": repository, "start_ms": ms(start), "end_ms": cutoff_ms,
            "effective_start_ms": start_ms, "expected_prs": len(selected),
            "unidentified_runs": unidentified,
            "collected_prs": len(records), "profile": "ubs-actions-first-feedback-v1",
        },
        "prs": records,
    }


def community_stats(prs):
    """Pool PR samples directly, so small repositories do not dominate P90."""
    from statistics import median, quantiles

    def describe(values):
        count = len(values)
        return {
            "count": count,
            "p50_ms": median(values) if count else None,
            "p90_ms": quantiles(values, n=10, method="inclusive")[8] if count > 1
            else next(iter(values), None),
        }

    metrics = [pr["feedback"] for pr in prs]
    feedback = [entry["feedback_ms"] for entry in metrics if entry["feedback_ms"] is not None]
    first_pass = [entry["pass_ms"] for entry in metrics if entry["pass_ms"] is not None]
    count = len(metrics)
    passed = sum(entry["feedback_status"] == "passed" for entry in metrics)
    return {
        "eligible_prs": count,
        "feedback": describe(feedback),
        "first_pass": describe(first_pass),
        "without_feedback": count - len(feedback),
        "first_feedback_pass_rate": passed / len(feedback) if feedback else None,
        "rerun_rate": sum(entry["rerun"] for entry in metrics) / count if count else None,
        "coverage": len(feedback) / count if count else None,
    }


def collect(project, context, work_dir, *, runner=None, now=None):
    """Run the Actions collector through the unified repository quality gate."""
    import json
    from pathlib import Path

    from metrics import ms
    from . import collect_repositories

    window = context.window_for(project)
    if runner is None:
        from os import environ
        from tempfile import TemporaryDirectory
        from collect import Client
        from . import _default_now

        root = Path(__file__).resolve().parents[2]
        configs = json.loads((root / "ubs_actions_gates.json").read_text("utf-8"))

        def runner(repository, _project, _context):
            slug = repository["repository_id"].split(":", 1)[1]
            with TemporaryDirectory(prefix="ubs-actions-") as raw:
                snapshot = collect_repository(
                    Client(Path(raw), refresh=True, gitcode_token=environ.get("GITCODE_TOKEN")),
                    slug, dict(configs[slug], target_branches=repository["target_branches"]),
                    window["start_at"], window["end_at"], workers=4,
                )
            snapshot["meta"]["collected_at"] = (now or _default_now)()
            return snapshot

    def validate(repository, _project, _context, snapshot):
        meta = snapshot["meta"]
        prs = snapshot["prs"]
        expected = {
            "repository": repository["repository_id"].split(":", 1)[1],
            "profile": "ubs-actions-first-feedback-v1",
            "start_ms": ms(window["start_at"]),
            "end_ms": ms(window["end_at"]),
            "expected_prs": len(prs),
            "collected_prs": len(prs),
        }
        errors = [f"{key} does not match the Actions snapshot contract"
                  for key, value in expected.items() if meta.get(key) != value]
        return {"passed": not errors, "errors": errors}

    return collect_repositories(project, context, work_dir, runner=runner, validator=validate, now=now)
