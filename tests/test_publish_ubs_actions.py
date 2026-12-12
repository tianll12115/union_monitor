import hashlib
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from monitor.publish_ubs_actions import actions_shard_paths, refresh


def candidate(repositories):
    return {
        "project_id": "ubs", "collector": "gitcode-actions-v1", "errors": [],
        "collected_at": "2026-12-11T17:00:00Z",
        "window": {"start_at": "2026-11-11T16:00:00Z", "end_at": "2026-12-11T16:00:00Z"},
        "repositories": {
            f"gitcode:{slug}": {"meta": {"repository": slug}, "prs": [{
                "repository": slug, "number": 1, "feedback": {"feedback_ms": 1400},
                "runs": [{"id": "run-1", "status": "passed", "jobs": [{"id": "job-1"}]}],
            }]}
            for slug in repositories
        },
    }


def fake_collect(payload):
    def collect(_project, _context, out):
        path = Path(out) / "ubs" / "snapshot.json"
        path.parent.mkdir()
        path.write_bytes(payload)
        return {"collection_status": "success", "validation_status": "passed"}
    return collect


class PublishActionsShardsTests(unittest.TestCase):
    def test_published_shards_match_their_full_repository_and_generation(self):
        repos = ("openeuler/ubs-engine", "openeuler/OmniStateStore")
        raw = json.dumps(candidate(repos)).encode()
        project = {"repositories": [{"repository_id": f"gitcode:{repo}"} for repo in repos]}
        with TemporaryDirectory() as temp:
            root = Path(temp)
            refresh(root, project, "2026-12-11T16:00:00Z", fake_collect(raw))
            data = root / "web" / "data"
            index = json.loads((data / "repositories.json").read_bytes())
            full = json.loads((data / "ubs-actions.json").read_bytes())
            self.assertEqual(index["actions_shards"], {
                "gitcode:openeuler/ubs-engine": "repos/actions/ubs-engine.json",
                "gitcode:openeuler/OmniStateStore": "repos/actions/OmniStateStore.json",
            })
            self.assertEqual(full["snapshot_id"], hashlib.sha256(raw).hexdigest())
            self.assertEqual(index["actions_overview"]["snapshot_id"], full["snapshot_id"])
            for identity, relative in index["actions_shards"].items():
                shard = json.loads((data / relative).read_bytes())
                self.assertEqual(shard, {**full, "repositories": {identity: full["repositories"][identity]}})
                overview_repo = index["actions_overview"]["repositories"][identity]
                self.assertEqual(overview_repo["prs"][0]["runs"][0]["jobs"], [])

    def test_mismatched_identity_aborts_before_publishing_any_files(self):
        slug = "openeuler/ubs-engine"
        payload = candidate((slug,))
        payload["repositories"][f"gitcode:{slug}"]["meta"]["repository"] = "openeuler/ubs-virt"
        project = {"repositories": [{"repository_id": f"gitcode:{slug}"}]}
        with TemporaryDirectory() as temp:
            root = Path(temp)
            with self.assertRaisesRegex(ValueError, "repository identity mismatch"):
                refresh(root, project, "2026-12-11T16:00:00Z", fake_collect(json.dumps(payload).encode()))
            self.assertFalse((root / "web").exists())

    def test_unsafe_or_case_overlapping_names_are_rejected(self):
        with self.assertRaisesRegex(ValueError, "Invalid Actions repository name"):
            actions_shard_paths(candidate(("openeuler/.",)))
        with self.assertRaisesRegex(ValueError, "shard paths overlap"):
            actions_shard_paths(candidate(("openeuler/Engine", "openeuler/engine")))
