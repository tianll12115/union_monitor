import unittest

from monitor.adapters.gitcode_actions import normalize_run


class RunOutcomeTests(unittest.TestCase):
    def test_pr_1876_current_success_and_unassociated_cancellation_keep_platform_outcomes(self):
        # Retain only public fields needed from the #232 and #227 run details.
        head_sha = "e2090dae55b1f1dade71c5a97bc30e0686799573"
        pr = {"number": 1876, "head": {"sha": head_sha}}
        common = {"file_path": ".gitcode/workflows/PR-pipeline_check.yml", "event": "MR",
                  "pull_request_id": "1876", "attempt": 1}
        passed = dict(common, workflow_run_id="acd765b5bb514c8490a6ca71d00c1c02", run_number=232,
                      head_sha=head_sha, status="COMPLETED",
                      start_time=1796701143000, end_time=1796702870000)
        cancelled = dict(common, workflow_run_id="65f5feb3ce4345b39ac2f319cd17ece0", run_number=227,
                         head_sha="d8e35e733482a6144ff4a76a2b17352653521fc9", status="CANCELED",
                         start_time=1796645727000, end_time=1796694236000)
        cutoff = 1796702870000

        latest = normalize_run(passed, pr, [], cutoff)
        self.assertEqual(latest.get("outcome"), "passed")
        self.assertEqual(latest["end_ms"] - latest["start_ms"], 1727000)
        self.assertEqual((latest["status"], latest["feedback_ms"]), ("passed", 1796702870000))

        initial = normalize_run(cancelled, pr, [], cutoff)
        self.assertEqual(initial.get("outcome"), "cancelled")
        self.assertEqual(initial["end_ms"] - initial["start_ms"], 48509000)
        self.assertEqual((initial["status"], initial["feedback_ms"]), ("unassociated", None))

    def test_unassociated_run_outcome_requires_terminal_evidence_and_required_jobs(self):
        raw = {"workflow_run_id": "historical", "file_path": "gate", "event": "MR",
               "pull_request_id": "42", "head_sha": "a" * 40,
               "start_time": 1000, "end_time": 2000}
        pr = {"number": 42, "head": {"sha": "b" * 40}}
        build = {"id": "build", "identifier": "build", "start_time": 1100, "end_time": 1800}

        for raw_status, cutoff, job_status, expected in (
            ("COMPLETED", 2500, "COMPLETED", "passed"),
            ("COMPLETED", 2500, "FAILED", "failed"),
            ("COMPLETED", 2500, "IGNORED", "unverified"),
            ("FAILED", 2500, "FAILED", "failed"),
            ("SKIPPED", 2500, "IGNORED", "skipped"),
            ("COMPLETED", 1999, "COMPLETED", "pending"),
        ):
            with self.subTest(raw_status=raw_status, cutoff=cutoff, job_status=job_status):
                detail = dict(raw, status=raw_status, stages=[{"jobs": [dict(build, status=job_status)]}])
                run = normalize_run(detail, pr, [], cutoff, required_jobs=("build",))
                self.assertEqual(run.get("outcome"), expected)
                self.assertEqual((run["status"], run["feedback_ms"]), ("unassociated", None))

    def test_conflicting_pr_number_cannot_yield_a_passed_outcome(self):
        raw = {"workflow_run_id": "wrong-pr", "file_path": "gate", "event": "MR",
               "pull_request_id": "43", "head_sha": "a" * 40, "status": "COMPLETED",
               "start_time": 1000, "end_time": 2000}
        pr = {"number": 42, "head": {"sha": "a" * 40}}

        run = normalize_run(raw, pr, [], 2500)

        self.assertEqual(run.get("outcome"), "unassociated")
        self.assertEqual((run["status"], run["feedback_ms"]), ("unassociated", None))
