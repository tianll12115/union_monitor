import unittest

from monitor.adapters.gitcode_actions import summarize


class FeedbackTests(unittest.TestCase):
    def test_first_failure_survives_successful_retry(self):
        runs = [
            dict(id="first", sha="a", workflow="gate", status="failed", feedback_ms=400),
            dict(id="retry", sha="a", workflow="gate", status="passed", feedback_ms=900),
        ]
        self.assertEqual(summarize(100, runs, ["gate"]), {
            "feedback_ms": 300, "feedback_status": "failed", "feedback_run_id": "first",
            "pass_ms": 800, "rerun": True,
        })

    def test_different_versions_cannot_collectively_pass(self):
        runs = [
            dict(id="one", sha="a", workflow="lint", status="passed", feedback_ms=300),
            dict(id="two", sha="b", workflow="build", status="passed", feedback_ms=400),
        ]
        self.assertIsNone(summarize(100, runs, ["lint", "build"])["feedback_ms"])
        runs.append(dict(id="three", sha="b", workflow="lint", status="passed", feedback_ms=500))
        self.assertEqual(summarize(100, runs, ["lint", "build"])["pass_ms"], 400)

    def test_cancelled_attempt_and_results_before_submission_are_excluded(self):
        runs = [
            dict(id="one", sha="a", workflow="gate", status="cancelled", feedback_ms=300),
            dict(id="two", sha="a", workflow="gate", status="passed", feedback_ms=50),
        ]
        self.assertIsNone(summarize(100, runs, ["gate"])["feedback_status"])


class RunTests(unittest.TestCase):
    def test_verified_failure_uses_earliest_failed_job_and_preserves_missing_queue(self):
        from monitor.adapters.gitcode_actions import normalize_run
        raw = {
            "workflow_run_id": "run", "file_path": "gate", "event": "MR",
            "pull_request_id": "42", "head_sha": "a" * 40, "status": "FAILED",
            "start_time": 1000, "end_time": 1900, "attempt": 2,
            "stages": [{"jobs": [
                {"id": "build", "identifier": "build", "name": "Build_x86-64", "status": "FAILED",
                 "apply_time": 1100, "start_time": 1200, "end_time": 1500},
                {"id": "test", "identifier": "test", "status": "IGNORED",
                 "apply_time": None, "start_time": None, "end_time": 1600},
            ]}],
        }
        run = normalize_run(raw, {"number": 42, "head": {"sha": "a" * 40}}, [], 2000)
        self.assertEqual((run["status"], run["feedback_ms"], run["attempt"]), ("failed", 1500, 2))
        self.assertEqual(run["jobs"][0]["queue_ms"], 100)
        self.assertEqual(run["jobs"][0]["display_name"], "Build_x86-64")
        self.assertEqual((run["jobs"][0]["start_ms"], run["jobs"][0]["end_ms"]), (1200, 1500))
        self.assertIsNone(run["jobs"][1]["queue_ms"])

    def test_unlinked_revision_and_after_cutoff_do_not_become_feedback(self):
        from monitor.adapters.gitcode_actions import normalize_run
        raw = {"workflow_run_id": "run", "file_path": "gate", "event": "Note",
               "pull_request_id": "42", "head_sha": "b" * 40, "status": "COMPLETED",
               "start_time": 1000, "end_time": 2000}
        pr = {"number": 42, "head": {"sha": "a" * 40}}
        self.assertEqual(normalize_run(raw, pr, [], 1500)["status"], "unassociated")
        run = normalize_run(raw, pr, [{"sha": "b" * 40, "time_ms": 900}], 1500)
        self.assertEqual(run["status"], "pending")
        self.assertIsNone(run["feedback_ms"])

class CollectionTests(unittest.TestCase):
    def test_paginated_actions_detects_a_missing_page(self):
        from monitor.adapters.gitcode_actions import action_pages
        class Client:
            def get(self, url, mutable):
                return {"total_count": 2, "workflow_runs": [
                    {"workflow_run_id": "repeated"}
                ]}

        with self.assertRaisesRegex(ValueError, "pagination"):
            list(action_pages(Client(), "https://example.test/runs"))

    def test_paginated_actions_accepts_an_empty_repository(self):
        from monitor.adapters.gitcode_actions import action_pages
        class Client:
            def get(self, url, mutable):
                return {"total_count": 0, "workflow_runs": []}

        self.assertEqual(list(action_pages(Client(), "https://example.test/runs")), [])

    def test_paginated_actions_requires_a_stable_nonnegative_total(self):
        from unittest.mock import Mock
        from monitor.adapters.gitcode_actions import action_pages

        client = Mock()
        rows = [{"workflow_run_id": number} for number in range(3)]
        client.get.side_effect = [
            {"total_count": 2, "workflow_runs": rows[:1]},
            {"total_count": 3, "workflow_runs": rows[1:]},
        ]
        with self.assertRaisesRegex(ValueError, "changing total_count"):
            list(action_pages(client, "https://example.test/runs"))
        client.get.side_effect = None
        for invalid in (False, -1, "0"):
            with self.subTest(total=invalid):
                client.get.return_value = {"total_count": invalid, "workflow_runs": []}
                with self.assertRaisesRegex(ValueError, "invalid"):
                    list(action_pages(client, "https://example.test/runs"))
        client.get.return_value = {"total_count": 0, "workflow_runs": {}}
        with self.assertRaisesRegex(ValueError, "no usable workflow_runs array"):
            list(action_pages(client, "https://example.test/runs"))

    def test_repository_scope_includes_pr_without_a_run(self):
        from monitor.adapters.gitcode_actions import collect_repository
        pr = {"number": 7, "created_at": "2026-12-01T00:00:00Z",
              "base": {"ref": "br_UnifiedBus"}, "title": "Change", "state": "open"}

        class Client:
            def pages(self, path, params=None):
                return [pr]

            def get(self, url, mutable):
                return {"total_count": 0, "workflow_runs": []}

        snapshot = collect_repository(
            Client(), "openeuler/ubs-engine",
            {"effective_at": "2026-11-27T00:00:00Z",
             "target_branches": ["br_*"], "workflow_paths": ["gate"]},
            "2026-11-01T00:00:00Z", "2026-12-03T00:00:00Z",
        )
        self.assertEqual(snapshot["meta"]["expected_prs"], 1)
        self.assertEqual(snapshot["prs"][0]["base_branch"], "br_UnifiedBus")
        self.assertIsNone(snapshot["prs"][0]["feedback"]["feedback_ms"])

    def test_mr_and_note_are_joined_but_push_is_excluded(self):
        from monitor.adapters.gitcode_actions import collect_repository
        sha = "a" * 40
        created = 1796083200000
        pr = {"number": 7, "created_at": "2026-12-01T00:00:00Z",
              "base": {"ref": "master"}, "head": {"sha": sha},
              "title": "Change", "state": "open"}
        common = {"pull_request_id": "7", "head_sha": sha, "file_path": "gate",
                  "start_time": created + 1000, "end_time": created + 300000}
        failure = dict(common, workflow_run_id="mr", event="MR", status="FAILED")
        retry = dict(common, workflow_run_id="note", event="Note", status="COMPLETED",
                     end_time=created + 1800000)
        push = dict(common, workflow_run_id="push", event="Push", status="COMPLETED",
                    end_time=created + 5000)

        class Client:
            def pages(self, path, params=None):
                return [] if path.endswith("operate_logs") else [pr, dict(pr, number=8)]

            def get(self, url, mutable):
                if "/pulls/" in url:
                    return pr
                if "?" in url:
                    return {"total_count": 3, "workflow_runs": [failure, retry, push]}
                return {"mr": failure, "note": retry}[url.rsplit("/", 1)[1]]

        snapshot = collect_repository(
            Client(), "openeuler/ubs-engine",
            {"effective_at": "2026-11-27T00:00:00Z",
             "target_branches": ["master"], "workflow_paths": ["gate"]},
            "2026-11-01T00:00:00Z", "2026-12-03T00:00:00Z",
        )
        first, without_run = snapshot["prs"]
        self.assertEqual(first["feedback"], {
            "feedback_ms": 300000, "feedback_status": "failed", "feedback_run_id": "mr",
            "pass_ms": 1800000, "rerun": True,
        })
        self.assertEqual([run["event"] for run in first["runs"]], ["MR", "Note"])
        self.assertEqual(without_run["runs"], [])

    def test_parallel_pr_reads_keep_snapshot_and_request_counts_identical(self):
        from collections import Counter
        from threading import Barrier, Event, Lock
        from monitor.adapters.gitcode_actions import collect_repository

        date = "2026-12-01T00:00:00Z"
        sha = "a" * 40
        pulls = {n: dict(number=n, created_at=date, base={"ref": "master"},
                         head={"sha": sha}, title=f"PR {n}", state="open") for n in range(1, 7)}
        runs = {str(n): dict(workflow_run_id=str(n), pull_request_id=str(n), head_sha=sha,
                             file_path="gate", event="MR", status="COMPLETED",
                             start_time=1796083201000, end_time=1796083202000) for n in range(1, 6)}

        class Client:
            def __init__(self, barrier=None):
                self.barrier = barrier
                self.calls = Counter()
                self.lock = Lock()
                self.refilled = Event()

            def pages(self, path, params=None):
                self.calls[path] += 1
                return list(reversed(pulls.values()))

            def get(self, url, mutable):
                with self.lock:
                    self.calls[url] += 1
                if "?" in url:
                    return {"total_count": len(runs), "workflow_runs": list(runs.values())}
                _, number = url.rsplit("/", 1)
                if "/pulls/" in url:
                    if self.barrier is not None:
                        if int(number) <= 4:
                            self.barrier.wait(timeout=5)
                        if number == "1" and not self.refilled.wait(timeout=5):
                            raise TimeoutError("fifth PR did not start while the first PR was pending")
                        if number == "5":
                            self.refilled.set()
                    return pulls[int(number)]
                return runs[number]

        config = {"effective_at": "2026-11-27T00:00:00Z",
                  "target_branches": ["master"], "workflow_paths": ["gate"]}
        options = ("openeuler/ubs-engine", config, "2026-11-01T00:00:00Z", "2026-12-03T00:00:00Z")
        serial = Client()
        parallel = Client(Barrier(4))
        snapshot = collect_repository(parallel, *options, workers=4)
        self.assertEqual(snapshot, collect_repository(serial, *options))
        self.assertEqual(parallel.calls, serial.calls)
        self.assertEqual([pr["number"] for pr in snapshot["prs"]], list(range(1, 7)))

    def test_worker_failure_stops_new_reads_and_keeps_original_error(self):
        from concurrent.futures import as_completed
        from threading import Barrier, Event, Lock
        from unittest.mock import patch

        from source_workers import ordered_reads

        started = []
        lock = Lock()
        ready = Barrier(4)
        release = Event()
        failure = ValueError("Actions list/detail mismatch")

        def read(index):
            with lock:
                started.append(index)
            ready.wait(timeout=5)
            if index == 0:
                raise failure
            if not release.wait(timeout=5):
                raise TimeoutError("did not observe a peer failure")
            return index

        def observe_failure(futures):
            for future in as_completed(futures):
                release.set()
                yield future

        with patch("source_workers.as_completed", observe_failure):
            with self.assertRaises(ValueError) as caught:
                ordered_reads(read, list(range(9)), workers=4)
        self.assertIs(caught.exception, failure)
        self.assertEqual(sorted(started), [0, 1, 2, 3])

    def test_all_catalog_ubs_repositories_have_candidate_gate_config(self):
        import json
        from pathlib import Path
        root = Path(__file__).resolve().parents[1]
        catalog = json.loads((root / "catalog.json").read_text(encoding="utf-8"))
        config = json.loads((root / "ubs_actions_gates.json").read_text(encoding="utf-8"))
        ubs = next(project for project in catalog["projects"] if project["project_id"] == "ubs")
        self.assertEqual(set(config), {repo["repository_id"].split(":", 1)[1]
                                       for repo in ubs["repositories"]})
        engine = next(repo for repo in ubs["repositories"]
                      if repo["repository_id"] == "gitcode:openeuler/ubs-engine")
        self.assertIn("br_UnifiedBus", engine["target_branches"])
        self.assertEqual(len(config["openeuler/ham"]["workflow_paths"]), 2)

    def test_partial_job_rerun_is_counted_even_when_only_latest_attempt_is_visible(self):
        result = summarize(100, [
            dict(id="one", sha="a", workflow="gate", status="passed",
                 feedback_ms=200, attempt=2),
        ], ["gate"])
        self.assertTrue(result["rerun"])

    def test_summary_distinguishes_unobserved_and_terminal_prs(self):
        from monitor.adapters.gitcode_actions import community_stats
        data = [
            {"feedback": {"feedback_ms": 100, "feedback_status": "failed", "pass_ms": 500, "rerun": True}},
            {"feedback": {"feedback_ms": 300, "feedback_status": "passed", "pass_ms": 300, "rerun": False}},
            {"feedback": {"feedback_ms": None, "feedback_status": None, "pass_ms": None, "rerun": False}},
        ]
        summary = community_stats(data)
        self.assertEqual(summary["feedback"], {"count": 2, "p50_ms": 200, "p90_ms": 280})
        self.assertEqual(summary["first_pass"]["p50_ms"], 400)
        self.assertEqual(summary["without_feedback"], 1)
        self.assertEqual(summary["first_feedback_pass_rate"], 0.5)
        self.assertEqual(summary["coverage"], 2 / 3)
        self.assertIsNone(community_stats([])["coverage"])

    def test_project_adapter_writes_artifact_and_rejects_incomplete_repository(self):
        import json
        from pathlib import Path
        from tempfile import TemporaryDirectory
        from monitor.adapters.gitcode_actions import collect
        from monitor.context import RunContext

        context = RunContext(run_id="test", code_sha="abc", cutoff_at="2026-12-03T00:00:00Z")
        project = {
            "project_id": "ubs", "collector": "gitcode-actions-v1",
            "window": {"time_basis": "pr_created_at", "hours": 720},
            "repositories": [{"repository_id": "gitcode:openeuler/ubs-engine"}],
        }

        def runner(repository, project, context):
            return {"meta": {
                "repository": "openeuler/ubs-engine",
                "profile": "ubs-actions-first-feedback-v1",
                "expected_prs": 0, "collected_prs": 0,
                "start_ms": 1793664000000, "end_ms": 1796256000000,
                "collected_at": "2026-12-03T00:01:00Z",
            }, "prs": []}

        with TemporaryDirectory() as work:
            result = collect(project, context, work, runner=runner)
            self.assertEqual(result["validation_status"], "passed")
            snapshot = json.loads((Path(work) / "ubs" / "snapshot.json").read_text("utf-8"))
            self.assertEqual(snapshot["repositories"]["gitcode:openeuler/ubs-engine"]["prs"], [])

            def incomplete(*args):
                snapshot = runner(*args)
                snapshot["meta"]["expected_prs"] = 1
                return snapshot

            result = collect(project, context, work, runner=incomplete)
            self.assertEqual(result["collection_status"], "failed")

    def test_latest_mutated_attempt_does_not_prove_first_feedback(self):
        result = summarize(100, [
            dict(id="one", sha="a", workflow="gate", status="passed",
                 feedback_ms=200, attempt=2),
        ], ["gate"])
        self.assertIsNone(result["feedback_ms"])
        self.assertEqual(result["pass_ms"], 100)

    def test_default_adapter_uses_bounded_workers_and_propagates_collection_failure(self):
        from tempfile import TemporaryDirectory
        from unittest.mock import patch
        from monitor.adapters.gitcode_actions import collect
        from monitor.context import RunContext

        context = RunContext(run_id="test", code_sha="abc", cutoff_at="2026-12-03T00:00:00Z")
        project = {
            "project_id": "ubs", "collector": "gitcode-actions-v1",
            "window": {"time_basis": "pr_created_at", "hours": 720},
            "repositories": [{"repository_id": "gitcode:openeuler/ubs-engine",
                              "target_branches": ["master"]}],
        }
        snapshot = {"meta": {
            "repository": "openeuler/ubs-engine", "profile": "ubs-actions-first-feedback-v1",
            "expected_prs": 0, "collected_prs": 0, "start_ms": 1793664000000,
            "end_ms": 1796256000000,
        }, "prs": []}
        with TemporaryDirectory() as work, patch(
            "monitor.adapters.gitcode_actions.collect_repository", return_value=snapshot,
        ) as read:
            result = collect(project, context, work, now=lambda: "2026-12-03T00:01:00Z")
            self.assertEqual(result["collection_status"], "success")
            self.assertEqual(read.call_args.kwargs["workers"], 8)
            self.assertEqual(read.call_args.args[0].gitcode_session.interval, 0.1)
            self.assertEqual(result["collected_at"], "2026-12-03T00:01:00Z")
            read.side_effect = ValueError("Actions list/detail mismatch")
            result = collect(project, context, work)
            self.assertEqual(result["collection_status"], "failed")
            self.assertIn("Actions list/detail mismatch", result["error"])

    def test_publisher_uses_actual_start_for_every_workflow_trigger(self):
        from contextlib import redirect_stdout
        from datetime import datetime, timezone
        from io import StringIO
        from unittest.mock import patch
        from monitor import publish_ubs_actions as publisher

        actual_start = datetime(2026, 12, 8, 8, 21, 0, 789123, tzinfo=timezone.utc)
        for event in ("schedule", "push", "workflow_dispatch"):
            with self.subTest(event=event), patch.dict(publisher.os.environ, {"GITHUB_EVENT_NAME": event}):
                with patch.object(publisher, "datetime") as clock, redirect_stdout(StringIO()):
                    clock.now.return_value = actual_start
                    with patch.object(publisher, "refresh", return_value={}) as refresh:
                        publisher.main()
                    self.assertEqual(refresh.call_args.args[2], "2026-12-08T08:21:00Z")
                    clock.now.assert_called_once_with(timezone.utc)

    def test_failed_refresh_preserves_previous_snapshot(self):
        from pathlib import Path
        from tempfile import TemporaryDirectory
        from monitor.publish_ubs_actions import refresh

        with TemporaryDirectory() as temp:
            root = Path(temp)
            path = root / "web" / "data" / "ubs-actions.json"
            path.parent.mkdir(parents=True)
            path.write_text("previous", encoding="utf-8")
            project = {"project_id": "ubs", "repositories": []}

            def failure(*args):
                return {"collection_status": "failed", "error": "incomplete"}

            with self.assertRaisesRegex(RuntimeError, "incomplete"):
                refresh(root, project, "2026-12-06T23:30:00Z", failure)

            self.assertEqual(path.read_text(encoding="utf-8"), "previous")

    def test_actions_bearer_is_sent_only_to_gitcode_api(self):
        from unittest.mock import patch
        from pathlib import Path
        from tempfile import TemporaryDirectory
        from collect import Client

        with TemporaryDirectory() as temp, patch('collect.urllib.request.urlopen') as request:
            response = request.return_value.__enter__.return_value
            response.read.return_value = b'{}'
            response.headers = {'Content-Type': 'application/json'}
            client = Client(Path(temp), gitcode_token='test-token')
            client.get('https://api.gitcode.com/api/v8/repos/openeuler/test/actions/runs')
            self.assertEqual(request.call_args.args[0].get_header('Authorization'), 'Bearer test-token')
            client.get('https://ci.openeuler.openatom.cn/job/test/api/json')
            self.assertIsNone(request.call_args.args[0].get_header('Authorization'))

    def test_successful_refresh_preserves_historical_index_and_publishes_pointer(self):
        import json
        from pathlib import Path
        from tempfile import TemporaryDirectory
        from monitor.publish_ubs_actions import refresh

        identity = "gitcode:openeuler/ubs-engine"
        project = {
            "project_id": "ubs", "repositories": [{"repository_id": identity}],
            "window": {"time_basis": "pr_created_at", "hours": 720},
        }

        def success(config, context, work):
            self.assertEqual(config["collector"], "gitcode-actions-v1")
            output = Path(work) / "ubs" / "snapshot.json"
            output.parent.mkdir()
            feedback = {"feedback_ms": 2000, "feedback_status": "passed", "feedback_run_id": "7",
                        "pass_ms": 2000, "rerun": False}
            run = {"id": "7", "status": "passed", "outcome": "passed", "number": 7,
                   "start_ms": 1796083201000, "end_ms": 1796083202000, "jobs": [{"name": "build"}]}
            pr = {"repository": "openeuler/ubs-engine", "number": 1, "base_branch": "master",
                  "state": "open", "created_ms": 1796083200000, "merged_ms": None,
                  "feedback": feedback, "runs": [run]}
            meta = {"repository": pr["repository"], "expected_prs": 1, "collected_prs": 1}
            snapshot = {
                "schema_version": 3, "project_id": "ubs", "collector": config["collector"],
                "collected_at": "2026-12-06T23:30:10Z", "window": context.window_for(config), "errors": [],
                "repositories": {identity: {"meta": meta, "prs": [pr]}},
            }
            output.write_text(json.dumps(snapshot), encoding="utf-8")
            return {"collection_status": "success", "validation_status": "passed"}

        with TemporaryDirectory() as temp:
            root = Path(temp)
            cutoff = "2026-12-06T23:30:00Z"
            refresh(root, project, cutoff, success)
            web = root / "web" / "data"
            index = web / "repositories.json"
            mirror = root / "data" / "repositories.json"
            mirror.parent.mkdir()
            mirror.write_text('{}', encoding="utf-8")
            payload = json.loads(index.read_text("utf-8"))
            payload["repositories"][0]["snapshot"] = "repos/ubs-engine.json"
            index.write_text(json.dumps(payload), encoding="utf-8")
            refresh(root, project, cutoff, success)
            self.assertEqual(index.read_bytes(), mirror.read_bytes())
            payload = json.loads(index.read_text("utf-8"))
            self.assertTrue(payload["actions_snapshot"])
            self.assertEqual(payload["repositories"][0]["snapshot"], "repos/ubs-engine.json")
            full = json.loads((web / "ubs-actions.json").read_text("utf-8"))
            overview = payload["actions_overview"]
            self.assertEqual(overview["snapshot_id"], full["snapshot_id"])
            self.assertEqual(overview["window"], full["window"])
            brief_pr = overview["repositories"][identity]["prs"][0]
            full_pr = full["repositories"][identity]["prs"][0]
            self.assertEqual(brief_pr["feedback"], full_pr["feedback"])
            self.assertEqual(brief_pr["runs"], [dict(full_pr["runs"][0], jobs=[])])
            self.assertEqual(full_pr["runs"][0]["jobs"], [{"name": "build"}])

    def test_revision_evidence_matches_historic_push_and_pr_virtual_merge(self):
        from monitor.adapters.gitcode_actions import revision_evidence
        historic = '1234567' + 'a' * 33
        ambiguous_a = 'abcdef1' + 'a' * 33
        ambiguous_b = 'abcdef1' + 'b' * 33
        virtual = 'f' * 40
        date = '2026-12-01T00:10:00Z'
        pr = {"number": 7, "created_at": "2026-12-01T00:00:00Z"}
        logs = [
            dict(id=1, action='commit', created_at=date, content='added 1 commit<ul><li>1234567 - push</li></ul>'),
            dict(id=2, action='commit', created_at=date, content='added 1 commit<ul><li>abcdef1 - push</li></ul>'),
            dict(id=3, action='commit', created_at=date, content=
                 f'update merge request[project id: 4, iid: 7, commit_id: {virtual}] virtual merging success'),
            dict(id=4, action='commit', created_at=date, content=
                 f'update merge request[project id: 4, iid: 8, commit_id: {"e" * 40}] virtual merging success'),
        ]
        parsed = revision_evidence(pr, logs, {historic, ambiguous_a, ambiguous_b}, 1796084000000)
        self.assertEqual({entry['sha'] for entry in parsed}, {historic, virtual})

    def test_revision_prefix_lookup_keeps_full_shas_and_excludes_unproven_events(self):
        from monitor.adapters.gitcode_actions import revision_evidence

        date = "2026-12-01T00:10:00Z"
        pr = {"number": 7, "created_at": "2026-12-01T00:00:00Z"}
        unique = "1234567" + "a" * 33
        unlisted_full = "b" * 40
        conflict = "e" * 40
        logs = [dict(id=i, action="commit", created_at=date,
                     content=f"added 1 commit<ul><li>{sha} - push</li></ul>")
                for i, sha in enumerate(("1234567", "fffffff", unlisted_full, conflict))]
        logs += [dict(logs[0], created_at=None), dict(logs[0], created_at="2026-12-02T00:00:00Z")]
        candidates = [unique, unique, conflict + "c"]
        self.assertEqual(revision_evidence(pr, logs, candidates, 1796084000000), [
            {"sha": unique, "time_ms": 1796083800000},
            {"sha": unlisted_full, "time_ms": 1796083800000},
        ])

    def test_workflow_complete_without_all_required_checks_has_no_pass(self):
        from monitor.adapters.gitcode_actions import normalize_run
        sha = "c" * 40
        entry = {"workflow_run_id": "run", "pull_request_id": "42", "head_sha": sha,
                 "file_path": "gate", "event": "MR", "status": "COMPLETED",
                 "start_time": 1000, "end_time": 2000, "stages": [{"jobs": [
                     {"id": "check", "identifier": "check", "status": "COMPLETED",
                      "start_time": 1100, "end_time": 1500},
                 ]}]}
        pr = {"number": 42, "head": {"sha": sha}}
        incomplete = normalize_run(entry, pr, [], 2500, required_jobs=["check", "validation"])
        self.assertEqual(incomplete["status"], "unverified")
        self.assertIsNone(incomplete["feedback_ms"])
        self.assertEqual(normalize_run(entry, pr, [], 2500, required_jobs=["check"])["status"], "passed")

    def test_note_run_can_report_base_sha_instead_of_its_pr_version(self):
        from monitor.adapters.gitcode_actions import normalize_run
        base_sha, merge_sha = "b" * 40, "e" * 40
        raw = {"workflow_run_id": "note", "file_path": "gate", "event": "Note",
               "pull_request_id": "42", "head_sha": base_sha, "status": "COMPLETED",
               "start_time": 10000, "end_time": 20000, "stages": [{"jobs": [
                   {"id": "comment", "identifier": "associate_pr_comment", "status": "COMPLETED",
                    "start_time": 11000, "end_time": 12000},
               ]}]}
        pr = {"number": 42, "head": {"sha": "a" * 40}, "base": {"sha": base_sha}}
        evidence = [{"sha": merge_sha, "time_ms": 8000, "source": "virtual_merge"}]
        result = normalize_run(raw, pr, evidence, 21000)
        self.assertEqual(result["sha"], merge_sha)
        self.assertEqual(result["reported_sha"], base_sha)
        self.assertEqual(result["status"], "passed")
        self.assertTrue(summarize(1000, [result], ["gate"])["rerun"])
        self.assertEqual(normalize_run(raw, pr, evidence * 2, 21000)["status"], "unassociated")
        self.assertEqual(normalize_run(raw, pr, [], 21000)["status"], "unassociated")


class GroupedPRObservationTests(unittest.TestCase):
    repository = "openeuler/ubs-engine"
    pulls = f"/api/v5/repos/{repository}/pulls"
    actions = f"/api/v8/repos/{repository}/actions/runs"
    start = "2026-11-01T00:00:00Z"
    cutoff = "2026-12-03T00:00:00Z"
    config = {"effective_at": "2026-11-27T00:00:00Z", "target_branches": ["master", "br_*"],
              "workflow_paths": ["gate"]}

    def setUp(self):
        date = "2026-12-01T00:00:00Z"
        self.first = [
            dict(number=number, created_at=date, title=f"PR {number}", state=state,
                 base={"ref": "master", "sha": "b" * 40}, head={"sha": "a" * 40},
                 user={"login": "contributor"},
                 merged_at=date if state == "merged" else None,
                 closed_at=date if state in {"closed", "merged"} else None)
            for number, state in enumerate(("open", "closed", "merged", "open", "open"), 1)
        ]
        self.runs = [
            dict(workflow_run_id=f"run-{number}", pull_request_id=str(number),
                 head_sha="a" * 40, file_path="gate", event="MR", status="COMPLETED",
                 start_time=1796083210000, end_time=1796083220000)
            for number in range(1, 5)
        ]

    def collect(self, refreshed, *, first=None, details=None, logs=None, workers=1, read_run=None):
        import json
        from io import BytesIO
        from pathlib import Path
        from tempfile import TemporaryDirectory
        from unittest.mock import patch
        from urllib.parse import parse_qs, urlsplit

        from collect import Client
        from monitor.adapters.gitcode_actions import collect_repository

        first = self.first if first is None else first
        details = {pr["number"]: pr for pr in self.first} if details is None else details
        runs = {row["workflow_run_id"]: row for row in self.runs}
        self.requests = []

        def source(request, timeout):
            url = urlsplit(request.full_url)
            filters = parse_qs(url.query)
            self.requests.append((url.path, filters))
            if url.path == self.pulls:
                grouped = filters.get("direction") == ["asc"]
                self.assertEqual(filters["created_after"], [self.start])
                self.assertEqual(filters["created_before"], [self.cutoff])
                self.assertEqual(filters["state"], ["all"])
                payload = refreshed if grouped else first
                if isinstance(payload, Exception):
                    raise payload
                if isinstance(payload, list):
                    page = int(filters["page"][0])
                    payload = payload[(page - 1) * 100:page * 100]
            elif url.path == self.actions:
                payload = {"total_count": len(runs), "workflow_runs": self.runs}
            elif url.path.startswith(self.actions + "/"):
                payload = runs[url.path.rsplit("/", 1)[1]]
                if read_run:
                    payload = read_run(payload)
            elif url.path.endswith("/operate_logs"):
                payload = logs or []
            else:
                payload = details[int(url.path.rsplit("/", 1)[1])]
            response = BytesIO(json.dumps(payload).encode("utf-8"))
            response.headers = {"Content-Type": "application/json"}
            return response

        with TemporaryDirectory() as directory, patch("collect.urllib.request.urlopen", source), patch("collect.time.sleep"):
            return collect_repository(Client(Path(directory), refresh=True), self.repository, self.config,
                                      self.start, self.cutoff, workers=workers)

    def test_many_runs_for_one_pr_share_workers_and_preserve_detail_order(self):
        from collections import Counter
        from threading import Barrier, Event
        from unittest.mock import patch
        from source_workers import ordered_reads

        # Interleave another PR in the source and retain the PR with no runs.
        rows = [dict(self.runs[0], workflow_run_id=f"item-{n}") for n in range(12)]
        rows[0].update(event="Note", attempt=2, head_sha="b" * 40, stages=[{"jobs": [
            {"id": "comment", "identifier": "associate_pr_comment", "status": "COMPLETED",
             "start_time": 1796083211000, "end_time": 1796083212000},
        ]}])
        self.runs = [rows[0], self.runs[1], *rows[1:]]
        logs = [dict(action="commit", created_at="2026-12-01T00:00:05Z", content=(
            f"update merge request[project id: 4, iid: 1, commit_id: {'c' * 40}] virtual merging success"
        ))]
        expected = self.collect(self.first, logs=logs)
        requests = Counter(map(str, self.requests))
        ready = Barrier(8, timeout=5)
        refilled = Event()

        def read_run(row):
            if row in rows[:8]:
                ready.wait()
                if row == rows[0] and not refilled.wait(timeout=5):
                    raise TimeoutError("ninth run did not start while the first was in flight")
            if row == rows[8]:
                refilled.set()
            return row

        with patch("monitor.adapters.gitcode_actions.ordered_reads", wraps=ordered_reads) as reads:
            actual = self.collect(self.first, logs=logs, workers=16, read_run=read_run)
        self.assertEqual([call.args[2] for call in reads.call_args_list], [8, 8])
        self.assertEqual(Counter(map(str, self.requests)), requests)
        self.assertEqual(actual, expected)
        self.assertEqual([run["id"] for run in actual["prs"][0]["runs"]],
                         [row["workflow_run_id"] for row in rows])
        self.assertEqual(actual["prs"][0]["runs"][0]["sha"], "c" * 40)
        self.assertEqual(actual["prs"][1]["runs"][0]["id"], "run-2")
        self.assertEqual(actual["prs"][2]["runs"], [])

    def test_invalid_pr_prevents_all_run_detail_requests(self):
        refreshed = [*self.first[:3], dict(self.first[3], base={"ref": "master"}), self.first[4]]
        details = {4: dict(self.first[3], base={"ref": "br_changed"})}
        with self.assertRaisesRegex(ValueError, "PR #4 changed identity or base"):
            self.collect(refreshed, details=details, workers=4)
        self.assertFalse(any(path.startswith(self.actions + "/") for path, _ in self.requests))

    def test_mismatched_run_detail_stops_dispatch_within_one_pr(self):
        from concurrent.futures import as_completed
        from threading import Barrier, Event
        from unittest.mock import patch

        self.runs = [dict(row, pull_request_id="1") for row in self.runs]
        ready = Barrier(2, timeout=5)
        failed = Event()

        def read_run(row):
            ready.wait()
            if row["workflow_run_id"] == "run-1":
                return dict(row, head_sha="c" * 40)
            if not failed.wait(timeout=5):
                raise TimeoutError("first run did not fail")
            return row

        def observe_failure(futures):
            for future in as_completed(futures):
                failed.set()
                yield future

        with patch("source_workers.as_completed", observe_failure), self.assertRaisesRegex(
            ValueError, "Actions list/detail mismatch for run-1: head_sha",
        ):
            self.collect([], first=self.first[:1], workers=2, read_run=read_run)
        self.assertCountEqual([path for path, _ in self.requests if path.startswith(self.actions + "/")],
                              [self.actions + "/run-1", self.actions + "/run-2"])

    def test_grouped_matches_detail_snapshot_and_reduces_real_client_requests(self):
        incomplete_list = [dict(pr, base={"ref": "master"}) for pr in self.first]
        baseline = self.collect(self.first, first=incomplete_list)
        individual_requests = [path for path, _ in self.requests if path.startswith(self.pulls + "/")]
        self.assertEqual(len(individual_requests), 4)
        count = len(self.requests)
        actual = self.collect(list(reversed(self.first)))
        self.assertEqual(actual, baseline)
        self.assertEqual(actual["meta"]["expected_prs"], 5)
        self.assertEqual(actual["prs"][-1]["runs"], [])
        self.assertEqual(len(self.requests), count - 3)
        self.assertEqual([filters.get("direction") for path, filters in self.requests if path == self.pulls],
                         [None, ["asc"]])
        self.assertFalse(any(path.startswith(self.pulls + "/") for path, _ in self.requests))

    def test_missing_projection_falls_back_only_for_affected_pr(self):
        refreshed = [dict(self.first[0], base={"ref": "master"}), *self.first[1:]]
        snapshot = self.collect(refreshed)
        self.assertEqual(snapshot["prs"][0]["head_sha"], self.first[0]["head"]["sha"])
        self.assertEqual([path for path, _ in self.requests if path.startswith(self.pulls + "/")],
                         [self.pulls + "/1"])
        details = {1: dict(self.first[0], base={"ref": "br_changed"})}
        with self.assertRaisesRegex(ValueError, "changed identity or base"):
            self.collect(refreshed, details=details)

    def test_single_related_pr_skips_redundant_grouped_read(self):
        self.runs = self.runs[:1]
        self.collect([])
        requests = [path for path, _ in self.requests]
        self.assertEqual(requests.count(self.pulls), 1)
        self.assertIn(self.pulls + "/1", requests)

    def test_both_directions_read_the_full_cohort_at_exact_page_size(self):
        cohort = self.first + [dict(self.first[0], number=number) for number in range(6, 101)]
        snapshot = self.collect(list(reversed(cohort)), first=cohort)
        self.assertEqual([pr["number"] for pr in snapshot["prs"]], list(range(1, 101)))
        self.assertEqual([(filters.get("direction"), filters["page"])
                          for path, filters in self.requests if path == self.pulls],
                         [(None, ["1"]), (None, ["2"]), (["asc"], ["1"]), (["asc"], ["2"])])

    def test_grouped_observation_uses_updated_head_and_base_sha_for_note(self):
        listed = self.first[0]
        current = dict(listed, title="Refreshed title", head={"sha": "c" * 40},
                       base={"ref": "master", "sha": "d" * 40})
        merged_revision = "e" * 40
        self.runs[0].update(event="Note", head_sha="d" * 40, stages=[{"jobs": [
            {"id": "comment", "identifier": "associate_pr_comment", "status": "COMPLETED",
             "start_time": 1796083211000, "end_time": 1796083212000},
        ]}])
        log = dict(action="commit", created_at="2026-12-01T00:00:05Z", content=(
            f"update merge request[project id: 4, iid: 1, commit_id: {merged_revision}] virtual merging success"
        ))
        snapshot = self.collect([current, *self.first[1:]], logs=[log])
        pr = snapshot["prs"][0]
        self.assertEqual((pr["title"], pr["head_sha"]), ("Refreshed title", "c" * 40))
        self.assertEqual(pr["runs"][0]["sha"], merged_revision)
        self.assertEqual(pr["feedback"]["feedback_status"], "passed")
        self.assertIn((self.pulls + "/1/operate_logs", {"page": ["1"], "per_page": ["100"]}), self.requests)

    def test_changed_duplicate_missing_or_invalid_identity_rejects_collection(self):
        original, *others = self.first
        for refreshed, message in (
            (others, "cohort changed"),
            ([dict(original, number=9), *others], "cohort changed"),
            ([dict(original, base={"ref": "br_other"}), *others], "changed identity or base"),
            ([dict(original, created_at="2026-12-02T00:00:00Z"), *others], "changed identity or base"),
            ([original, original, *others], "repeated"),
            ([dict(original, number=True), *others], "invalid repository PR number"),
        ):
            with self.subTest(message=message), self.assertRaisesRegex(ValueError, message):
                self.collect(refreshed)
            self.assertFalse(any(path.startswith(self.actions + "/") for path, _ in self.requests))

    def test_grouped_list_source_errors_do_not_reuse_earlier_pr_data(self):
        from io import BytesIO
        from urllib.error import HTTPError

        with self.assertRaisesRegex(ValueError, "API 返回非列表"):
            self.collect({"unexpected": []})
        error = HTTPError("https://api.gitcode.com" + self.pulls, 403, "Forbidden", {}, BytesIO())
        self.addCleanup(error.close)
        with self.assertRaises(HTTPError) as raised:
            self.collect(error)
        self.assertIs(raised.exception, error)
