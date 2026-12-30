import copy
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import run
import web


class FeedbackIntegrityTests(unittest.TestCase):
    def setUp(self):
        self.cfg = run.normalize_l3_config(copy.deepcopy(run.DEFAULT_CONFIG))
        self.task = {
            "id": "T1",
            "title": "完整错误传递",
            "criteria": "错误首尾均不得丢失",
            "files": ["app.py"],
            "context_files": [],
            "verify_cmd": "python -m unittest",
            "attempt_history": [],
            "retries": 1,
        }

    def test_round_failure_survives_json_checkpoint_without_truncation(self):
        feedback = "ERROR_HEAD\n" + ("完整堆栈\n" * 1500) + "ERROR_TAIL"
        run.apply_round_failure(self.task, 2, "verify", "sig", "短摘要", feedback)

        restored = json.loads(json.dumps(self.task, ensure_ascii=False))

        self.assertEqual(restored["last_feedback"], feedback)
        self.assertEqual(restored["attempt_history"][0]["reason"], feedback)
        self.assertIn("ERROR_HEAD", restored["last_feedback"])
        self.assertIn("ERROR_TAIL", restored["last_feedback"])

    @patch("run._record_l3_run")
    @patch("run.load_role_playbooks", return_value="")
    @patch("run.load_memory", return_value="")
    @patch("run.run_cli", return_value=(0, "done", ""))
    def test_next_l3_prompt_uses_full_artifact_without_duplicate_history(
        self, run_cli, _memory, _playbooks, _record
    ):
        with tempfile.TemporaryDirectory(dir=Path(__file__).parent) as tmp:
            root = Path(tmp)
            current = "CURRENT_HEAD\n" + ("当前错误详情\n" * 900) + "CURRENT_TAIL"
            historical = "HISTORY_HEAD\n" + ("历史错误详情\n" * 900) + "HISTORY_TAIL"
            current_file = run.write_failure_artifact(root, "T1", 2, "verify", current)
            historical_file = run.write_failure_artifact(root, "T1", 1, "verify", historical)
            self.task["last_feedback_file"] = current_file
            self.task["attempt_history"] = [
                {"round": 1, "stage": "verify", "summary": "历史短摘要", "reason": historical, "feedback_file": historical_file},
                {"round": 2, "stage": "verify", "summary": "当前短摘要", "reason": current, "feedback_file": current_file},
            ]

            run.l3_code(root, self.cfg, self.task, current)

            prompt = run_cli.call_args.args[1]
            self.assertIn(current_file, prompt)
            self.assertIn(historical_file, prompt)
            self.assertIn("CURRENT_HEAD", prompt)
            self.assertIn("CURRENT_TAIL", prompt)
            self.assertNotIn(current, prompt)
            self.assertNotIn(historical, prompt)
            self.assertNotIn("HISTORY_HEAD", prompt)
            self.assertEqual(prompt.count("CURRENT_HEAD"), 1)
            self.assertEqual((root / current_file).read_text(encoding="utf-8"), current)
            self.assertEqual((root / historical_file).read_text(encoding="utf-8"), historical)

    def test_full_failure_log_does_not_insert_truncation_marker(self):
        stdout = "STDOUT_HEAD\n" + ("x" * 5000) + "\nSTDOUT_TAIL"
        stderr = "STDERR_HEAD\n" + ("y" * 5000) + "\nSTDERR_TAIL"

        result = run.full_failure_log(stdout, stderr)

        self.assertIn("STDOUT_HEAD", result)
        self.assertIn("STDOUT_TAIL", result)
        self.assertIn("STDERR_HEAD", result)
        self.assertIn("STDERR_TAIL", result)
        self.assertNotIn("日志已截断", result)


class ReviewDiffTests(unittest.TestCase):
    def test_split_review_diff_is_lossless(self):
        diff = "变更概览：\n 2 files changed\n\n详细 Diff：\n"
        for file_no in range(4):
            diff += f"diff --git a/f{file_no}.py b/f{file_no}.py\n"
            for line_no in range(35):
                diff += f"+FILE_{file_no}_LINE_{line_no}_" + ("x" * 45) + "\n"

        chunks = run.split_review_diff(diff, 2000)

        self.assertGreater(len(chunks), 1)
        self.assertEqual("".join(chunks), diff)
        self.assertIn("变更概览：", chunks[0])
        self.assertTrue(any("FILE_0_LINE_0" in c for c in chunks))
        self.assertIn("FILE_3_LINE_34", chunks[-1])

    @patch("run._r_code_review_chunk", return_value=(True, "本段通过", False))
    def test_r_reviews_every_diff_segment(self, review_chunk):
        diff = "\n".join(f"diff --git a/f{i}.py b/f{i}.py\n+{('x' * 23000)}" for i in range(3))

        approved, reason, invalid = run.r_code_review(
            Path("/repo"), {"r_review_chunk_chars": 24000}, {"id": "T1"}, diff
        )

        self.assertTrue(approved)
        self.assertFalse(invalid)
        self.assertEqual(review_chunk.call_count, 3)
        self.assertIn("3 个分段均已通过", reason)
        for idx, call in enumerate(review_chunk.call_args_list, 1):
            segment = call.args[3]
            self.assertIn(f"第 {idx}/3 段", segment)
            self.assertIn("不得因看不到其他段而打回", segment)


class FailureRoutingTests(unittest.TestCase):
    def setUp(self):
        self.cfg = run.normalize_l3_config(copy.deepcopy(run.DEFAULT_CONFIG))

    def test_hybrid_keeps_deterministic_test_failure_local_once_more(self):
        hybrid_cfg = copy.deepcopy(self.cfg)
        hybrid_cfg["l3_mode"] = "hybrid"
        hybrid_cfg = run.normalize_l3_config(hybrid_cfg)
        cmd, role, cloud = run.select_l3_cmd(
            hybrid_cfg,
            {"retries": 1, "attempt_history": []},
            "验证命令 `npm test` 失败：\nAssertionError: expected 1 but received 2",
        )

        self.assertEqual(cmd, hybrid_cfg["l3_local_cmd"])
        self.assertEqual(role, "L3-code")
        self.assertFalse(cloud)

    def test_architecture_failure_goes_directly_to_deepseek(self):
        hybrid_cfg = copy.deepcopy(self.cfg)
        hybrid_cfg["l3_mode"] = "hybrid"
        hybrid_cfg = run.normalize_l3_config(hybrid_cfg)
        cmd, role, cloud = run.select_l3_cmd(
            hybrid_cfg,
            {"retries": 1, "attempt_history": []},
            "代码检查员 R 未通过：父组件没有监听 emit，跨文件接口契约未接线",
        )

        self.assertEqual(cmd, hybrid_cfg["l3_deepseek_cmd"])
        self.assertEqual(role, "L3-fix")
        self.assertTrue(cloud)

    def test_repeated_same_failure_skips_second_deepseek_attempt(self):
        task = {
            "retries": 3,
            "attempt_history": [
                {"round": 1, "sig": "same"},
                {"round": 2, "sig": "same"},
                {"round": 3, "sig": "same"},
            ],
        }

        cmd, role, cloud = run.select_l3_cmd(self.cfg, task, "普通代码缺陷")

        self.assertEqual(cmd, self.cfg["l3_kimi_cmd"])
        self.assertEqual(role, "L3-kimi")
        self.assertTrue(cloud)

    def test_environment_errors_still_stop_but_review_text_does_not(self):
        environment = run.workflow_stop_reason("verify", "ModuleNotFoundError: No module named 'pytest'")
        scope = run.workflow_stop_reason(
            "r_review", "验收要求父组件接线，但白名单不允许修改父组件，存在作用域外冲突"
        )
        ordinary = run.workflow_stop_reason("verify", "AssertionError: expected true")

        self.assertIn("环境不完整", environment)
        # 审查阶段的自然语言结论不再因「白名单/父组件」等关键词触发编排停机，应作为代码缺陷交回 L3。
        self.assertIsNone(scope)
        self.assertIsNone(ordinary)
        # lint/verify 原始命令输出中的测试口径冲突仍可被高置信度识别。
        raw_conflict = run.workflow_stop_reason(
            "verify", "node --test tests/panel.test.js\n@vue/test-utils 需要真渲染 DOM，当前工具链不支持"
        )
        self.assertIn("任务编排冲突", raw_conflict)


class UsageStatsTests(unittest.TestCase):
    def test_l3_task_stats_prefer_api_usage_and_exclude_other_roles(self):
        with tempfile.TemporaryDirectory(dir=Path(__file__).parent) as tmp:
            root = Path(tmp)
            (root / ".ai").mkdir()
            run.log_event(root, {
                "role": "L3-code", "task_id": "T1", "model": "ollama · qwen",
                "prompt_chars": 300, "output_chars": 60,
                "prompt_tokens": 100, "output_tokens": 20,
            })
            run.log_event(root, {
                "role": "L3-fix", "task_id": "T1", "model": "deepseek · deepseek-chat",
                "prompt_chars": 600, "output_chars": 60,
            })
            run.log_event(root, {
                "role": "L2-review", "task_id": "T1", "prompt_chars": 9000, "output_chars": 900,
            })

            report = web.build_report_data(root)

            stat = report["l3_by_task"]["T1"]
            self.assertEqual(stat["calls"], 2)
            self.assertEqual(stat["api_calls"], 1)
            # 120 (API 精确值) + 估算 (600+60)*0.42 校准值 = 396
            self.assertEqual(stat["est_tokens"], 396)
            self.assertEqual(stat["prompt_chars"], 900)
            self.assertEqual(stat["output_chars"], 120)
            self.assertEqual(report["l3_total_tokens"], 396)
            self.assertNotIn("L2-review", stat["models"])


class ModelDisplayTests(unittest.TestCase):
    def setUp(self):
        self.cfg = run.normalize_l3_config(copy.deepcopy(run.DEFAULT_CONFIG))

    def test_local_deepseek_cli_wrapper_displays_ollama_and_model(self):
        display = run.command_display_name(self.cfg["l3_local_cmd"], self.cfg, "L3A-biz")

        self.assertEqual(display, "ollama · qwen2.5-coder:14b")
        self.assertNotIn("deepseek ·", display)

    def test_cloud_deepseek_displays_cloud_model(self):
        display = run.command_display_name(self.cfg["l3_deepseek_cmd"], self.cfg, "L3B-test")

        self.assertEqual(display, "deepseek · deepseek-chat")

    def test_legacy_log_rebuild_preserves_display_name(self):
        separator = "=" * 72
        text = (
            f"{separator}\n[2026-12-08T20:00:00-08:00] CLI_START L3-code (T1) | "
            "bin=deepseek | display=ollama · qwen2.5-coder:14b | attempt=1\n"
            "[2026-12-08T20:00:01-08:00] CLI_END L3-code (T1) | code=0 | 1.0s\n"
            f"{separator}\n[2026-12-08T20:00:02-08:00] GATE_R_REVIEW [T1] round=1 | "
            "approved=True | invalid=False | display=ollama · qwen2.5-coder:14b\n通过\n"
        )

        flow = web.build_flow_from_legacy_log("T1", text)

        steps = flow["rounds"][0]["steps"]
        self.assertEqual(steps[0]["model"], "ollama · qwen2.5-coder:14b")
        self.assertEqual(steps[1]["model"], "ollama · qwen2.5-coder:14b")


if __name__ == "__main__":
    unittest.main()
