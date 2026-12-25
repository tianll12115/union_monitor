"""Keep the mandated GitHub submission workflow discoverable in AGENTS.md."""

import unittest
import json
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


class AgentsContractTests(unittest.TestCase):
    def setUp(self):
        self.agents = (ROOT / "AGENTS.md").read_text(encoding="utf-8")

    def test_gate_and_pull_request_workflow_are_mandated(self):
        self.assertIn("Dashboard quality gate", self.agents)
        self.assertIn("required_status_checks", self.agents)
        self.assertIn("required_pull_request_reviews", self.agents)
        self.assertIn("Pull Request", self.agents)

    def test_direct_main_push_and_protection_bypass_are_prohibited(self):
        self.assertIn("严禁移除或绕过 `main` 分支保护", self.agents)
        self.assertIn("不得直接推送到 `main`", self.agents)
        self.assertIn("门禁失败（红色）时", self.agents)
        self.assertIn("远端与本地只保留 `main` 一个分支", self.agents)

    def test_gate_only_policy_requires_pr_and_ci_but_no_human_approval(self):
        policy = json.loads((ROOT / '.github/main-protection.json').read_text('utf-8'))
        reviews = policy['required_pull_request_reviews']
        self.assertEqual(reviews['required_approving_review_count'], 0)
        self.assertFalse(reviews['require_last_push_approval'])
        self.assertFalse(reviews['require_code_owner_reviews'])
        self.assertTrue(policy['required_status_checks']['strict'])
        self.assertEqual(policy['required_status_checks']['checks'],
                         [{'context': 'Dashboard quality gate', 'app_id': 15368}])
        self.assertTrue(policy['enforce_admins'])
        self.assertFalse(policy['required_conversation_resolution'])
        self.assertFalse(policy['allow_force_pushes'])
        self.assertFalse(policy['allow_deletions'])
        self.assertIn('无需人工批准', self.agents)
        for filename in ('CONTRIBUTING.md', '.github/pull_request_template.md'):
            text = (ROOT / filename).read_text('utf-8')
            self.assertIn('无需人工批准', text)
            self.assertNotIn('至少一次批准', text)

    def test_ut_and_line_coverage_requirements_are_mandated(self):
        self.assertIn("每次提交都必须编写或更新对应的单元测试", self.agents)
        self.assertIn("行覆盖率必须大于 80%", self.agents)

    def test_pr_gate_must_run_the_full_ut_suite(self):
        self.assertIn("PR 门禁中的测试任务必须执行全量单元测试", self.agents)
        self.assertIn("不得通过裁剪测试子集", self.agents)

    def test_dashboard_review_is_required_before_commit_and_recorded_in_pr(self):
        checklist = "docs/dashboard-self-review.md"
        for filename in ("AGENTS.md", "CONTRIBUTING.md"):
            with self.subTest(filename=filename):
                policy = (ROOT / filename).read_text(encoding="utf-8")
                self.assertRegex(policy, rf"每次 `git commit` 前[^\n]*\({re.escape(checklist)}\)")
        template = (ROOT / ".github/pull_request_template.md").read_text(encoding="utf-8")
        self.assertIn("blob/main/" + checklist, template)
        self.assertIn("自查记录", template)

    def test_dashboard_review_preserves_invariants_and_regression_links(self):
        path = ROOT / "docs/dashboard-self-review.md"
        review = path.read_text(encoding="utf-8")
        for rule in ("成功 + 失败 + 执行中 + 取消 + 跳过 + 未核实 = 观测执行数",
                     "`outcome`", "`status`", "不能据此计算首次反馈", "`run_attempt`",
                     "窗口截止时间", "采集完成时间"):
            self.assertIn(rule, review)
        links = re.findall(r"\]\(([^)]+)\)", review)
        for test in ("ubs_actions.test.cjs", "browser/ubs-actions-overview.spec.cjs",
                     "test_gitcode_actions_feedback.py", "test_triton_run_e2e.py",
                     "test_published_health.py"):
            self.assertIn("../tests/" + test, links)
        for link in links:
            if not link.startswith("https://"):
                self.assertTrue((path.parent / link).is_file(), link)


if __name__ == "__main__":
    unittest.main()
