import copy
import json
import unittest
from pathlib import Path
from unittest.mock import patch

import run


class ReviewRoutingTests(unittest.TestCase):
    def setUp(self):
        self.cfg = copy.deepcopy(run.DEFAULT_CONFIG)
        self.task = {
            "id": "T1",
            "title": "验证终审路由",
            "criteria": "终审只能调用 Kimi",
            "files": ["run.py"],
            "attempt_history": [],
        }

    @patch("run.debug_log")
    @patch("run._check_cli_ready", return_value=(False, "Kimi unavailable"))
    def test_preflight_never_substitutes_l1_for_l2(self, check_ready, _debug_log):
        original_l2 = copy.deepcopy(self.cfg["l2_cmd"])

        with self.assertRaises(SystemExit):
            run.preflight_check_models(Path("/repo"), self.cfg, ["l2"])

        self.assertEqual(self.cfg["l2_cmd"], original_l2)
        check_ready.assert_called_once_with(original_l2, Path("/repo"))

    @patch("run.run_cli", return_value=(1, "", "Kimi unavailable"))
    def test_l2_runtime_failure_never_calls_l1(self, run_cli):
        result = run.run_l2_cli(
            self.cfg,
            "审查本次改动",
            cwd=Path("/repo"),
            role="L2-review",
            task_id="T1",
            expect_json="dict",
        )

        self.assertEqual(result, (1, "", "Kimi unavailable", False))
        run_cli.assert_called_once()
        self.assertEqual(run_cli.call_args.args[0], self.cfg["l2_cmd"])
        self.assertNotEqual(run_cli.call_args.args[0], self.cfg["l1_cmd"])

    @patch("run.run_cli")
    def test_l2_direct_edits_are_reviewed_by_independent_kimi_command(self, run_cli):
        verdict = {
            "approved": True,
            "reason": "终审通过",
            "handoff": "已完成独立审查",
            "lesson": "",
        }
        run_cli.return_value = (0, json.dumps(verdict, ensure_ascii=False), "")

        result = run.kimi_review(Path("/repo"), self.cfg, self.task, "diff --git a/run.py b/run.py")

        self.assertEqual(result, (True, "终审通过", "已完成独立审查", ""))
        run_cli.assert_called_once()
        self.assertEqual(run_cli.call_args.args[0], self.cfg["final_review_cmd"])
        self.assertEqual(run_cli.call_args.args[0][0], "kimi")
        self.assertEqual(run_cli.call_args.kwargs["role"], "Kimi-review")
        self.assertNotEqual(run_cli.call_args.args[0], self.cfg["l1_cmd"])

    @patch("run.load_role_playbooks", return_value="")
    @patch("run.run_cli", return_value=(1, "", "Kimi unavailable"))
    def test_l2_review_reports_infrastructure_error_without_l1(self, run_cli, _playbooks):
        approved, _reason, _handoff, _lesson, used_l1, infra_error = run.l2_review(
            Path("/repo"), self.cfg, self.task, "diff"
        )

        self.assertFalse(approved)
        self.assertFalse(used_l1)
        self.assertTrue(infra_error)
        run_cli.assert_called_once()
        self.assertEqual(run_cli.call_args.args[0], self.cfg["l2_cmd"])

    @patch("run.ai_paths")
    @patch("run.run_cli", return_value=(0, "Kimi 诊断建议", ""))
    def test_escalation_diagnosis_uses_kimi_without_l1(self, run_cli, ai_paths):
        ai_paths.return_value = {"spec": Path("/repo/.ai/SPEC.md")}

        advice = run.kimi_escalate(Path("/repo"), self.cfg, self.task, "连续审查失败")

        self.assertEqual(advice, "Kimi 诊断建议")
        run_cli.assert_called_once()
        self.assertEqual(run_cli.call_args.args[0], self.cfg["final_review_cmd"])
        self.assertEqual(run_cli.call_args.kwargs["role"], "Kimi-escalate")
        self.assertNotEqual(run_cli.call_args.args[0], self.cfg["l1_cmd"])

    def test_kimi_roles_have_dedicated_model_config(self):
        self.assertEqual(run._role_key_from_label("Kimi-review"), "final_review")
        self.assertEqual(run._role_key_from_label("Kimi-escalate"), "final_review")


if __name__ == "__main__":
    unittest.main()
