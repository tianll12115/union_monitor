"""Fail-closed GitHub discovery without a creation-age cutoff for reruns."""
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from urllib.parse import quote

from source_workers import ordered_reads


def _interval_pages(api, path):
    """Use actual pages/Link, never equality with an approximate total_count."""
    out, seen, page, required_next = [], set(), 1, False
    while True:
        data, headers = api.get(f"{path}&per_page=100&page={page}")
        if page == 1:
            declared = data.get("total_count") if isinstance(data, dict) else None
            if type(declared) is not int or declared < 0:
                raise RuntimeError(f"{path}: response has no usable total_count")
            if declared >= 1000:
                return None
        rows = data.get("workflow_runs") if isinstance(data, dict) else None
        if not isinstance(rows, list):
            raise RuntimeError(f"{path}: page {page} has no usable workflow_runs array")
        if not rows and (required_next or (page == 1 and declared > 0)):
            raise RuntimeError(f"{path}: empty page contradicts discovery/next-page evidence")
        for row in rows:
            if not isinstance(row, dict) or row.get("id") is None:
                raise RuntimeError(f"{path}: page {page} has a run without identity")
            if row["id"] in seen:
                raise RuntimeError(f"{path}: duplicate run id={row['id']} across pages")
            seen.add(row["id"])
        out.extend(rows)
        if len(out) >= 1000:
            return None  # actual saturation wins over an underestimated count
        link = next((value for key, value in headers.items() if key.lower() == "link"), "")
        required_next = any('rel="next"' in part or "rel='next'" in part for part in link.split(","))
        if not required_next and len(rows) < 100:
            return out
        page += 1


def interval_runs(api, start, end, event=None, *, parallelism=1, split_by_day=False):
    """Query inclusive whole-second partitions without gaps or infinite splits."""
    from .dashboard import iso
    start, end = start.replace(microsecond=0), end.replace(microsecond=0)
    if end < start:
        return []
    created = quote(f"{iso(start)}..{iso(end)}", safe="")
    event_filter = f"event={quote(event, safe='')}&" if event else ""
    path = f"/actions/runs?{event_filter}created={created}"
    rows = _interval_pages(api, path)
    if rows is not None:
        return rows
    seconds = int((end - start).total_seconds())
    if seconds == 0:
        raise RuntimeError(f"{path}: single-second interval reaches GitHub's result cap")
    if split_by_day:
        return _daily_runs(api, start, end, event, parallelism)
    middle = start + timedelta(seconds=seconds // 2)
    right_start = middle + timedelta(seconds=1)
    if parallelism <= 1:
        return interval_runs(api, start, middle, event) + interval_runs(api, right_start, end, event)
    # Only disjoint creation partitions overlap in flight. A partition's pages
    # still advance in order, with the same cap and duplicate checks.
    with ThreadPoolExecutor(max_workers=1) as pool:
        left = pool.submit(interval_runs, api, start, middle, event, parallelism=parallelism // 2)
        right = interval_runs(api, right_start, end, event, parallelism=parallelism - parallelism // 2)
        return left.result() + right


def _day_intervals(start, end):
    """Keep complete UTC days stable while preserving the exact window edges."""
    start = start.astimezone(timezone.utc).replace(microsecond=0)
    end = end.astimezone(timezone.utc).replace(microsecond=0)
    while start <= end:
        midnight = start.replace(hour=0, minute=0, second=0) + timedelta(days=1)
        yield start, min(end, midnight - timedelta(seconds=1))
        start = midnight


def _daily_runs(api, start, end, event, parallelism):
    intervals = list(_day_intervals(start, end))

    def read(bounds):
        return interval_runs(api, *bounds, event)

    return [row for part in ordered_reads(read, intervals, parallelism) for row in part]


def full_history_runs(api, start, end, rerun_lookback=None, *, parallelism=1, history=None):
    """Enumerate retained repository runs, optionally bounded by a rerun lookback.

    A run created inside the window is always discovered because the creation
    query starts at or before the window start. Reruns of much older runs are
    discovered only when their run was created within ``rerun_lookback`` of the
    window start. The unbounded form (``rerun_lookback=None``) enumerates the
    entire retained creation history, but every historical rerun costs a job
    list and an identity lookup; on 2026-11-13 that produced 3745 candidates
    and exhausted the 5000-requests/hour token quota, so the production caller
    passes an explicit lookback and publishes the boundary instead of claiming
    an unaffordable completeness.

    Fixed creation bounds exclude newly born runs during pagination. Approximate
    source counts only guide splitting; actual rows and Link control pagination.
    """
    from .dashboard import dt, iso
    origin = (datetime(2008, 1, 1, tzinfo=timezone.utc) if rerun_lookback is None
              else start - rerun_lookback)
    # GitHub allows reruns for 30 days. Keep 35 days before the display
    # window live, and only reuse older, already terminal exclusions.
    cold = history.cold_rows(origin, start, end) if history else None
    live_start = start - timedelta(days=35) if cold is not None else origin
    rows = interval_runs(api, live_start, end, parallelism=parallelism, split_by_day=rerun_lookback is not None)
    if cold is not None:
        rows = cold + rows
    unique = {}
    identity_fields = ("id", "run_attempt", "event", "created_at", "run_started_at", "updated_at", "head_sha", "workflow_id", "path")
    for row in rows:
        if not isinstance(row.get("event"), str) or not row["event"].strip():
            raise RuntimeError(f"run {row.get('id')}: missing discovery event")
        if type(row.get("run_attempt")) is not int or row["run_attempt"] < 1:
            raise RuntimeError(f"run {row.get('id')}: invalid run_attempt")
        previous = unique.get(row["id"])
        if previous is not None and any(previous.get(key) != row.get(key) for key in identity_fields):
            raise RuntimeError(f"run {row['id']}: conflicting identity across discovery partitions")
        unique[row["id"]] = row
    candidates, entries = [], []
    for row in unique.values():
        created = dt(row.get("created_at"))
        if created is None:
            raise RuntimeError(f"run {row.get('id')}: discovery requires created_at")
        attempt = int(row.get("run_attempt") or 1)
        latest = dt(row.get("run_started_at")) or created
        if created > end:
            candidate, reason = False, "created_after_discovery_cutoff"
        elif start <= created <= end or start <= latest <= end:
            # The current attempt (or the first-attempt creation) starts inside
            # the window. Enumerating every historical rerun instead was the
            # 2026-11-13 quota failure: a rerun whose latest attempt started
            # before the window can never have an earlier attempt inside it,
            # because attempts are chronological.
            candidate = True
            reason = "attempt_in_window" if attempt > 1 else "first_attempt_in_window"
        elif created < start and latest > end:
            # A recorded attempt span crosses the window (source clock skew or
            # an observation newer than the cutoff). An intermediate attempt may
            # still start inside it, so the run must be enumerated rather than
            # silently excluded.
            candidate, reason = True, "attempt_span_crosses_window"
        elif attempt > 1:
            candidate, reason = False, "rerun_started_before_display_window"
        else:
            candidate, reason = False, "first_attempt_before_display_window"
        entry = {key: row.get(key) for key in ("id", "run_attempt", "event", "created_at", "run_started_at", "updated_at", "status")}
        entry.update(run_attempt=attempt, candidate=candidate, reason=reason)
        entries.append(entry)
        if candidate:
            candidates.append(row)
    api.discovery_evidence = {"schema_version": 1, "method": "partitioned_created_history",
                              "creation_floor": iso(origin), "creation_cutoff": end.isoformat(),
                              "rerun_lookback_days": rerun_lookback.days if rerun_lookback else None,
                              "enumerated_runs": len(entries), "candidate_runs": len(candidates),
                              "excluded_runs": len(entries) - len(candidates), "entries": entries,
                              "boundary": ("Only source-retained records; paginated observations are not an atomic snapshot."
                                           + ("" if rerun_lookback is None else
                                              f" Reruns of runs created earlier than {iso(origin)} may be missed."))}
    if cold is not None:
        api.discovery_evidence["incremental"] = {
            "daily_run": history.rid, "baseline_end": iso(history.cutoff),
            "live_start": iso(live_start), "retained_exclusions": len(cold),
            "live_observations": len(entries) - len(cold),
        }
    return candidates


def replay_discovery(meta, runs, ledger):
    """Offline replay must retain and reconcile its original discovery proof."""
    disclosure = meta['discovery']
    if not isinstance(ledger, dict) or not isinstance(ledger.get('entries'), list):
        raise ValueError('discovery ledger missing or invalid')
    entries = ledger['entries']
    identities = [(e.get('id'), e.get('run_attempt')) for e in entries]
    if len(set(identities)) != len(entries) or any(type(e.get('candidate')) is not bool or not e.get('reason') for e in entries):
        raise ValueError('discovery ledger identities/classifications invalid')
    candidates = {ident for ident, entry in zip(identities, entries) if entry['candidate']}
    source = {(r.get('id'), int(r.get('run_attempt') or 1)) for r in runs}
    if not candidates <= source:
        raise ValueError('discovery candidates missing from retained source')
    counts = dict(enumerated_runs=len(entries), candidate_runs=len(candidates), excluded_runs=len(entries)-len(candidates))
    if any(ledger.get(key) != value or disclosure.get(key) != value for key, value in counts.items()):
        raise ValueError('discovery counts contradict retained identities')
    return dict(disclosure)
