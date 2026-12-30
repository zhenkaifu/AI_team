import copy
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import run
import web


def _shot_voice_r_output() -> str:
    """R 针对 ShotVoicePanel.vue 的三类具体代码缺陷输出（必须作为代码缺陷交回 L3，绝不能停机）。"""
    return (
        "代码检查员 R 未通过：\n"
        "1. ShotVoicePanel.vue 给配音请求体擅自增加 body.notes，但后端请求模型和落库行为不明确；"
        "Pydantic 若为严格/白名单模型会静默丢弃该字段，属于前后端契约风险。\n"
        "2. 降级文案把「用户未来可能补角色档案」描述成当前已经发生的事实，误导用户。\n"
        "3. 音效上传已经成功，但后续 loadShot() 刷新失败被界面显示成「上传失败」，状态反馈错误。\n"
        "修复方向：移除 body.notes 或确认后端模型；按实际状态显示文案；上传成功后以返回值更新列表而非整页刷新。"
    )


class ReviewMisjudgmentTests(unittest.TestCase):
    """一、普通代码缺陷不得被误判为环境/编排冲突停机。"""

    def test_shot_voice_panel_r_output_never_stops_workflow(self):
        text = _shot_voice_r_output()
        for stage in ("r_review", "l2_review", "kimi_review"):
            self.assertIsNone(run.workflow_stop_reason(stage, text), stage)

    def test_verify_missing_pytest_is_environment_issue(self):
        fb = "验证命令 `python -m pytest` 失败：\nModuleNotFoundError: No module named 'pytest'"

        self.assertEqual(run.classify_failure(fb), "environment")
        reason = run.workflow_stop_reason("verify", fb)
        self.assertIsNotNone(reason)
        self.assertIn("环境不完整", reason)

    def test_relative_module_import_errors_stay_code_defects(self):
        for fb in (
            "Cannot find module './foo'",
            "Cannot find module '../api/foo'",
            "Error: Cannot find module '../components/Bar.vue'",
        ):
            self.assertNotEqual(run.classify_failure(fb), "environment", fb)
            self.assertIsNone(run.workflow_stop_reason("verify", fb), fb)

    def test_whitelist_model_and_api_contract_wording_never_stops(self):
        for stage in ("r_review", "l2_review", "kimi_review"):
            self.assertIsNone(
                run.workflow_stop_reason(stage, "Pydantic 若为严格/白名单模型会丢弃未知字段"),
                stage,
            )
            self.assertIsNone(
                run.workflow_stop_reason(stage, "该改动违反前后端 API 契约，接口字段类型不一致"),
                stage,
            )


class PreflightFeasibilityTests(unittest.TestCase):
    """三、L3 编码前的确定性可执行性检查（0 Token）。"""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(dir=Path(__file__).parent)
        self.root = Path(self._tmp.name)
        (self.root / "package.json").write_text("{}", encoding="utf-8")
        (self.root / "src/components").mkdir(parents=True)
        (self.root / "src/components/ShotVoicePanel.vue").write_text("<template></template>", encoding="utf-8")
        (self.root / "tests").mkdir(exist_ok=True)
        (self.root / "tests/panel.test.js").write_text("// test", encoding="utf-8")

    def tearDown(self):
        self._tmp.cleanup()

    def _task(self, **overrides):
        task = {
            "id": "T1",
            "title": "面板配音",
            "criteria": "点击配音按钮后正常提交",
            "files": ["src/components/ShotVoicePanel.vue"],
            "verify_cmd": "node --test tests/panel.test.js",
        }
        task.update(overrides)
        return task

    def test_normal_task_has_no_findings_and_no_kimi_call(self):
        self.assertEqual(run.preflight_task_feasibility(self.root, self._task()), [])

    def test_node_test_vs_vue_render_requirement_detected_before_coding(self):
        task = self._task(
            criteria="组件必须在 DOM 中真渲染，使用 @vue/test-utils 挂载并断言交互效果",
        )
        codes = [f["code"] for f in run.preflight_task_feasibility(self.root, task)]

        self.assertIn("test_caliber_conflict", codes)

    def test_missing_verify_cmd_and_missing_test_file_detected(self):
        self.assertIn(
            "missing_verify_cmd",
            [f["code"] for f in run.preflight_task_feasibility(self.root, self._task(verify_cmd=""))],
        )
        task = self._task(verify_cmd="node --test tests/ghost.test.js")
        self.assertIn(
            "missing_test_file",
            [f["code"] for f in run.preflight_task_feasibility(self.root, task)],
        )

    def test_obviously_wrong_task_path_detected_but_new_files_allowed(self):
        # 同名文件存在于其他路径 → 疑似目录笔误，应被发现。
        task = self._task(files=["src/component/ShotVoicePanel.vue"])
        codes = [f["code"] for f in run.preflight_task_feasibility(self.root, task)]
        self.assertIn("missing_task_file", codes)

        # 全新文件是合法的新建对象，不得被拦截。
        new_file_task = self._task(files=["src/components/BrandNewPanel.vue"])
        self.assertNotIn(
            "missing_task_file",
            [f["code"] for f in run.preflight_task_feasibility(self.root, new_file_task)],
        )

    def test_missing_pytest_dependency_detected_only_with_declarations(self):
        (self.root / "requirements.txt").write_text("flask==3.0\n", encoding="utf-8")
        task = self._task(verify_cmd="python -m pytest")
        codes = [f["code"] for f in run.preflight_task_feasibility(self.root, task)]
        self.assertIn("missing_test_dependency", codes)

        (self.root / "requirements.txt").write_text("flask==3.0\npytest>=8\n", encoding="utf-8")
        codes = [f["code"] for f in run.preflight_task_feasibility(self.root, task)]
        self.assertNotIn("missing_test_dependency", codes)


class CoordinatorValidationTests(unittest.TestCase):
    """二、协调员输出与 task_patch 的严格校验。"""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(dir=Path(__file__).parent)
        self.root = Path(self._tmp.name)
        (self.root / "src").mkdir()
        (self.root / "src/api.js").write_text("export {}", encoding="utf-8")
        (self.root / "tests").mkdir()
        (self.root / "tests/api.test.js").write_text("// test", encoding="utf-8")
        self.task = {
            "id": "T1",
            "title": "接口任务",
            "criteria": "接口行为正确",
            "files": ["src/api.js"],
            "verify_cmd": "node --test tests/ghost.test.js",
        }

    def tearDown(self):
        self._tmp.cleanup()

    def _valid_decision(self, **overrides):
        decision = {
            "kind": "test_conflict",
            "action": "update_task",
            "summary": "验收命令引用不存在的测试文件，仓库中只有 tests/api.test.js 一个匹配",
            "evidence": ["tests/ghost.test.js 不存在", "tests/api.test.js 已存在且覆盖同一模块"],
            "task_patch": {"verify_cmd": "node --test tests/api.test.js"},
            "resume_stage": "gates",
        }
        decision.update(overrides)
        return decision

    def test_invalid_json_rejected(self):
        decision, error = run.parse_coordinator_output("这不是 JSON", self.root, self.task)

        self.assertIsNone(decision)
        self.assertIn("非法 JSON", error)

    def test_unknown_kind_and_action_rejected(self):
        _d, error = run.parse_coordinator_output(json.dumps(self._valid_decision(kind="hack")), self.root, self.task)
        self.assertIn("非法 kind", error)

        _d, error = run.parse_coordinator_output(json.dumps(self._valid_decision(action="drop_db")), self.root, self.task)
        self.assertIn("非法 action", error)

    def test_illegal_task_patch_rejected(self):
        for bad_patch in (
            {"skip_review": True},
            {"status": "done"},
            {"retries": 99},
            {"src/api.js": "console.log('business source code')"},
            {"files": ["/etc/passwd"]},
            {"files": ["../../outside.py"]},
            {"files": ["nonexistent_dir/ghost.js"]},
            {"files": [".ai/config.json"]},
            {"files": ["*"]},
            {"unknown_field": "x"},
        ):
            decision = self._valid_decision(task_patch=bad_patch)
            _d, error = run.parse_coordinator_output(json.dumps(decision), self.root, self.task)
            self.assertIsNone(_d, bad_patch)
            self.assertTrue(error, bad_patch)

    def test_valid_patch_passes_validation(self):
        decision, error = run.parse_coordinator_output(
            json.dumps(self._valid_decision(task_patch={"files": ["src/api.js", "tests/api.test.js"]})),
            self.root, self.task,
        )

        self.assertEqual(error, "")
        self.assertEqual(decision["action"], "update_task")

    def test_apply_decision_cannot_touch_status_skip_review_or_source(self):
        task = copy.deepcopy(self.task)

        outcome, _msg = run.apply_coordinator_decision(
            {"kind": "environment", "action": "update_task", "summary": "s",
             "task_patch": {"skip_review": True}}, task, self.root,
        )
        self.assertEqual(outcome, "human_needed")
        self.assertNotIn("skip_review", task)
        self.assertNotEqual(task.get("status"), "done")

        outcome, _msg = run.apply_coordinator_decision(
            {"kind": "environment", "action": "update_task", "summary": "s",
             "task_patch": {"verify_cmd": "node --test tests/api.test.js"}}, task, self.root,
        )
        self.assertEqual(outcome, "updated")
        self.assertEqual(task["verify_cmd"], "node --test tests/api.test.js")
        self.assertNotEqual(task.get("status"), "done")

    def test_code_kind_routes_back_to_code_defect(self):
        decision = {"kind": "code", "action": "retry_l3", "summary": "其实是代码缺陷", "task_patch": {}}

        outcome, msg = run.apply_coordinator_decision(decision, self.task, self.root)

        self.assertEqual(outcome, "code_defect")
        self.assertIn("代码缺陷", msg)


class CoordinatorRuntimeTests(unittest.TestCase):
    """二/五、协调员调用行为与 L3 重试次数隔离。"""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(dir=Path(__file__).parent)
        self.root = Path(self._tmp.name)
        self.cfg = copy.deepcopy(run.DEFAULT_CONFIG)
        self.task = {
            "id": "T9",
            "title": "验证协调员",
            "criteria": "命令正确",
            "files": ["app.py"],
            "verify_cmd": "pytest",
            "attempt_history": [],
            "retries": 1,
        }

    def tearDown(self):
        self._tmp.cleanup()

    @patch("run.run_cli", return_value=(0, '{"kind": "environment", "action": "human_needed", "summary": "需要人工安装 pytest", "evidence": [], "task_patch": {}, "resume_stage": "gates"}', ""))
    def test_coordinator_uses_independent_kimi_session_not_l1(self, run_cli):
        decision = run.run_coordinator(self.root, self.cfg, self.task, "ModuleNotFoundError: No module named 'pytest'")

        self.assertEqual(decision["action"], "human_needed")
        run_cli.assert_called_once()
        self.assertEqual(run_cli.call_args.args[0], self.cfg["final_review_cmd"])
        self.assertNotEqual(run_cli.call_args.args[0], self.cfg["l1_cmd"])
        self.assertEqual(run_cli.call_args.kwargs["role"], "Coordinator")

    @patch("run.run_cli", return_value=(1, "", "timeout"))
    def test_coordinator_failure_never_lets_code_pass(self, run_cli):
        decision = run.run_coordinator(self.root, self.cfg, self.task, "环境问题")

        self.assertEqual(decision["action"], "human_needed")
        self.assertEqual(decision["_error"], "coordinator_call_failed")

    @patch("run.run_cli", return_value=(0, "garbage not json", ""))
    def test_coordinator_invalid_json_becomes_human_needed(self, run_cli):
        decision = run.run_coordinator(self.root, self.cfg, self.task, "环境问题")

        self.assertEqual(decision["action"], "human_needed")
        self.assertEqual(decision["_error"], "coordinator_invalid_output")

    def test_env_failure_recorded_without_bumping_retries_or_escalation(self):
        task = copy.deepcopy(self.task)

        run.record_env_orchestration_failure(
            task, 3, "verify", "sig123", "短摘要", "ModuleNotFoundError: No module named 'pytest'", "", "environment",
        )

        self.assertEqual(task["retries"], 1)  # 不增加 L3 失败次数
        entry = task["attempt_history"][-1]
        self.assertEqual(entry["category"], "environment")
        self.assertEqual(entry["stage"], "verify")

    def test_coordinator_calls_excluded_from_l3_task_stats(self):
        (self.root / ".ai").mkdir(exist_ok=True)
        run.log_event(self.root, {
            "role": "Coordinator", "task_id": "T9", "model": "kimi",
            "prompt_chars": 9000, "output_chars": 900,
        })
        run.log_event(self.root, {
            "role": "L3-code", "task_id": "T9", "model": "ollama · qwen",
            "prompt_chars": 300, "output_chars": 60,
            "prompt_tokens": 100, "output_tokens": 20,
        })

        report = web.build_report_data(self.root)

        self.assertEqual(report["l3_by_task"]["T9"]["calls"], 1)
        self.assertNotIn("Coordinator", report["l3_by_task"]["T9"]["models"])


if __name__ == "__main__":
    unittest.main()
