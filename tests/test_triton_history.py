from datetime import datetime, timedelta, timezone
import io
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch
from urllib.error import HTTPError
from zipfile import ZipFile
import hashlib

from triton import dashboard, discovery, history


class DailyHistoryTests(unittest.TestCase):
    def setUp(self):
        self.end = datetime.now(timezone.utc).replace(microsecond=0)
        self.base = self.end - timedelta(hours=3)
        self.row = self.run_row(1, 2)
        self.cold = self.run_row(2, 45 * 24)
        self.job = dict(id=42, run_id=1, run_attempt=1, name="test", status="completed",
                        created_at=self.row["created_at"], started_at=self.row["created_at"],
                        completed_at=self.row["updated_at"], conclusion="success")

    def run_row(self, run_id, age):
        created = self.base - timedelta(hours=age)
        return dict(id=run_id, run_attempt=1, status="completed", conclusion="success",
                    event="push", name="CI", path=".github/workflows/ci.yml", workflow_id=1,
                    head_sha="a" * 40, head_branch="main", created_at=dashboard.iso(created),
                    run_started_at=dashboard.iso(created), updated_at=dashboard.iso(created + timedelta(minutes=2)),
                    html_url=f"https://github.com/example/actions/runs/{run_id}")

    def snapshot(self, *, job=None, row=None, ledger_changes=None):
        row = row or self.row
        mock = Mock()
        with patch.object(discovery, "interval_runs", return_value=[row, self.cold]):
            discovery.full_history_runs(mock, self.base-timedelta(hours=72), self.base, timedelta(days=90))
        ledger = mock.discovery_evidence
        ledger.update(ledger_changes or {})
        meta = dict(runs=[row], window_end=dashboard.iso(self.base),
                    window_start=dashboard.iso(self.base-timedelta(hours=72)), discovery=ledger)
        buf = io.BytesIO()
        with ZipFile(buf, "w") as z:
            for name, body in (("runs", meta), ("discovery-ledger", ledger), ("jobs/1-1", [job or self.job])):
                z.writestr(name + ".json", json.dumps(body))
        return buf.getvalue()

    def baseline(self, **kwargs):
        with ZipFile(io.BytesIO(self.snapshot(**kwargs))) as z:
            return history.History(66, z, self.end)

    def test_successful_daily_only_and_immutable_digest(self):
        raw = self.snapshot()
        run = dict(id=66, path=".github/workflows/pages.yml", head_branch="main",
                   conclusion="success", run_attempt=2, repository={"full_name": "example/board"})
        artifact = dict(id=333, name="triton-collection-66-2", expired=False,
                        size_in_bytes=len(raw), digest="sha256:" + hashlib.sha256(raw).hexdigest())

        def read(r=run, a=artifact, body=raw):
            replies = [json.dumps({"workflow_runs": [r]}), json.dumps({"artifacts": [a]}), body]
            with patch.dict(os.environ, GITHUB_REPOSITORY="example/board", TRITON_HISTORY_TOKEN="read-only"), \
                    patch("subprocess.check_output", side_effect=replies) as get:
                result = history.restore(self.end)
                self.assertEqual(get.call_args.kwargs["env"]["GH_TOKEN"], "read-only")
                return result

        self.assertEqual(read().rid, 66)
        for r in (dict(run, head_branch="dev"), dict(run, path="delta.yml"), dict(run, conclusion="failure"),
                  dict(run, repository={"full_name": "wrong/source"})):
            self.assertIsNone(read(r))
        for a in (dict(artifact, expired=True), dict(artifact, digest="incorrect"),
                  dict(artifact, size_in_bytes=100_000_000), dict(artifact, name="triton-collection-66-1")):
            self.assertIsNone(read(a=a))
        self.assertIsNone(read(body=b"bad"))

    def test_live_window_and_retained_exclusions_reproduce_full_ledger(self):
        anchor = self.baseline()
        api = Mock()
        start = self.end - timedelta(hours=72)
        rerun = dict(self.run_row(3, 29 * 24), run_attempt=2, run_started_at=self.row["created_at"])
        with patch.object(discovery, "interval_runs", return_value=[self.row, rerun]) as query:
            actual = discovery.full_history_runs(api, start, self.end, timedelta(days=90), history=anchor)
        self.assertEqual(query.call_args.args[1], start - timedelta(days=35))
        self.assertEqual(actual, [self.row, rerun])
        delta = api.discovery_evidence
        self.assertEqual(delta["incremental"]["retained_exclusions"], 1)
        with patch.object(discovery, "interval_runs", return_value=[self.cold, self.row, rerun]):
            expected = discovery.full_history_runs(api, start, self.end, timedelta(days=90))
        self.assertEqual(actual, expected)
        self.assertEqual(delta["entries"], api.discovery_evidence["entries"])
        self.assertIsNone(anchor.lookup(rerun))

    def test_old_unsettled_or_overdue_history_falls_back_to_full(self):
        start = self.end - timedelta(hours=72)
        for change in (dict(status="waiting"), dict(run_started_at=dashboard.iso(start))):
            anchor = self.baseline()
            anchor.entries[-1].update(change)
            self.assertIsNone(anchor.cold_rows(start-timedelta(days=90), start, self.end))
        self.assertIsNone(self.baseline().cold_rows(start-timedelta(days=90), start, self.base+timedelta(hours=25)))
        for change in ({"incremental": {"daily_run": 1}}, {"rerun_lookback_days": 34}):
            with self.assertRaises(ValueError):
                self.baseline(ledger_changes=change)

    def test_any_metadata_change_expiry_or_unfinished_job_prevents_reuse(self):
        anchor = self.baseline()
        self.assertEqual(anchor.lookup(self.row), [self.job])
        for change in (dict(status="queued"), dict(run_attempt=2), dict(head_sha="changed"),
                       dict(updated_at=dashboard.iso(self.end)), dict(conclusion="failure"), dict(id=3)):
            self.assertIsNone(anchor.lookup(dict(self.row, **change)))
        for job in (dict(self.job, run_id=3), dict(self.job, status="queued"), dict(self.job, run_attempt=3)):
            self.assertIsNone(self.baseline(job=job).lookup(self.row))
        self.assertFalse(self.baseline(row=self.run_row(1, 65)).reusable)
        self.assertFalse(self.baseline(row=dict(self.row, status="queued")).reusable)

    def test_extended_window_rechecks_reruns_and_reconciles_after_expiry(self):
        row = self.run_row(1, 64)
        job = dict(self.job, created_at=row["created_at"], started_at=row["created_at"],
                   completed_at=row["updated_at"])
        anchor = self.baseline(row=row, job=job)
        self.assertEqual(anchor.lookup(row), [job])
        self.assertIsNone(anchor.lookup(dict(row, run_attempt=2)))
        self.assertIsNone(anchor.lookup(dict(row, updated_at=dashboard.iso(self.end))))
        api = Mock()
        corrected = [dict(job, conclusion="failure")]
        api.pages.return_value = corrected
        audit = anchor.reconcile(api, [], 1)
        api.pages.assert_called_once_with("/actions/runs/1/attempts/1/jobs", "jobs")
        self.assertEqual(audit["changed_jobs"], {"1": corrected})
        self.assertEqual(audit["outside_current_evidence"], [1])

    def test_late_reconciliation_captures_silent_change_or_explicit_deletion(self):
        anchor = self.baseline()
        api = Mock()
        fixed = [dict(self.job, conclusion="failure")]
        api.pages.return_value = fixed
        audit = anchor.reconcile(api, [], 1)
        api.pages.assert_called_once_with("/actions/runs/1/attempts/1/jobs", "jobs")
        self.assertEqual(audit["changed_jobs"], {"1": fixed})
        self.assertEqual(audit["outside_current_evidence"], [1])
        api.pages.side_effect = HTTPError("example", 404, "gone", {}, None)
        self.assertEqual(anchor.reconcile(api, [], 1)["changed_jobs"], {"1": None})
        api.pages.side_effect = HTTPError("example", 503, "retry", {}, None)
        with self.assertRaises(HTTPError):
            anchor.reconcile(api, [], 1)

    def test_two_production_modes_and_unchanged_parent_correction(self):
        anchor = self.baseline()
        corrected = dict(self.job, conclusion="failure")
        for mode in ("refresh", "daily"):
            with TemporaryDirectory() as tmp, patch.dict(os.environ, TRITON_HISTORY_MODE=mode), \
                    patch.object(history, "restore", return_value=anchor), \
                    patch.object(discovery, "interval_runs", return_value=[self.row]), \
                    patch.object(dashboard, "EVIDENCE", Path(tmp)):
                api = dashboard.GitHub()
                api.pages = Mock(return_value=[corrected])
                payload = dashboard._collect(api, 72, None)
                jobs = json.loads((Path(tmp)/"jobs/1-1.json").read_bytes())
                if mode == "refresh":
                    api.pages.assert_not_called()
                    self.assertEqual(jobs, [self.job])
                    self.assertEqual(payload["discovery"]["incremental"]["reused_attempts"], 1)
                    self.assertEqual(json.loads((Path(tmp)/"incremental.json").read_bytes())["run_ids"], [1])
                else:
                    api.pages.assert_called_once()
                    self.assertEqual(jobs, [corrected])
                    audit = json.loads((Path(tmp)/"reconciliation.json").read_bytes())
                    self.assertEqual(audit["changed_jobs"]["1"], [corrected])
                    self.assertNotIn("incremental", payload["discovery"])

    def test_only_own_read_token_and_explicit_workflow_modes(self):
        workflows = Path(__file__).resolve().parents[1] / ".github/workflows"
        for name, mode in (("pages", "daily"), ("triton-refresh", "refresh")):
            text = (workflows / (name + ".yml")).read_text("utf-8")
            self.assertIn("  actions: read", text)
            self.assertNotIn("actions: write", text)
            self.assertIn("TRITON_HISTORY_TOKEN: $" + "{{ github.token }}", text)
            self.assertEqual(text.count("TRITON_HISTORY_MODE:"), 1)
            self.assertIn("TRITON_HISTORY_MODE: " + mode, text)
