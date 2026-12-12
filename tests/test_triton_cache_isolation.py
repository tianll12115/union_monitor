import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock

from scripts.stage_triton_cache import stage_cache
from triton.dashboard import recover_previous_identities


class TritonEvidenceIsolationTests(unittest.TestCase):
    def test_cache_miss_leaves_a_clean_runner_alone(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            stage_cache(root)
            self.assertEqual(list(root.iterdir()), [])

    def test_old_jobs_and_errors_never_join_current_evidence_but_recovery_survives(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            evidence = root / "evidence" / "triton"
            saved = evidence.with_name("triton-previous")
            (evidence / "jobs").mkdir(parents=True)
            (evidence / "jobs/1-1.json").write_text("[]", "utf-8")
            (evidence / "collection-errors.json").write_text("[{}]", "utf-8")
            previous = [{"id": 1, "pr_evidence": {"method": "resolved"}},
                        {"id": 2, "pr_evidence": {"method": "unresolved", "error": "not matched"}}]
            (evidence / "enriched-runs.json").write_text(json.dumps(previous), "utf-8")
            (evidence / "identity-migrations.json").write_text('[{"run_id": 17}]', "utf-8")
            stage_cache(root)
            self.assertEqual({f.name for f in evidence.iterdir()},
                             {"previous-unresolved.json", "identity-migrations.json"})
            self.assertEqual(json.loads((saved / "enriched-runs.json").read_bytes()), previous)
            self.assertTrue((saved / "jobs/1-1.json").exists())
            self.assertTrue((saved / "collection-errors.json").exists())
            self.assertEqual(json.loads((evidence / "previous-unresolved.json").read_bytes()), previous[1:])
            resolver = Mock()
            resolver.resolve.return_value = {"pr": 32, "pr_evidence": {"method": "confirmed"}}
            recover_previous_identities(evidence, resolver)
            resolver.resolve.assert_called_once()
            self.assertEqual(resolver.resolve.call_args.args[0]["id"], 2)
            records = json.loads((evidence / "identity-migrations.json").read_bytes())
            self.assertEqual([r["run_id"] for r in records], [17, 2])
            self.assertEqual(records[1]["previous"]["error"], "not matched")
            self.assertEqual(json.loads((saved / "identity-migrations.json").read_bytes()), [{"run_id": 17}])
            with self.assertRaisesRegex(ValueError, "safely isolate"):
                stage_cache(root)

    def test_damaged_cache_is_preserved_and_is_never_treated_as_a_current_collection(self):
        for name in ("identity-migrations.json", "enriched-runs.json"):
            with self.subTest(name=name), TemporaryDirectory() as directory:
                root = Path(directory)
                data = root / "evidence/triton"
                data.mkdir(parents=True)
                (data / name).write_bytes(b"{}")
                with self.assertRaisesRegex(ValueError, "recovery records"):
                    stage_cache(root)
                self.assertEqual((data.with_name("triton-previous") / name).read_bytes(), b"{}")
                self.assertFalse((data / name).exists())

    def test_only_daily_build_stages_immediately_after_collection_cache_restore(self):
        workflows = Path(__file__).resolve().parents[1] / ".github/workflows"
        pages = (workflows / "pages.yml").read_text("utf-8")
        marker = "python -B -m scripts.stage_triton_cache"
        self.assertLess(pages.index("Restore collection cache"), pages.index(marker))
        self.assertLess(pages.index(marker), pages.index("monitor.publish_ubs_actions"))
        self.assertIn("path: evidence/triton/", pages)
        self.assertIn("if: always()", pages)
        self.assertNotIn(marker, (workflows / "triton-refresh.yml").read_text("utf-8"))
