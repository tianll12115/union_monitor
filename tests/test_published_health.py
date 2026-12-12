"""Health checks detect overdue data without inventing scheduled successes."""
import unittest
import json
from pathlib import Path
from unittest.mock import patch
from datetime import datetime, timedelta
from scripts.published_health import deadlines, check_freshness, inspect_site


def clock(value):
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


class PublishedFreshnessTests(unittest.TestCase):
    def test_evening_refresh_keeps_ubs_on_its_own_daily_schedule(self):
        now = clock("2026-10-11T23:00:00+08:00")
        due = deadlines(now)
        self.assertEqual(due["triton"], clock("2026-10-11T20:00:00+08:00"))
        self.assertEqual(due["ubs"], clock("2026-10-11T07:30:00+08:00"))
        self.assertEqual(check_freshness({"ubs": "2026-10-11T03:00:00Z",
                                         "triton": "2026-10-11T12:54:59Z"}, now), [])

    def test_ongoing_run_gets_its_actual_timeout_and_delay_allowance(self):
        due = deadlines(clock("2026-10-11T08:30:00+08:00"))
        self.assertEqual(due["ubs"], clock("2026-10-10T07:30:00+08:00"))
        self.assertEqual(due["triton"], clock("2026-10-11T04:00:00+08:00"))

    def test_refresh_slots_use_beijing_time_and_include_publication_grace(self):
        for hour in range(0, 24, 4):
            with self.subTest(hour=hour):
                slot = clock(f"2026-10-11T{hour:02d}:00:00+08:00")
                grace = timedelta(minutes=105)
                self.assertEqual(deadlines(slot + grace)["triton"], slot)
                self.assertEqual(deadlines(slot + grace - timedelta(seconds=1))["triton"],
                                 slot - timedelta(hours=4))

    def test_successful_noon_refresh_is_current_at_1430(self):
        due = deadlines(clock("2026-10-11T14:30:00+08:00"))
        self.assertEqual(due["triton"], clock("2026-10-11T12:00:00+08:00"))

    def test_missed_noon_refresh_reports_project_and_deadline(self):
        errors = check_freshness({"ubs": "2026-10-11T03:00:00Z",
                                  "triton": "2026-10-11T00:30:00Z"},
                                 clock("2026-10-11T14:30:00+08:00"))
        self.assertEqual(len(errors), 1)
        self.assertIn("triton", errors[0])

    def test_missing_naive_or_future_time_never_passes(self):
        now = clock("2026-10-11T14:30:00+08:00")
        for value in (None, "2026-10-11T13:00:00", "not-a-date", "2026-10-12T00:00:00Z"):
            with self.subTest(value=value):
                self.assertTrue(check_freshness({"ubs": "2026-10-11T03:00:00Z",
                                                 "triton": value}, now))


class PublishedHealthTests(unittest.TestCase):
    def test_workflow_targets_its_own_repository_site(self):
        text = (Path(__file__).resolve().parents[1] / '.github/workflows/published-health.yml').read_text('utf-8')
        self.assertIn('https://${{ github.repository_owner }}.github.io/${{ github.event.repository.name }}', text)
        self.assertIn('--site "$DASHBOARD_SITE"', text)

    def inspect(self, status="success", collected_at="2026-10-11T03:00:00Z", problems=None, path="repos/a.json"):
        data = {
            "ubs-manifest.json": {"files": {path: "a" * 64}},
            "triton-manifest.json": {},
            "repositories.json": {"generated_at": "2026-10-11T03:00:00Z", "repositories": [
                {"name": "a", "status": status, "meta": {"collected_at": collected_at, "errors": []}}]},
            "triton.json": {"collected_at": "2026-10-11T12:30:00Z"},
        }
        def fetch(url):
            return json.dumps(data[url.rsplit("/", 1)[-1]]).encode()
        def check(site, triton_manifest, ubs_manifest, *, fetch_resource):
            if not problems:
                for name in ("repositories.json", "triton.json"):
                    fetch_resource(site.rstrip("/") + "/data/" + name)
            return {}, problems or []

        with patch("scripts.published_health.verify_deployment.fetch", side_effect=fetch), patch(
                "scripts.published_health.verify_deployment.check_all", side_effect=check):
            return inspect_site("https://example.test/monitor", clock("2026-10-11T23:00:00+08:00"))

    def test_healthy_check_does_not_invent_source_completeness(self):
        report = self.inspect()
        self.assertTrue(report["success"])
        self.assertEqual(report["scope"], "public integrity and freshness")

    def test_public_fingerprint_error_fails_health(self):
        self.assertFalse(self.inspect(problems=["triton fingerprint mismatch"])["success"])

    def test_index_timestamp_cannot_hide_failed_or_stale_repository(self):
        for kwargs in ({"status": "failed"}, {"collected_at": "2026-10-10T03:00:00Z"}):
            with self.subTest(kwargs=kwargs):
                self.assertFalse(self.inspect(**kwargs)["success"])

    def inspect_actions(self, cutoff, *, triton=None, now="2026-12-08T20:00:00+08:00", **overrides):
        from triton.quality import fingerprint
        from triton.verify_deployment import sha256_bytes
        from validate_bundle import recompute_fingerprint

        window = {"end_at": cutoff} if cutoff is not None else None
        ubs = {"project_id": "ubs", "collector": "gitcode-actions-v1", "errors": [],
               "collected_at": "2026-12-08T10:00:00Z", "window": window,
               "repositories": {"gitcode:openeuler/ubs-engine": {"prs": []}}, **overrides}
        index = {"actions_snapshot": True, "repositories": [
            {"name": "ubs-engine", "repository": "openeuler/ubs-engine", "status": "pending"},
        ]}
        if triton is None:
            triton = {"collected_at": "2026-12-08T10:15:00Z"}

        def as_bytes(data):
            return json.dumps(data).encode("utf-8")

        files = {"repositories.json": as_bytes(index), "ubs-actions.json": as_bytes(ubs)}
        digests = {name: sha256_bytes(content) for name, content in files.items()}
        files.update({
            "ubs-manifest.json": as_bytes({"files": digests, "fingerprint": recompute_fingerprint(digests)}),
            "triton-manifest.json": as_bytes({"sha256": fingerprint(triton)}),
            "triton.json": as_bytes(triton),
        })

        def fetch(url):
            return files[url.rsplit("/", 1)[-1]]

        with patch("scripts.published_health.verify_deployment.fetch", side_effect=fetch) as source:
            report = inspect_site("https://example.test/monitor", clock(now))
        self.assertCountEqual([call.args[0].rsplit("/", 1)[-1] for call in source.call_args_list], files)
        return report

    def test_triton_late_observation_cannot_extend_discovery_past_the_slot(self):
        # Production run 48185981174 started before 08:00 and finished after it.
        triton = {"window_start": "2026-12-05T23:25:01Z", "window_end": "2026-12-08T23:25:01Z",
                  "collected_at": "2026-12-09T00:03:24Z"}
        def inspect(now):
            return self.inspect_actions("2026-12-08T08:21:00Z", triton=triton, now=now)

        self.assertTrue(inspect("2026-12-09T09:44:59+08:00")["success"])
        report = inspect("2026-12-09T09:45:00+08:00")
        self.assertFalse(report["success"])
        self.assertEqual(report["timestamps"]["triton"], triton["window_end"])
        self.assertEqual(report["triton_collected_at"], triton["collected_at"])
        self.assertEqual(report["triton_freshness_basis"], "window_end")
        self.assertIn("overdue planned slot 2026-12-09T08:00:00+08:00", report["problems"][0])
        triton["window_end"] = "2026-12-09T08:00:00+08:00"
        self.assertTrue(inspect("2026-12-09T09:45:00+08:00")["success"])

    def test_triton_inconsistent_clocks_cannot_pass_or_fall_back_to_observation(self):
        base = {"window_start": "2026-12-05T10:00:00Z", "window_end": "2026-12-08T10:00:00Z",
                "collected_at": "2026-12-08T10:15:00Z"}
        for changes in ({"window_end": None}, {"window_end": "2026-12-08T10:00:00"},
                        {"window_end": "2026-12-08T10:15:01Z"}, {"window_start": base["window_end"]},
                        {"collected_at": "2026-12-08T12:05:01Z"}, {"collected_at": "invalid"},
                        {"collected_at": None}, {"collected_at": "2026-12-08T10:15:00"},
                        {"window_end": "2026-12-08T13:00:00Z", "collected_at": "2026-12-08T13:00:01Z"}):
            with self.subTest(changes=changes):
                report = self.inspect_actions("2026-12-08T08:21:00Z", triton={**base, **changes})
                self.assertFalse(report["success"])
                self.assertIn("triton:", report["problems"][0])
        del base["window_end"]
        self.assertFalse(self.inspect_actions("2026-12-08T08:21:00Z", triton=base)["success"])
        for key, value in (("discovery", {}), ("e2e_metric_version", 2)):
            triton = {key: value, "collected_at": base["collected_at"]}
            self.assertFalse(self.inspect_actions("2026-12-08T08:21:00Z", triton=triton)["success"])

    def test_legacy_triton_without_window_labels_the_observation_only_check(self):
        import tempfile
        from scripts.published_health import main

        report = self.inspect_actions("2026-12-08T08:21:00Z")
        self.assertTrue(report["success"])
        self.assertEqual(report["triton_freshness_basis"], "legacy_observation_only")
        self.assertEqual(report["timestamps"]["triton"], report["triton_collected_at"])
        self.assertFalse(self.inspect_actions("2026-12-08T08:21:00Z",
                                              triton={"collected_at": "2026-12-08T03:59:00Z"})["success"])
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp, "health.json")
            with patch("sys.argv", ["published_health", "--output", str(target)]), patch.dict(
                    "os.environ", {"GITHUB_STEP_SUMMARY": ""}), patch(
                    "scripts.published_health.inspect_site", return_value=report), patch("builtins.print") as output:
                self.assertEqual(main(), 0)
            self.assertIn("Only observation time was checked", output.call_args.args[0])
            self.assertEqual(json.loads(target.read_text("utf-8")), report)

    def test_actions_freshness_uses_cutoff_without_legacy_index_metadata(self):
        cutoff = "2026-12-08T08:21:00Z"
        report = self.inspect_actions(cutoff)
        self.assertTrue(report["success"], report["problems"])
        self.assertEqual(report["timestamps"]["ubs"], cutoff)

    def test_republished_actions_cutoff_stays_overdue(self):
        cutoff = "2026-12-06T23:30:00Z"
        report = self.inspect_actions(cutoff)
        self.assertFalse(report["success"])
        self.assertEqual(report["timestamps"]["ubs"], cutoff)
        self.assertEqual(len(report["problems"]), 1)
        self.assertIn("overdue planned slot", report["problems"][0])

    def test_fresh_incomplete_actions_bundle_is_unhealthy(self):
        for overrides in ({"errors": ["collection failed"]}, {"repositories": {}}):
            with self.subTest(overrides=overrides):
                report = self.inspect_actions("2026-12-08T08:21:00Z", **overrides)
                self.assertFalse(report["success"])
                self.assertIn("ubs: incomplete Actions snapshot", report["problems"])

    def test_actions_missing_cutoff_is_invalid(self):
        report = self.inspect_actions(None)
        self.assertFalse(report["success"])
        self.assertEqual(len(report["problems"]), 1)
        self.assertIn("ubs: invalid collection time", report["problems"][0])

    def test_manifest_path_cannot_escape_public_directory(self):
        for path in ("../token", "/absolute", "https://elsewhere.test/data", "a\\b"):
            with self.subTest(path=path), self.assertRaises(ValueError):
                self.inspect(path=path)

    def test_health_workflow_is_read_only_and_runs_after_refresh_grace(self):
        source = (Path(__file__).resolve().parents[1] / ".github/workflows/published-health.yml").read_text()
        for required in ("45 5,9,13,17,21 * * *", "0 3 * * *", "-m scripts.published_health", "contents: read", "always()"):
            self.assertIn(required, source)
        for forbidden in ("secrets.", "pages: write", "id-token: write", "deploy-pages", "triton.dashboard", "collect.py"):
            self.assertNotIn(forbidden, source)


if __name__ == "__main__":
    unittest.main()
