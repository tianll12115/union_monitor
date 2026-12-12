#!/usr/bin/env python3
"""Collect Triton-Ascend PR checks and build a portable operations dashboard."""
from __future__ import annotations

import argparse
import csv
import gzip
import html
import http.client
import json
import hashlib
import math
import os
import time
import urllib.error
import urllib.parse
import urllib.request
from collections import defaultdict
from contextlib import closing
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timedelta, timezone
from pathlib import Path
from threading import Lock

from source_http import HTTPSGetSession
from source_workers import ordered_reads
from .quality import CSV_FIELDS

REPO = "triton-lang/triton-ascend"
API = f"https://api.github.com/repos/{REPO}"
REPO_ROOT = Path(__file__).resolve().parent.parent
EVIDENCE = REPO_ROOT / "evidence" / "triton"
UTC = timezone.utc
REST_WORKERS = 4
REQUEST_INTERVAL = 0.125
FOCUS_JOBS = {
    "linux-aarch64-a3-800i-4, py3.10": "a3-py310",
    "linux-aarch64-a3-800i-4, py3.11": "a3-py311",
    "linux-aarch64-a5-800i-4, py3.12": "a5-py312",
}


def dt(value):
    return datetime.fromisoformat(value.replace("Z", "+00:00")) if value else None


def iso(value):
    return value.astimezone(UTC).isoformat().replace("+00:00", "Z")


def percentile(values, q):
    values = sorted(values)
    if not values:
        return None
    pos = (len(values) - 1) * q
    lo, hi = math.floor(pos), math.ceil(pos)
    if lo == hi:
        return values[lo]
    return values[lo] + (values[hi] - values[lo]) * (pos - lo)


def _duration_seconds(text):
    total = 0
    for amount, unit in __import__("re").findall(r"(\d+)\s*([hms])", text or ""):
        total += int(amount) * {"h": 3600, "m": 60, "s": 1}[unit]
    return total


def extract_focus_job_links(source):
    """Find the three community-operations matrix jobs exposed by a run page."""
    import re
    found={}
    pattern=r'<a\b[^>]*href="([^"]*/actions/runs/(\d+)/job/(\d+)[^"]*)"[^>]*>\s*<strong>(.*?)</strong>'
    for href,run_id,job_id,label_html in re.findall(pattern,source,re.I|re.S):
        label=html.unescape(re.sub(r"<[^>]+>","",label_html)).strip()
        matched=next(((needle,key) for needle,key in FOCUS_JOBS.items() if needle in label),None)
        if not matched: continue
        url="https://github.com"+html.unescape(href).split("#",1)[0]
        found[int(job_id)]={"id":int(job_id),"run_id":int(run_id),"name":label,"key":matched[1],"url":url}
    return list(found.values())


def parse_job_header(source, as_of):
    """Derive execution timing from GitHub's public job header fragment.

    TS28-007/4.2: this fragment has no ``job.created_at``. Borrowing the attempt
    or workflow origin here would silently turn workflow queueing into runner
    queueing, so the job wait stays unknown until API evidence exists.
    """
    import re
    text=html.unescape(re.sub(r"<[^>]+>"," ",source))
    text=" ".join(text.split()).lower()
    timestamp=re.search(r'datetime="([^"]+)"',source,re.I)
    duration=re.search(r'\bin\s+((?:\d+\s*[hms]\s*)+)',text,re.I)
    run_seconds=_duration_seconds(duration.group(1)) if duration else None
    completed_at=dt(timestamp.group(1)) if timestamp else None
    started_at=completed_at-timedelta(seconds=run_seconds) if completed_at and run_seconds is not None else None
    if "queued" in text or "waiting" in text:
        status="queued";conclusion=None
    elif "in progress" in text:
        status="in_progress";conclusion=None
    else:
        status="completed" if completed_at else "unknown"
        conclusion="failure" if "failed" in text else "cancelled" if "cancel" in text else "success" if "succeeded" in text else None
    # TS28-007/4.2: no job-level created_at means no measured job queue. The
    # execution duration is still source-derived and kept.
    wait_seconds=None
    return {"status":status,"conclusion":conclusion,
            "started_at":iso(started_at) if started_at else None,"completed_at":iso(completed_at) if completed_at else None,
            "wait_seconds":wait_seconds,"run_seconds":run_seconds}


def parse_run_html(source):
    """Parse public Actions HTML. Used for PR linkage and job names without API quota."""
    import re
    clean=lambda value: html.unescape(re.sub(r"<[^>]+>", "", value or "")).strip()
    def first(pattern):
        match=re.search(pattern,source,re.I|re.S)
        return clean(match.group(1)) if match else None
    name=first(r'PageHeader-parentLink-label[^>]*>(.*?)</span>')
    title=first(r'class="markdown-title"[^>]*>(.*?)</span>')
    pr_match=re.search(r'href="/triton-lang/triton-ascend/pull/(\d+)"',source)
    at=first(r'<relative-time[^>]+datetime="([^"]+)"')
    label=(first(r'aria-label="([^"]+):\s*"') or "").lower()
    if "failure" in label: conclusion="failure"
    elif "cancel" in label: conclusion="cancelled"
    elif "success" in label: conclusion="success"
    else: conclusion=None
    status="completed" if conclusion else "in_progress"
    jobs=[]
    for block in re.findall(r'<streaming-graph-job\b.*?</streaming-graph-job>',source,re.I|re.S):
        job_name=first.__wrapped__(r'') if False else None
        match=re.search(r'data-target="streaming-graph-job.name"[^>]*>(.*?)</span>',block,re.I|re.S)
        if not match: continue
        job_name=clean(match.group(1))
        duration_match=re.search(r'flex-self-baseline[^>]*>(.*?)</div>',block,re.I|re.S)
        duration=_duration_seconds(clean(duration_match.group(1))) if duration_match else None
        failed="failure" in block.lower() or "color-fg-danger" in block.lower()
        jobs.append({"name":job_name,"status":"completed" if conclusion else "in_progress",
                     "conclusion":"failure" if failed else ("success" if conclusion else None),
                     "duration_seconds":duration,"steps":[]})
    return {"name":name,"pr":int(pr_match.group(1)) if pr_match else None,"pr_title":title,
            "created_at":at,"status":status,"conclusion":conclusion,"jobs":jobs}


def parse_pr_base_html(source):
    """Extract the PR merge target branch from GitHub's embedded page payload."""
    import re
    match=re.search(r'"baseBranch"\s*:\s*"([^"]+)"',source)
    return html.unescape(match.group(1)) if match else None


def extract_pr_base_ref(payload):
    """Read the target branch from GitHub's pull request API response."""
    return ((payload or {}).get("base") or {}).get("ref")


def merge_run_evidence(api_row, page_row):
    """Combine sources while retaining authoritative REST lifecycle fields."""
    merged={**api_row,**page_row}
    merged["status"]=api_row.get("status") or page_row.get("status")
    merged["conclusion"]=api_row.get("conclusion") if api_row.get("status")=="completed" else page_row.get("conclusion")
    merged["created_at"]=api_row.get("created_at") or page_row.get("created_at")
    merged["name"]=api_row.get("name") or page_row.get("name")
    return merged


def _job(row):
    """Serialize one job without ever disguising an anomaly as a measured zero.

    DQ-09/TS28-007: an inverted timestamp pair (source data defect) keeps its raw
    fields, reports ``measurement_error`` and leaves the derived duration null.
    ``max(0, negative)`` is rejected because it would present a cancelled or
    skipped job as a real zero-second execution.
    """
    start = dt(row.get("started_at"))
    end = dt(row.get("completed_at"))
    created = dt(row.get("created_at"))
    inverted_wait = bool(start and created and start < created)
    inverted_run = bool(start and end and end < start)
    from .run_e2e import job_step_conflicts
    timeline_conflict = job_step_conflicts(row)
    errors = []
    if inverted_wait:
        errors.append("源时间戳异常：开始时间早于创建时间，排队不适用")
    if inverted_run:
        errors.append("源时间戳异常：结束时间早于开始时间，执行不适用")
    if timeline_conflict:
        errors.append("源 job/step 时间矛盾，执行不适用")
    return {
        "id": row.get("id"), "name": row.get("name") or "未命名任务",
        "status": row.get("status"), "conclusion": row.get("conclusion"),
        "created_at": row.get("created_at"), "started_at": row.get("started_at"),
        "completed_at": row.get("completed_at"), "url": row.get("html_url"),
        "runner_name": row.get("runner_name"), "runner_label": row.get("runner_label"),
        "wait_seconds": None if inverted_wait else ((start-created).total_seconds() if start and created else None),
        "measurement_error": "；".join(errors) if errors else None,
        "wait_inverted": inverted_wait,
        "run_inverted": inverted_run,
        "timeline_conflict": timeline_conflict,
        "run_seconds": None if inverted_run or timeline_conflict else ((end-start).total_seconds() if start and end else row.get("duration_seconds")),
        "failed_steps": [s.get("name") for s in row.get("steps", []) if s.get("conclusion") in ("failure", "timed_out", "action_required")],
    }


def workflow_timing(workflow, as_of):
    """Derive the TS28-002 workflow timing contract from retained job evidence.

    ``first_job_wait_seconds`` is ``min(valid started_at) - attempt origin`` and
    ``execution_span_seconds`` is ``max(completed_at) - min(started_at)`` — a
    wall-clock span, never a sum of parallel jobs. A rerun without a reliable
    queue origin keeps the wait empty instead of borrowing the first attempt's
    ``created_at``. Inverted or incomplete evidence is explained, not clamped.
    Missing reasons are explicit so the card and export can say why a value is
    absent.
    """
    attempt = int(workflow.get("attempt") or 1)
    attempt_source = workflow.get("attempt_source")
    jobs = [j for j in (workflow.get("jobs") or []) if isinstance(j, dict)]
    active = [j for j in jobs if j.get("conclusion") != "skipped"]
    jobs_complete = workflow.get("jobs_complete") is not False
    starts = [dt(j.get("started_at")) for j in active if dt(j.get("started_at"))]
    ends = [dt(j.get("completed_at")) for j in active if dt(j.get("completed_at"))]
    if attempt == 1:
        origin, origin_source = dt(workflow.get("created_at")), "workflow_created"
    elif attempt_source == "enumerated":
        created = [dt(j.get("created_at")) for j in active if dt(j.get("created_at"))]
        origin, origin_source = (min(created), "first_job_created") if created else (None, None)
    else:
        origin, origin_source = None, None
    wait = span = None
    anomaly = None
    if origin and starts:
        if min(starts) >= origin:
            wait = (min(starts) - origin).total_seconds()
        else:
            anomaly = "源时间戳异常：首个 job 开始早于 attempt 起点"
    complete_jobs = bool(active) and all(
        j.get("status") == "completed" and not j.get("timeline_conflict") and dt(j.get("started_at")) and dt(j.get("completed_at"))
        and dt(j.get("completed_at")) >= dt(j.get("started_at")) for j in active)
    if jobs_complete and complete_jobs and starts and ends and max(ends) >= min(starts):
        span = (max(ends) - min(starts)).total_seconds()
    if not active:
        missing = "无有效 job 明细（可能被跳过或未获取）"
    elif not jobs_complete:
        missing = "job 分页不完整，执行跨度不适用"
    elif attempt > 1 and origin is None:
        missing = "重跑前置排队起点未知，首任务等待留空"
    elif anomaly:
        missing = anomaly
    elif wait is None:
        missing = "缺少首任务开始时间或 attempt 起点"
    elif span is None:
        missing = "job 尚未全部完成，执行跨度仅截至采集观测"
    else:
        missing = None
    return {
        "attempt_origin": iso(origin) if origin else None,
        "attempt_origin_source": origin_source,
        "first_job_wait_seconds": wait,
        "execution_span_seconds": span,
        "timing_complete": span is not None,
        "timing_missing_reason": missing,
        "timing_anomaly": anomaly,
        "timing_measurement_kind": "workflow_wall_clock",
        "timing_as_of": as_of,
    }


def focus_from_jobs(jobs):
    import re
    result=[]
    for raw in jobs:
        name=raw.get("name", "")
        chip=re.search(r"linux-(?:aarch64|amd64)-(a[35])-",name)
        py=re.search(r"py(3\.(?:10|11|12))",name)
        if chip and py:
            job=_job(raw)
            job["key"]=chip[1]+"-py"+py[1].replace(".","")
            result.append(job)
    return result


def _is_npu_job(job):
    import re
    identity=" ".join(str(job.get(key) or "") for key in ("name","runner_name","runner_label")).lower()
    return bool(re.search(r"linux-(?:aarch64|amd64)-a\d",identity) or "ascend950" in identity)


def _historical_attempt_row(base, attempt, jobs, metadata=None):
    """Historical lifecycle fields come only from the attempt REST resource.

    Jobs establish measurements, never the workflow conclusion. Missing metadata
    leaves an unknown failed-collection row rather than an inferred success.
    """
    fields = ("status", "conclusion", "run_started_at", "created_at", "updated_at")
    if metadata is not None:
        if not isinstance(metadata, dict) or metadata.get("id") != base.get("id") or type(metadata.get("run_attempt")) is not int or metadata["run_attempt"] != attempt:
            raise RuntimeError("historical attempt metadata identity mismatch")
        if any(key not in metadata for key in fields) or not metadata.get("status"):
            raise RuntimeError("historical attempt metadata lifecycle incomplete")
        for key in ("workflow_id", "path"):
            if base.get(key) is not None and metadata.get(key) != base[key]:
                raise RuntimeError("historical attempt metadata workflow identity mismatch")
    row={k:v for k,v in base.items()
         if k not in ("jobs","jobs_complete","jobs_error","focus_jobs","run_attempt",
                      "status","conclusion","run_started_at","updated_at","html_url")}
    row.update({key: metadata.get(key) if metadata is not None else None for key in fields})
    url = (base.get("html_url") or "").split("/attempts/")[0]
    attempt_source = "rest_attempt" if metadata is not None else "enumerated"
    row.update(run_attempt=attempt, html_url=url+f"/attempts/{attempt}" if url else None,
               jobs=jobs,jobs_complete=metadata is not None,focus_jobs=focus_from_jobs(jobs),
               attempt_source=attempt_source)
    return row


RERUN_LOOKBACK = timedelta(days=90)


def run_in_window(row, start, end):
    """A run belongs to the window when the current attempt started inside it
    (a rerun may target a run first created long before the window) or when the
    run itself was created inside it; fully out-of-window runs are association
    evidence only and never counted into the current window."""
    for field in ("run_started_at", "created_at"):
        value = dt(row.get(field))
        if value and start <= value <= end:
            return True
    return False


def build_batches(runs, as_of, window_start=None):
    """Group independently-triggered workflows by PR head SHA; keep reruns separate.

    Attempt identity is (run_id, run_attempt): attempt 1 rows join the initial
    PR+SHA batch together with auxiliary workflows, every later attempt is its
    own batch keyed by run and attempt, so history is never overwritten by the
    latest attempt and re-collecting an attempt never doubles it."""
    now = dt(as_of)
    unique = {}
    for row in sorted(runs,key=lambda r:r.get("created_at") or ""):
        unique[(row.get("id"), int(row.get("run_attempt") or 1))] = row
    groups = defaultdict(list)
    for row in unique.values():
        attempt = int(row.get("run_attempt") or 1)
        if attempt > 1:
            key = (row.get("pr"), row.get("head_sha"), "rerun", row.get("id"), attempt)
        else:
            # A pushed commit is the E2E identity. Auxiliary workflows may start much later,
            # but they still belong to the same PR head SHA and must not create extra dots.
            key = (row.get("pr"), row.get("head_sha"), "initial") if row.get("pr") else (None, row.get("head_sha"), "unresolved", row.get("id"), attempt)
        groups[key].append(row)
    batches = []
    for key, rows in groups.items():
        rows.sort(key=lambda r: r.get("created_at") or "")
        exact_times = [dt(r.get("trigger_at")) for r in rows if r.get("trigger_exact") and dt(r.get("trigger_at"))]
        if exact_times:
            # A trusted trigger event for this attempt wins over any derived start.
            exact = True; start = min(exact_times); start_source = "trigger_event"
        elif key[2] == "rerun":
            # The run's created_at is the FIRST attempt's start; using it here would bill
            # the gap between attempts to this rerun. Only the attempt's own start
            # (run_started_at) is provable for this attempt; without it E2E stays empty.
            attempt_starts = [dt(r.get("run_started_at")) for r in rows if dt(r.get("run_started_at"))]
            exact = False; start = min(attempt_starts) if attempt_starts else None
            start_source = "attempt_start" if start else None
        else:
            created_times = [dt(r.get("created_at")) for r in rows if dt(r.get("created_at"))]
            exact = False; start = min(created_times) if created_times else None
            start_source = "workflow_created" if start else None
        running = any(r.get("status") != "completed" for r in rows)
        ends = [dt(r.get("updated_at")) for r in rows if r.get("status") == "completed" and dt(r.get("updated_at"))]
        end = max(ends) if ends and not running else None
        conclusions = {r.get("conclusion") for r in rows}
        if running:
            status = "running"
        elif conclusions & {"failure", "timed_out", "action_required", "startup_failure"}:
            status = "failure"
        elif conclusions & {"cancelled", "stale"}:
            status = "cancelled"
        elif conclusions <= {"success", "skipped", "neutral", None}:
            status = "success"
        else:
            status = "unknown"
        # REQ-019: a completed batch without end evidence must not have its E2E
        # fabricated by measuring to as_of; only running batches observe to now.
        measured_end = end or (now if running else None)
        span = (measured_end - start).total_seconds() if start and measured_end else None
        # REQ-019: an inverted span is invalid evidence, never a clamped 0-second E2E.
        inverted = span is not None and span < 0
        duration = None if inverted else span
        critical = max(rows, key=lambda r: dt(r.get("updated_at")) or datetime.min.replace(tzinfo=UTC))
        action = next((r for r in rows if (r.get("name") or "").lower()=="integration tests"), critical)
        workflows = []
        focus_jobs=[]
        for r in rows:
            focus_jobs.extend(r.get("focus_jobs",[]))
            workflows.append({
                "id": r.get("id"), "name": r.get("name") or "未命名 workflow",
                "status": r.get("status"), "conclusion": r.get("conclusion"),
                "created_at": r.get("created_at"), "updated_at": r.get("updated_at"),
                "url": r.get("html_url"), "attempt": r.get("run_attempt") or 1,
                "jobs": [_job(j) for j in r.get("jobs", [])],
                "jobs_complete": bool(r.get("jobs_complete")),
                "event":r.get("event"), "pr":r.get("pr"), "pr_url":r.get("pr_url"), "head_sha":r.get("head_sha"), "pr_evidence":r.get("pr_evidence"),
            })
        first = rows[0]
        run_times = sorted(dt(r.get("created_at")) for r in rows if dt(r.get("created_at")))
        aggregation_note = None
        aggregation_span = 0
        # TA-004: an attempt-1 PR+SHA group may aggregate workflows triggered by
        # different pushes across hours/days. We do not invent a unique trigger
        # split; instead we disclose the count and creation span so the point is
        # never misread as a single gate trigger.
        if len(rows) > 1 and key[2] in ("initial", "unresolved"):
            aggregation_span = int((run_times[-1] - run_times[0]).total_seconds()) if len(run_times) > 1 else 0
            span_text = f"（首尾创建相隔 {aggregation_span} 秒，可能含多个独立触发）" if aggregation_span else ""
            aggregation_note = (f"同一 PR+提交下聚合 {len(rows)} 个独立 workflow run{span_text}"
                                "；本点按 PR+SHA 观测跨度聚合，未还原单次门禁。")
        base_branch=next((r.get("base_branch") for r in rows if r.get("base_branch")),None)
        npu_jobs=[job for workflow in workflows for job in workflow["jobs"] if _is_npu_job(job)]
        npu_waits=[job["wait_seconds"] for job in npu_jobs if job.get("wait_seconds") is not None]
        npu_missing=any(r.get("jobs_complete") is False for r in rows) or any(j.get("wait_seconds") is None and j.get("conclusion")!="skipped" for j in npu_jobs)
        missing = []
        if inverted: missing.append("workflow 时间倒置，E2E 无效")
        if not running and start and end is None: missing.append("无完成时间证据，E2E 留空")
        if key[2] == "rerun" and start is None: missing.append("无本次 attempt 起点证据，E2E 留空")
        if any(not r.get("jobs_complete") for r in rows): missing.append("部分 workflow 的 job 明细未采集")
        pr_candidates=sorted({c for r in rows for c in (r.get("pr_candidates") or [])})
        if not first.get("pr") and first.get("event") in (None,"pull_request","pull_request_target"):
            missing.append(
                "PR 归属存在多个候选（"+ "、".join(f"#{n}" for n in pr_candidates) +"），不计入 PR 统计"
                if pr_candidates else "未可靠关联 PR")
        batches.append({
            "id": "-".join(str(x) for x in key if x is not None),
            "pr": first.get("pr"), "pr_candidates": pr_candidates,
            "title": first.get("pr_title") or first.get("display_title") or "标题未获取",
            "pr_url": first.get("pr_url"), "author": first.get("author"),
            "branch": first.get("branch"), "base_branch":base_branch or "未知目标分支", "sha": first.get("head_sha"),
            "kind": "rerun" if key[2] == "rerun" else "initial",
            "start_at": iso(start) if start else None, "end_at": iso(end) if end else None,
            "duration_seconds": duration, "status": status,
            "complete": status in ("success", "failure") and not missing,
            "approximate": start is not None and not exact, "start_source": start_source,
            "critical_workflow": critical.get("name"),
            "action_url": action.get("html_url"), "action_name": action.get("name") or "GitHub Actions",
            "workflows": workflows, "focus_jobs":focus_jobs, "npu_jobs":npu_jobs,
            "workflow_run_count": len(rows), "aggregation_span_seconds": aggregation_span, "aggregation_note": aggregation_note,
            "npu_data_missing": npu_missing, "npu_queue_seconds":max(npu_waits) if npu_waits and not npu_missing else None, "missing": missing,
        })
    batches.sort(key=lambda b: b["start_at"] or "")
    if window_start:
        # Out-of-window attempts are association evidence only: batches whose own
        # start falls before the display window are never counted into it.
        boundary = dt(window_start)
        batches = [b for b in batches if not b["start_at"] or dt(b["start_at"]) >= boundary]
    for batch in batches:
        batch["e2e_sample_eligible"], batch["e2e_exclusion_reason"] = e2e_qualification(batch)
    by_pr=defaultdict(list)
    for batch in batches:
        # Missing PRs are independent run/attempt records, not one fictional PR.
        key = batch["pr"] if batch.get("pr") is not None else ("unresolved", batch["id"])
        by_pr[key].append(batch)
    for rows in by_pr.values():
        for index,batch in enumerate(rows,1):
            batch["e2e_index"]=index;batch["e2e_total"]=len(rows)
    return batches


class GitHub:
    def __init__(self, *, session=None, cache=None):
        self.session = session
        self.cache = cache
        self._blocked_reason = None
        self.token = os.getenv("GH_TOKEN") or os.getenv("GITHUB_TOKEN")
        self.calls = 0
        self._request_lock = Lock()
        self._next_request = 0

    def _reserve_request(self):
        while True:
            with self._request_lock:
                if self._blocked_reason:
                    raise RuntimeError(self._blocked_reason)
                now = time.monotonic()
                wait = self._next_request - now
                if wait <= 0:
                    self._next_request = now + REQUEST_INTERVAL
                    self.calls += 1
                    return
            time.sleep(wait)

    def _rate_limited(self, error, attempt):
        # A retry deadline or exhausted quota applies to the whole collection.
        # Already submitted job lookups must not continue hitting the endpoint.
        headers = {key.lower(): value for key, value in (error.headers or {}).items()}
        remaining = headers.get("x-ratelimit-remaining")
        retry = headers.get("retry-after")
        if error.code == 403 and remaining != "0" and retry is None:
            with self._request_lock:
                self._blocked_reason = "GitHub API 拒绝访问，请核实访问权限或限流状态。"
            raise RuntimeError(self._blocked_reason) from None
        try:
            delay = max(1, int(retry)) if retry is not None else 0
            if remaining == "0":
                reset = int(headers.get("x-ratelimit-reset", ""))
                delay = max(delay, reset - int(time.time()) + 2, 1)
        except (TypeError, ValueError):
            delay = None  # No reliable deadline. Stop this run.
        if delay == 0:
            delay = 60 * 2 ** attempt
        with self._request_lock:
            if delay is not None and delay <= 60 and attempt < 3:
                self._next_request = max(self._next_request, time.monotonic() + delay)
                return
            self._blocked_reason = "GitHub API 配额不足，本轮停止请求。"
        raise RuntimeError(self._blocked_reason) from None

    def get(self, url, payload=None):
        target = url if url.startswith("https://") else API + url
        headers = {"Accept":"application/vnd.github+json", "User-Agent":"triton-gate-e2e-dashboard", "X-GitHub-Api-Version":"2022-11-28"}
        headers["Accept-Encoding"] = "gzip"
        data = json.dumps(payload).encode() if payload is not None else None
        if data is not None: headers["Content-Type"] = "application/json"
        page = (self.cache.page(target, headers["X-GitHub-Api-Version"])
                if self.cache is not None and data is None else None)
        for attempt in range(4):
            request = urllib.request.Request(target, data=data, headers=headers)
            if request.host != "api.github.com" or request.type != "https":
                raise RuntimeError("Unexpected GitHub API origin")
            if self.token:
                request.add_unredirected_header("Authorization", "Bearer " + self.token)
            if page and page.tag:
                request.add_unredirected_header("If-None-Match", page.tag)
            try:
                self._reserve_request()
                stream = (self.session.open(request) if self.session is not None and data is None
                          else urllib.request.urlopen(request, timeout=45))
                with stream as response:
                    if response.headers.get("Content-Encoding", "").lower() == "gzip":
                        with gzip.GzipFile(fileobj=response) as body:
                            result = json.load(body)
                    else:
                        result = json.load(response)
                    response_headers = dict(response.headers)
                if page:
                    page.observe(result, response_headers)
                return result, response_headers
            except urllib.error.HTTPError as exc:
                if exc.code == 304 and page and page.tag:
                    exc.close()
                    response_headers = dict(exc.headers or {})
                    if page.confirmed(response_headers):
                        if page.has_next and not any(k.lower() == "link" for k in response_headers):
                            response_headers["Link"] = '<next>; rel="next"'
                        return page.data, response_headers
                    if attempt < 3:
                        page = None
                        continue
                if exc.code in (403, 429):
                    exc.close()
                    self._rate_limited(exc, attempt)
                    continue
                if exc.code >= 500 and attempt < 3:
                    exc.close()
                    time.sleep(2 ** attempt); continue
                raise
            except (urllib.error.URLError, OSError) as exc:
                # Transient transport failures (SSL EOF, connection reset) are
                # retried like 5xx: a dropped TLS read is not a data gap, and it
                # must never be reported as a missing job list (REQ-018/UDR-004).
                if attempt < 3:
                    time.sleep(2 ** attempt); continue
                raise
            except (http.client.HTTPException, EOFError):
                # A truncated response body (IncompleteRead) or a malformed
                # status line or a truncated gzip stream is a transport failure too.
                # Without this clause one short read aborted a whole refresh
                # (2026-10-31: "IncompleteRead(0 bytes read, 8889 more expected)").
                if attempt < 3:
                    time.sleep(2 ** attempt); continue
                raise

    def force_push_history(self, number):
        """Retrieve both sides of force pushes, including commits removed from REST history."""
        query = """query($number:Int!, $cursor:String) {
          repository(owner:"triton-lang", name:"triton-ascend") {
            pullRequest(number:$number) {
              timelineItems(first:100, after:$cursor, itemTypes:[HEAD_REF_FORCE_PUSHED_EVENT]) {
                nodes { ... on HeadRefForcePushedEvent {
                  id createdAt beforeCommit { oid } afterCommit { oid }
                } }
                pageInfo { hasNextPage endCursor }
              }
            }
          }
        }"""
        out=[]; cursor=None; seen=set()
        while True:
            result,_=self.get("https://api.github.com/graphql", {
                "query":query, "variables":{"number":number,"cursor":cursor}})
            if result.get("errors"):
                raise RuntimeError("GitHub PR history query failed: "+json.dumps(result["errors"],ensure_ascii=False))
            try:
                page=result["data"]["repository"]["pullRequest"]["timelineItems"]
                nodes=page["nodes"]; info=page["pageInfo"]
                if not isinstance(nodes,list) or not isinstance(info["hasNextPage"],bool): raise ValueError()
            except (KeyError,TypeError,ValueError):
                raise RuntimeError(f"PR {number} force-push history response incomplete") from None
            out.extend(nodes)
            if not info["hasNextPage"]: return out
            cursor=info.get("endCursor")
            if not nodes or not cursor or cursor in seen:
                raise RuntimeError(f"PR {number} history pagination did not advance")
            seen.add(cursor)

    def pages(self, path, field=None, limit=None):
        out=[]; page=1; expected=None; seen=set()
        while True:
            sep="&" if "?" in path else "?"
            data,_=self.get(f"{path}{sep}per_page=100&page={page}")
            if field is not None:
                # REQ-018: a missing, null or non-array list field is a contract
                # failure that fails the refresh; it is never a legal empty page.
                if not isinstance(data, dict) or not isinstance(data.get(field), list):
                    raise RuntimeError(f"{path}: page {page} response has no usable '{field}' array")
                rows=data[field]
            else:
                rows=data
                if not isinstance(rows, list):
                    raise RuntimeError(f"{path}: page {page} response is not a JSON array")
            declared=data.get("total_count") if isinstance(data, dict) else None
            # REQ-018 (A07): the first declared total_count is the contract; a later
            # page declaring a different count hides truncation and is rejected.
            if isinstance(declared,int):
                if expected is None: expected=declared
                elif declared!=expected: raise RuntimeError(f"{path}: page {page} declared total_count={declared} but page 1 declared {expected}")
            for row in rows:
                if not isinstance(row, dict): raise RuntimeError(f"{path}: page {page} contains a non-object record")
                # REQ-018 (A07): every accepted record needs a usable identity so a
                # repeated page can never pass: envelope endpoints (workflow_runs/jobs)
                # must carry 'id'; bare-array records without 'id' (commit lists) fall
                # back to their full record content, so identical repeats still fail.
                identity=row.get("id")
                if identity is None:
                    if field is not None: raise RuntimeError(f"{path}: page {page} contains a record without required 'id'")
                    identity="content:"+json.dumps(row,sort_keys=True,ensure_ascii=False)
                    if identity in seen: raise RuntimeError(f"{path}: duplicate record without id across pages")
                elif identity in seen: raise RuntimeError(f"{path}: duplicate record id={identity} across pages")
                seen.add(identity)
            if len(rows)<100 and expected is not None and len(out)+len(rows)!=expected:
                raise RuntimeError(f"{path}: pagination incomplete: total_count={expected}, received {len(out)+len(rows)}")
            out.extend(rows)
            if len(rows)<100 or (limit and len(out)>=limit): return out[:limit] if limit else out
            page += 1


def _write_json(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value, ensure_ascii=False, indent=2), encoding="utf-8")


def collect_attempt_jobs(api, row, attempt):
    return api.pages(f"/actions/runs/{row['id']}/attempts/{attempt}/jobs", "jobs")


def augment_focus_jobs(runs, as_of):
    """Fetch public header fragments for the three requested NPU matrix jobs."""
    links={}
    run_by_id={int(r["id"]):r for r in runs}
    for run_id,row in run_by_id.items():
        page=EVIDENCE/"run-pages"/f"{run_id}.html"
        if not page.exists(): continue
        for job in extract_focus_job_links(page.read_text(encoding="utf-8")):
            links[job["id"]]=job
    def fetch(job):
        cache=EVIDENCE/"job-headers"/f"{job['id']}.html"
        if cache.exists(): source=cache.read_text(encoding="utf-8")
        else:
            url=f"https://github.com/{REPO}/runs/{job['id']}/header"
            request=urllib.request.Request(url,headers={"User-Agent":"Mozilla/5.0 triton-gate-e2e","X-Requested-With":"XMLHttpRequest"})
            with urllib.request.urlopen(request,timeout=45) as response: source=response.read().decode("utf-8","replace")
            cache.parent.mkdir(parents=True,exist_ok=True);cache.write_text(source,encoding="utf-8")
        run=run_by_id.get(job["run_id"],{})
        return {**job,**parse_job_header(source,as_of)}
    by_run=defaultdict(list)
    with ThreadPoolExecutor(max_workers=16) as pool:
        futures={pool.submit(fetch,job):job for job in links.values()}
        for index,future in enumerate(as_completed(futures),1):
            try:
                job=future.result();by_run[job["run_id"]].append(job)
            except Exception as exc:
                job=futures[future];by_run[job["run_id"]].append({**job,"status":"unknown","wait_seconds":None,"run_seconds":None,"error":str(exc)})
            if index%50==0: print(f"focus jobs {index}/{len(links)}",flush=True)
    for run in runs: run["focus_jobs"]=sorted(by_run.get(int(run["id"]),[]),key=lambda j:j["key"])
    return runs


def augment_base_branches(runs, fetch_missing=False, api=None):
    """Attach each PR's merge target branch, preferring API evidence and cached PR pages."""
    by_pr={}
    for row in runs:
        for pr in row.get("pull_requests") or []:
            ref=(pr.get("base") or {}).get("ref")
            if ref and row.get("pr"): by_pr[row["pr"]]=ref
    prs={row.get("pr") for row in runs if row.get("pr")}
    def resolve(pr):
        if api is not None:
            try:
                payload,_=api.get(f"/pulls/{pr}")
                return pr,extract_pr_base_ref(payload)
            except Exception:
                # Missing branch metadata must not abort the full dashboard refresh.
                return pr,None
        cache=EVIDENCE/"pr-pages"/f"{pr}.html"
        if cache.exists(): source=cache.read_text(encoding="utf-8")
        elif fetch_missing:
            request=urllib.request.Request(f"https://github.com/{REPO}/pull/{pr}",headers={"User-Agent":"Mozilla/5.0 triton-gate-e2e"})
            try:
                with urllib.request.urlopen(request,timeout=45) as response: source=response.read().decode("utf-8","replace")
            except urllib.error.HTTPError as exc:
                if exc.code in (403,429): return pr,None
                raise
            cache.parent.mkdir(parents=True,exist_ok=True);cache.write_text(source,encoding="utf-8")
        else: return pr,None
        return pr,parse_pr_base_html(source)
    unresolved=[pr for pr in prs if pr not in by_pr]
    with ThreadPoolExecutor(max_workers=8) as pool:
        for pr,ref in pool.map(resolve,unresolved):
            if ref: by_pr[pr]=ref
    for row in runs: row["base_branch"]=by_pr.get(row.get("pr"),row.get("base_branch"))
    return runs


def _load_previous_unresolved(evidence):
    """Load runs a previous round left unresolved, if any persisted (ADR-004)."""
    runs_file = evidence / "enriched-runs.json"
    if not runs_file.exists():
        runs_file = evidence / "previous-unresolved.json"
    if not runs_file.exists():
        return []
    try:
        previous = json.loads(runs_file.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError):
        return []
    if not isinstance(previous, list):
        return []
    return [dict(r) for r in previous
            if (r.get("pr_evidence") or {}).get("method") == "unresolved"]


def recover_previous_identities(evidence, resolver):
    """Append-only cross-version identity recovery (ADR-004).

    Re-attempt association for runs a previous round left unresolved and append
    each migration record (previous unknown state + newly recovered method) to
    ``identity-migrations.json``. Prior records are preserved — nothing is
    overwritten or dropped.
    """
    from .pr_identity import recover_identities
    previous = _load_previous_unresolved(evidence)
    if not previous:
        return []
    records = recover_identities(previous, resolver)
    if not records:
        return []
    migrations_file = evidence / "identity-migrations.json"
    migrations = []
    if migrations_file.exists():
        try:
            migrations = json.loads(migrations_file.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError):
            migrations = []
    if not isinstance(migrations, list):
        migrations = []
    for record in records:
        record["recovered_at"] = iso(datetime.now(UTC))
        migrations.append(record)
    _write_json(migrations_file, migrations)
    return records


def build_coverage_ledger(runs, payload, window_end):
    """Bind this round's raw runs to a per-identity coverage ledger (ADR-004).

    Every unique ``(run_id, attempt)`` identity is classified as ``public``
    (present in the published payload), ``out_of_window`` (excluded because its
    batch start falls before the display window) or ``other`` (documented
    exclusion). The ledger carries a SHA-256 fingerprint of the raw identities
    so a later round cannot silently re-derive an old balance. Unavailable
    historical gaps (e.g. the frozen 887/885 replay) are never substituted here.
    """
    from .coverage_ledger import build_ledger
    from .run_e2e import measurement, stamp
    public = {(w["id"], int(w.get("attempt") or 1))
              for b in payload.get("batches", []) for w in b.get("workflows", [])}
    out_of_window = {}
    lower, upper = stamp(payload.get("window_start")), stamp(window_end)
    for row in runs:
        ident = (row.get("id"), int(row.get("run_attempt") or 1))
        if ident in public:
            continue
        started = stamp(measurement(row, window_end)["start_at"])
        if started and lower and started < lower:
            out_of_window[ident] = "attempt start falls before the display window"
        elif started and upper and started > upper:
            out_of_window[ident] = "attempt start falls after the display window"
    ledger = build_ledger(runs, public=public, out_of_window=out_of_window)
    fingerprint = hashlib.sha256(
        json.dumps(sorted((r.get("id"), int(r.get("run_attempt") or 1)) for r in runs),
                   sort_keys=True).encode("utf-8")
    ).hexdigest()
    ledger["raw_fingerprint"] = fingerprint
    return ledger


def refresh_inflight(api, rows, window_start, cutoff):
    """Refresh runs that were still in flight when discovery finished.

    Discovery is a point-in-time listing. A run that finished while jobs were
    being fetched would otherwise keep a stale in-flight status and a duration
    measured to the end of collection instead of its real completion. Only
    rows whose attempt identity is unchanged are refreshed: a rerun started
    after the cutoff (or after discovery) belongs to a later observation and
    must not rewrite the retained attempt. Request failures propagate so an
    unverifiable status can never be published as a measured duration.
    """
    lower = dt(window_start)
    cutoff = dt(cutoff)
    target = []
    for row in rows:
        if row.get("status") == "completed":
            continue
        start = dt(row.get("run_started_at") if int(row.get("run_attempt") or 1) > 1 else row.get("created_at"))
        if not start or (lower and start < lower) or (cutoff and start > cutoff):
            continue
        target.append(row)
    if not target:
        return rows

    def refresh(row):
        metadata, _ = api.get(f"/actions/runs/{row['id']}")
        if int(metadata.get("run_attempt") or 1) != int(row.get("run_attempt") or 1):
            return row, None
        return row, metadata

    results = ordered_reads(refresh, target, REST_WORKERS)
    refreshed = 0
    for row, metadata in results:
        if metadata is None:
            continue
        for key in ("status", "conclusion", "run_started_at", "updated_at"):
            row[key] = metadata.get(key)
        if row.get("status") == "completed":
            attempt = int(row.get("run_attempt") or 1)
            jobs = collect_attempt_jobs(api, row, attempt)
            _write_json(EVIDENCE / "jobs" / f"{row['id']}-{attempt}.json", jobs)
            row.update(jobs=jobs, jobs_complete=True, focus_jobs=focus_from_jobs(jobs))
        refreshed += 1
    if refreshed:
        print(f"refreshed {refreshed} in-flight runs before building the payload", flush=True)
    return rows


def collect(hours=72, as_of=None):
    from .rest_cache import RestCache
    root = os.environ.get("TRITON_REST_CACHE")
    cache = RestCache(root) if root and as_of is None else None
    with closing(HTTPSGetSession("api.github.com", timeout=45)) as session:
        payload = _collect(GitHub(session=session, cache=cache), hours, as_of)
    if cache is not None:
        cache.commit()
    return payload


def _collect(api, hours, as_of):
    end=dt(as_of) if as_of else datetime.now(UTC).replace(microsecond=0); start=end-timedelta(hours=hours)
    fetch_end=end
    EVIDENCE.mkdir(parents=True, exist_ok=True)
    # Partition the retained creation history below source query caps. The
    # rerun lookback is explicit: enumerating every historical attempt cost
    # 3745 candidates and exhausted the hourly token quota (2026-11-13), so a
    # bounded boundary is published instead of an unaffordable completeness.
    from .discovery import full_history_runs
    fetch_start=None
    from .history import restore
    mode = os.environ.get("TRITON_HISTORY_MODE") if as_of is None and hours == 72 else None
    baseline = restore(end) if mode in ("daily", "refresh") else None
    runs=full_history_runs(api,start,end,rerun_lookback=RERUN_LOOKBACK,parallelism=REST_WORKERS,
                           history=baseline if mode == "refresh" else None)
    incremental = api.discovery_evidence.get("incremental")
    _write_json(EVIDENCE/"discovery-ledger.json",api.discovery_evidence)
    unique={(r["id"], r.get("run_attempt") or 1):r for r in runs}
    runs=list(unique.values())
    _write_json(EVIDENCE/"runs.json", {"collected_at":iso(datetime.now(UTC)),"window_start":iso(start),"fetch_window_start":fetch_start,"window_end":iso(end),"runs":runs})

    # PRs from forks can have empty run.pull_requests and commit/pulls responses.
    from .pr_identity import PRResolver, association_error_kind
    resolver=PRResolver(api,EVIDENCE/"pr-associations")
    # ADR-004: recover identities a previous round left unresolved, appending
    # migration evidence instead of overwriting the previous round's records.
    recover_previous_identities(EVIDENCE, resolver)
    enriched=[]
    association_errors=[]
    # PR matching keeps its ordered, shared cache while independent jobs are fetched.
    with ThreadPoolExecutor(max_workers=REST_WORKERS) as pool:
        job_lookups = []
        for row in runs:
            retained = baseline.lookup(row) if incremental else None
            lookup = (pool.submit(collect_attempt_jobs, api, row, int(row.get("run_attempt") or 1))
                      if retained is None else None)
            job_lookups.append((lookup, retained))
        for index, (r, job_lookup) in enumerate(zip(runs, job_lookups), 1):
            row=dict(r)
            try:
                if r["event"] in ("pull_request", "pull_request_target"):
                    row.update(resolver.resolve(r))
                else:
                    row.update(pr=None, base_branch=r.get("head_branch"))
            except Exception as exc:
                association_errors.append({"run_id":r["id"],"url":r.get("html_url"),"error":str(exc),
                                           "kind":association_error_kind(exc)})
                # REQ-018/REQ-019: an unresolvable PR is never guessed. It is kept as
                # an unresolved batch whose evidence gap is surfaced ("未可靠关联 PR")
                # rather than silently dropped and rather than failing the refresh.
                # A genuinely ambiguous identity keeps every matched candidate so the
                # page can show the real alternatives instead of a bare "unknown".
                candidates=sorted(getattr(exc,"candidates",[]) or [])
                row.update(pr=None,pr_url=None,pr_title=None,base_branch=None,pr_candidates=candidates,
                           pr_evidence={"method":"ambiguous" if candidates else "unresolved","run_id":r["id"],
                                        "candidates":candidates,"error":str(exc)})
            row.update(author=(r.get("actor") or {}).get("login"),branch=r.get("head_branch"),
                       display_title=r.get("display_title"),trigger_at=None,trigger_exact=False)
            attempt=int(r.get("run_attempt") or 1)
            try:
                future, retained = job_lookup
                jobs = future.result() if future is not None else retained
                row.update(jobs=jobs,jobs_complete=True)
                _write_json(EVIDENCE/"jobs"/f"{r['id']}-{attempt}.json",jobs)
            except Exception as exc:
                row.update(jobs=[],jobs_complete=False,jobs_error=str(exc))
            row["focus_jobs"]=focus_from_jobs(row["jobs"])
            enriched.append(row)
            # A rerun's history must reach the aggregator (A04): enumerate every
            # earlier attempt of this run so each identity and its jobs survive.
            for earlier in range(1,attempt):
                try:
                    metadata,_=api.get(f"/actions/runs/{r['id']}/attempts/{earlier}")
                    # Validate lifecycle and identity before accepting job evidence.
                    historical=_historical_attempt_row(row,earlier,[],metadata=metadata)
                    _write_json(EVIDENCE/"attempts"/f"{r['id']}-{earlier}.json",metadata)
                    jobs=collect_attempt_jobs(api, r, earlier)
                    _write_json(EVIDENCE/"jobs"/f"{r['id']}-{earlier}.json",jobs)
                    historical.update(jobs=jobs,focus_jobs=focus_from_jobs(jobs))
                    enriched.append(historical)
                except Exception as exc:
                    failed=_historical_attempt_row(row,earlier,[])
                    failed.update(jobs_complete=False,jobs_error=str(exc))
                    enriched.append(failed)
            if index%50==0: print(f"REST jobs {index}/{len(runs)}",flush=True)
    failed_jobs=[r for r in enriched if not r.get("jobs_complete")]
    if failed_jobs:
        _write_json(EVIDENCE/"collection-errors.json", failed_jobs)
        raise RuntimeError(f"{len(failed_jobs)} workflow job lists could not be collected; refusing to publish incomplete refresh")
    if association_errors:
        # Unresolved PR identities are reported for traceability but are not
        # fatal: their batches publish with the "未可靠关联 PR" evidence gap.
        _write_json(EVIDENCE/"pr-association-errors.json",association_errors)
        source_failures=[error for error in association_errors if error["kind"]=="source_failure"]
        if source_failures:
            raise RuntimeError(f"PR association source requests failed for {len(source_failures)} runs; refusing to publish. See pr-association-errors.json")

    # REST pages are observed over time, not atomically at discovery start.
    # The declared window ends at the creation-discovery cutoff: extending it to
    # the end of observation would claim a window whose last minutes were never
    # enumerated (2026-11-13: 7 runs created at 06:06 were absent from a snapshot
    # that still claimed a 06:09 window end). Observation time is disclosed
    # separately, and live in-flight runs are refreshed so no stale status or
    # over-long "running" duration is published. Historical replay (explicit
    # --as-of) never refreshes: current status cannot describe a past cutoff.
    if as_of is None:
        refresh_inflight(api, enriched, iso(start), iso(end))
    if incremental:
        incremental["reused_attempts"] = len(baseline.reused)
        _write_json(EVIDENCE/"incremental.json", {**incremental, "run_ids": sorted(baseline.reused)})
        print("Triton incremental " + json.dumps(incremental), flush=True)
    elif baseline:
        audit = baseline.reconcile(api, enriched, REST_WORKERS)
        _write_json(EVIDENCE/"reconciliation.json", audit)
        print(f"Triton full reconciliation checked={audit['checked']} changed={len(audit['changed_jobs'])}", flush=True)
    observed=datetime.now(UTC).replace(microsecond=0)
    _write_json(EVIDENCE/"runs.json", {"collected_at":iso(observed),"window_start":iso(start),
                "fetch_window_start":fetch_start,"fetch_window_end":iso(fetch_end),"window_end":iso(end),"runs":runs})
    _write_json(EVIDENCE/"enriched-runs.json", enriched)
    payload = build_payload(enriched, iso(start), iso(end), iso(observed), api.calls,
                            fetch_start=fetch_start, fetch_end=iso(fetch_end))
    payload["discovery"]={"mode":"bounded_rerun_lookback", "discovery_method":"partitioned_created_history", "rerun_lookback_days":RERUN_LOOKBACK.days,
                          "fetch_window_start":iso(start-RERUN_LOOKBACK),"fetch_window_end":iso(fetch_end),
                          "boundary_note":"按仓库全部事件枚举创建时间在 "+iso(start-RERUN_LOOKBACK)+" 至发现截止之间的 run，并逐个枚举历史 attempt；早于该回溯边界创建、但在窗口内重跑的 run 可能未枚举，本快照不宣称全量；已删除或超出源保留期的记录不可恢复；创建发现截至 "+iso(fetch_end)+"；统计窗口按 attempt 起点选择、窗末等于该发现截止，采集完成时间另列，采集期间完成的批次可能晚于窗末；状态为逐页观测，非原子时间快照"}
    payload["discovery"].update({key:api.discovery_evidence[key]
                                 for key in ("enumerated_runs","candidate_runs","excluded_runs")})
    if incremental:
        payload["discovery"]["incremental"] = incremental
        payload["discovery"]["boundary_note"] = (
            f"增量采集，实时枚举自 {incremental['live_start']} 创建的运行，较早的已结束排除记录沿用 "
            f"{incremental['baseline_end']} 的全量基线。复用 {len(baseline.reused)} 份未变任务，"
            "无元数据变化的更正于下次成功全量对账复核。窗口按尝试起点选择，逐页观察，"
            "创建发现截至 " + iso(end) + "。超出回溯期或来源已删除的数据可能缺失。")
    metadata = json.loads((EVIDENCE/"runs.json").read_text(encoding="utf-8"))
    metadata['discovery'] = payload['discovery']
    _write_json(EVIDENCE/"runs.json", metadata)
    # ADR-004: bind a per-identity coverage ledger to this round's raw runs.
    ledger=build_coverage_ledger(enriched, payload, iso(end))
    _write_json(EVIDENCE/"coverage-ledger.json",ledger)
    if not ledger.get("verified"):
        raise RuntimeError("coverage ledger has unaccounted or inconsistent run identities; refusing to publish")
    return payload


def valid_seconds(value):
    """A valid duration is a finite, non-negative raw number; missing, null,
    numeric strings, NaN, infinities and negatives never become an implicit 0."""
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value) and value >= 0


def e2e_qualification(batch):
    """Separate measurable observations from confirmed commit/attempt samples.

    Old snapshots without qualification fields keep their established rules,
    except an explicitly unresolved identity can never establish a PR batch.
    This does not govern NPU measurements or rewrite execution results.
    """
    if "pr" in batch and batch.get("pr") is None:
        return False, ("ambiguous_pr_batch_identity" if batch.get("pr_candidates")
                       else "unresolved_pr_batch_identity")
    if batch.get("is_integration_tests") is False or batch.get("e2e_exclusion_reason") == "outside_integration_tests":
        return False, "outside_integration_tests"
    if batch.get("e2e_sample_eligible") is False:
        return False, batch.get("e2e_exclusion_reason") or "explicit_metric_exclusion"
    if batch.get("status") not in ("success", "failure"):
        return False, "running_observation" if batch.get("status") == "running" else "non_sample_result"
    if not valid_seconds(batch.get("duration_seconds")):
        return False, "invalid_or_missing_duration"
    return True, None


def qualification_manifest(payload):
    """Versioned metadata accompanies, rather than changes, the legacy CSV.

    DQ-02: the published payload, collector and download sidecar must name the
    same metric. The schema version stays 1 for readers; the scope/boundary
    fields are additive and describe the same snapshot as the CSV.
    """
    discovery = payload.get("discovery") or {}
    return {"schema_version": 1,
            "metric": payload.get('e2e_metric') or "integration_tests_workflow_e2e",
            "metric_version": payload.get("e2e_metric_version", 2),
            "collected_at": payload.get("collected_at"),
            "window_start": payload.get("window_start"), "window_end": payload.get("window_end"),
            "discovery_fetch_window_end": discovery.get("fetch_window_end"),
            "boundary_note": discovery.get("boundary_note"),
            "batches": [{"id": b["id"], "pr": b.get("pr"),
                         "workflow_attempts": [{"run_id": w.get("id"), "attempt": w.get("attempt", 1)} for w in b.get("workflows", [])],
                         "e2e_sample_eligible": e2e_qualification(b)[0],
                         "e2e_exclusion_reason": e2e_qualification(b)[1]} for b in payload["batches"]]}


def summary_of(batches, calls=0):
    """Summary statistics count only success/failure batches with valid durations
    (REQ-017); running and cancelled batches keep observed values but never
    join the completed-sample statistics."""
    complete = [b for b in batches if e2e_qualification(b)[0]]
    values = [b["duration_seconds"] for b in complete]
    return {"prs": len({b["pr"] for b in batches if b["pr"]}), "batches": len(batches),
            "valid": len(complete), "median": percentile(values, .5), "p90": percentile(values, .9),
            "approximate": sum(bool(b["approximate"]) for b in batches), "incomplete": sum(bool(b["missing"]) for b in batches),
            "api_calls": calls}


def build_payload(runs, window_start, window_end, collected_at, calls=0, fetch_start=None, fetch_end=None):
    """Assemble the published payload.

    ``window_end`` is the selection cutoff: a batch belongs to the window when
    its own start is not after it. ``collected_at`` is the later observation
    time and is the only reference used for in-flight durations and for
    rejecting a completion timestamp that could not have been observed yet.
    """
    for row in runs:
        if row.get("conclusion") in ("skipped","neutral"): row["jobs_complete"]=True
    from .run_e2e import build_run_batches
    observed = collected_at or window_end
    batches=build_run_batches(runs, observed, window_start, window_end)
    # TS28-002/TS28-007: every workflow carries its own derived timing contract
    # (origin, first-task wait, wall-clock execution span and the reason a value
    # is absent). Rendering never re-derives these from display strings.
    for batch in batches:
        for workflow in batch.get("workflows", []):
            workflow.update(workflow_timing(workflow, observed))
    payload={"repo":REPO,"window_start":window_start,"window_end":window_end,"collected_at":collected_at,
             "e2e_metric_version":2,"e2e_metric":"integration_tests_workflow_e2e",
             "timing_contract":"first_task_wait + execution_span (wall clock, seconds)",
             "batches":batches,"summary":summary_of(batches,calls)}
    # ADR-018: the run-list API filters by run *creation* time, so a run created
    # more than RERUN_LOOKBACK before the window whose current attempt started
    # inside the window is not discovered. Record the boundary explicitly so the
    # snapshot never claims completeness it cannot verify.
    if fetch_start:
        payload["discovery"]={"rerun_lookback_days":RERUN_LOOKBACK.days,
                              "fetch_window_start":fetch_start,
                              "boundary_note":("run 列表按创建时间回溯 "+str(RERUN_LOOKBACK.days)
                                               +" 天，早于该边界的老 run 若新 attempt 发生在窗口内可能未被拉取，本快照不宣称全量")}
        if fetch_end:
            payload["discovery"]["fetch_window_end"]=fetch_end
            payload["discovery"]["boundary_note"]+=("；创建时间发现截至 "+fetch_end+
                "，之后新创建的 run 未纳入；状态为采集期间逐页观测，非原子时间快照")
    return payload


def export_csv(payload):
    path=REPO_ROOT/"web"/"data"/"triton-batches.csv"
    with path.open("w",encoding="utf-8-sig",newline="") as f:
        w=csv.DictWriter(f,fieldnames=CSV_FIELDS);w.writeheader()
        for b in payload["batches"]: w.writerow({k:"; ".join(b[k]) if k=="missing" else b.get(k) for k in CSV_FIELDS})


def write_payload(payload):
    data_dir=REPO_ROOT/"web"/"data"
    data_dir.mkdir(parents=True,exist_ok=True)
    (data_dir/"triton.json").write_text(json.dumps(payload,ensure_ascii=False)+"\n",encoding="utf-8")
    _write_json(data_dir/"triton-qualifications-v1.json", qualification_manifest(payload))
    export_csv(payload); _write_json(EVIDENCE/"dashboard-data.json",payload)


def main():
    p=argparse.ArgumentParser(description="Collect and build the Triton-Ascend 72-hour PR gate dashboard")
    p.add_argument("--hours",type=int,default=72);p.add_argument("--as-of");p.add_argument("--from-evidence",action="store_true")
    p.add_argument("--refresh-focus",action="store_true",help="Fetch requested A3/A5 job timing from saved run pages")
    args=p.parse_args()
    if args.from_evidence:
        meta=json.loads((EVIDENCE/"runs.json").read_text(encoding="utf-8")); runs=json.loads((EVIDENCE/"enriched-runs.json").read_text(encoding="utf-8"))
        runs=augment_base_branches(runs,fetch_missing=False)
        if args.refresh_focus:
            runs=augment_focus_jobs(runs,meta["window_end"]);_write_json(EVIDENCE/"enriched-runs.json",runs)
        payload=build_payload(runs,meta["window_start"],meta["window_end"],meta["collected_at"],
                              fetch_start=meta.get("fetch_window_start"),fetch_end=meta.get("fetch_window_end"))
        if meta.get('discovery'):
            from .discovery import replay_discovery
            ledger=json.loads((EVIDENCE/'discovery-ledger.json').read_text(encoding='utf-8'))
            payload['discovery']=replay_discovery(meta, runs, ledger)
    else: payload=collect(args.hours,args.as_of)
    from .quality import fingerprint, validate, verify_artifacts
    report=validate(runs if args.from_evidence else json.loads((EVIDENCE/"enriched-runs.json").read_text(encoding="utf-8")),payload)
    _write_json(EVIDENCE/"quality-report.json",report)
    if not report["passed"]:
        raise RuntimeError("Data quality gate failed: "+"; ".join(report["errors"][:10]))
    write_payload(payload)
    qualifications=REPO_ROOT/"web"/"data"/"triton-qualifications-v1.json"
    _write_json(REPO_ROOT/"web"/"data"/"triton-manifest.json",{"sha256":fingerprint(payload),"collected_at":payload["collected_at"],
               "qualifications_file":qualifications.name,"qualifications_sha256":hashlib.sha256(qualifications.read_bytes()).hexdigest(),**report})
    problems=verify_artifacts(REPO_ROOT/"web"/"data",EVIDENCE)
    if problems: raise RuntimeError("Artifact consistency gate failed: "+"; ".join(problems[:10]))
    print(f"Generated web/data/triton.json with {len(payload['batches'])} batches")


if __name__=="__main__": main()
