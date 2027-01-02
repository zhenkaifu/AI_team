import copy
import io
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import run


class _FakeHTTPResp:
    def __init__(self, payload: dict):
        self._data = json.dumps(payload, ensure_ascii=False).encode("utf-8")

    def read(self) -> bytes:
        return self._data

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        return False


def _mk_tool_resp(tool_calls: list[dict], content: str = "") -> dict:
    return {
        "choices": [{"message": {"content": content, "tool_calls": tool_calls}}],
        "usage": {
            "prompt_tokens": 1000,
            "completion_tokens": 80,
            "prompt_cache_hit_tokens": 900,
            "prompt_cache_miss_tokens": 100,
        },
    }


def _mk_text_resp(content: str) -> dict:
    return {
        "choices": [{"message": {"content": content}}],
        "usage": {
            "prompt_tokens": 1000,
            "completion_tokens": 60,
            "prompt_cache_hit_tokens": 950,
            "prompt_cache_miss_tokens": 50,
        },
    }


class CssContractGateTests(unittest.TestCase):
    """优化 #3：CSS 契约门禁对模板动态类名 `--${...}` 零误杀，且对真实缺失依然严格拦截。"""

    def test_template_dynamic_bem_prefix_passes_when_variants_exist(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            rem_dir = root / "src" / "renderer" / "reminder"
            panel_dir = root / "src" / "renderer" / "panel"
            rem_dir.mkdir(parents=True)
            panel_dir.mkdir(parents=True)
            (rem_dir / "reminder.css").write_text(
                "\n".join(
                    [
                        ".reminder-card { padding: 16px; }",
                        ".reminder-card--slate { border-color: #64748b; }",
                        ".reminder-card--sage { border-color: #6b8e78; }",
                        ".reminder-badge { font-size: 12px; }",
                        ".reminder-badge--slate { color: #334155; }",
                        ".reminder-btn { padding: 6px 12px; }",
                        ".reminder-btn--primary { background: #334155; }",
                        ".reminder-meta__message--sage { color: #3f624d; }",
                    ]
                ),
                encoding="utf-8",
            )
            # 无关目录的大 CSS（1000 行）不应污染 reminder 任务的 bloat_notes
            (panel_dir / "panel.css").write_text(
                "\n".join(f".panel-line-{i} {{ color: #000; }}" for i in range(950)),
                encoding="utf-8",
            )
            (rem_dir / "ReminderApp.tsx").write_text(
                """
                export function ReminderApp({ view }: any) {
                  return (
                    <div className={`reminder-card reminder-card--${view.tone}`}>
                      <span className={`reminder-badge reminder-badge--${view.tone}`} />
                      <p className={`reminder-meta__message--${view.tone}`}>hi</p>
                      <button className={`reminder-btn reminder-btn--${view.variant}`}>ok</button>
                    </div>
                  );
                }
                """,
                encoding="utf-8",
            )

            audit = run.audit_frontend_css_contracts(
                root, {}, focus_files=["src/renderer/reminder/ReminderApp.tsx"]
            )
            self.assertFalse(audit["skipped"])
            self.assertEqual(audit["total_missing"], 0, audit["summary_text"])
            self.assertEqual(audit["bloat_notes"], [])

            # 全仓体检（focus_files=None）仍能发现 panel.css 膨胀
            full_audit = run.audit_frontend_css_contracts(root, {})
            self.assertEqual(len(full_audit["bloat_notes"]), 1)
            self.assertIn("panel.css", full_audit["bloat_notes"][0])

    def test_missing_dynamic_prefix_and_static_bem_still_blocked(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            rem_dir = root / "src" / "renderer" / "reminder"
            rem_dir.mkdir(parents=True)
            (rem_dir / "reminder.css").write_text(".reminder-card { padding: 16px; }\n", encoding="utf-8")
            (rem_dir / "ReminderApp.tsx").write_text(
                """
                export function ReminderApp({ tone }: any) {
                  return (
                    <div className={`reminder-card reminder-card--${tone} reminder-card__missing`} />
                  );
                }
                """,
                encoding="utf-8",
            )
            audit = run.audit_frontend_css_contracts(
                root, {}, focus_files=["src/renderer/reminder/ReminderApp.tsx"]
            )
            missing = audit["missing_by_file"].get("src/renderer/reminder/ReminderApp.tsx", [])
            self.assertIn("reminder-card--*", missing)
            self.assertIn("reminder-card__missing", missing)

    def test_mixed_ternary_and_dynamic_prefix_in_same_template_literal(self):
        exact, dyn = run._extract_component_class_refs(
            """
            <div className={`panel-card ${active ? 'panel-card--active' : 'panel-card--idle'} panel-card--${tone}`} />
            """
        )
        self.assertIn("panel-card", exact)
        self.assertIn("panel-card--active", exact)
        self.assertIn("panel-card--idle", exact)
        self.assertNotIn("panel-card--", exact)
        self.assertIn("panel-card--", dyn)


class EditFileAtomicBatchTests(unittest.TestCase):
    """优化 #2：edit_file 原子批量编辑 + 失配 ±5 行上下文 + 重叠/空改防护。"""

    def test_batch_edits_apply_atomically_in_one_call(self):
        with tempfile.TemporaryDirectory() as tmp:
            fp = Path(tmp) / "demo.ts"
            fp.write_text(
                "import { a } from './a';\n\nexport function f1() {\n  return 1;\n}\n\nexport function f2() {\n  return 2;\n}\n",
                encoding="utf-8",
            )
            ok, msg = run._apply_edit_file_ops(
                fp,
                "demo.ts",
                {
                    "edits": [
                        {"old_str": "import { a } from './a';", "new_str": "import { a, b } from './a';"},
                        {"old_str": "  return 1;", "new_str": "  return 10;"},
                        {"old_str": "  return 2;", "new_str": "  return 20;"},
                    ]
                },
            )
            self.assertTrue(ok, msg)
            self.assertIn("batch-edited demo.ts (3 hunks:", msg)
            content = fp.read_text(encoding="utf-8")
            self.assertIn("import { a, b } from './a';", content)
            self.assertIn("return 10;", content)
            self.assertIn("return 20;", content)

    def test_batch_edit_rollback_on_any_failure_and_includes_context_snippet(self):
        with tempfile.TemporaryDirectory() as tmp:
            fp = Path(tmp) / "demo.ts"
            original = "\n".join(
                [
                    "line 1",
                    "line 2",
                    "export function targetFn() {",
                    "  const x = 1;",
                    "  return x + 1;",
                    "}",
                    "line 7",
                ]
            ) + "\n"
            fp.write_text(original, encoding="utf-8")

            ok, msg = run._apply_edit_file_ops(
                fp,
                "demo.ts",
                {
                    "edits": [
                        {"old_str": "line 1", "new_str": "LINE_ONE_CHANGED"},
                        {"old_str": "export function targetFn() {\n  const x = 999;", "new_str": "nope"},
                    ]
                },
            )
            self.assertFalse(ok)
            self.assertIn("文件未改动", msg)
            # 失配附带周边真实源码行号，帮助 AI 一步修正
            self.assertIn("L3: export function targetFn()", msg)
            self.assertIn("L4:   const x = 1;", msg)
            # 原子性保证：第 1 处合法编辑绝不能提前落盘
            self.assertEqual(fp.read_text(encoding="utf-8"), original)

    def test_overlapping_batch_edits_rejected_without_touching_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            fp = Path(tmp) / "demo.ts"
            original = "alpha\nbeta\ngamma\n"
            fp.write_text(original, encoding="utf-8")
            ok, msg = run._apply_edit_file_ops(
                fp,
                "demo.ts",
                {
                    "edits": [
                        {"old_str": "alpha\nbeta", "new_str": "A\nB"},
                        {"old_str": "beta\ngamma", "new_str": "B\nG"},
                    ]
                },
            )
            self.assertFalse(ok)
            self.assertIn("重叠", msg)
            self.assertEqual(fp.read_text(encoding="utf-8"), original)

    def test_noop_edit_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            fp = Path(tmp) / "demo.ts"
            fp.write_text("hello = 1\n", encoding="utf-8")
            ok, msg = run._apply_edit_file_ops(
                fp, "demo.ts", {"old_str": "hello = 1", "new_str": "hello = 1"}
            )
            self.assertFalse(ok)
            self.assertIn("完全相同", msg)

    def test_single_edit_whitespace_normalized_and_ambiguous_guard(self):
        with tempfile.TemporaryDirectory() as tmp:
            fp = Path(tmp) / "demo.ts"
            fp.write_text("const a = 1;   \nconst x = 0;\nconst b = 2;\nconst b = 2;\n", encoding="utf-8")
            # 行尾多余空格导致精确匹配失败时，走 ws-norm 归一化匹配且保留行尾换行
            ok, msg = run._apply_edit_file_ops(
                fp,
                "demo.ts",
                {"old_str": "const a = 1;\nconst x = 0;", "new_str": "const a = 99;\nconst x = 1;"},
            )
            self.assertTrue(ok, msg)
            self.assertIn("(ws-norm)", msg)
            self.assertIn("const a = 99;\nconst x = 1;\nconst b = 2;\n", fp.read_text(encoding="utf-8"))
            # 重复出现 2 处的歧义匹配拒绝修改并给出全部行号
            ok2, msg2 = run._apply_edit_file_ops(
                fp, "demo.ts", {"old_str": "const b = 2;", "new_str": "const b = 3;"}
            )
            self.assertFalse(ok2)
            self.assertIn("L3", msg2)
            self.assertIn("L4", msg2)


class DeepSeekLoopGuardsTests(unittest.TestCase):
    """优化 #1 & #2：写后临时内联调试脚本截停 + 连续 edit_file 失败截停，且绝不误杀正常操作。"""

    def test_inline_debug_shell_classifier(self):
        self.assertTrue(run._is_inline_debug_shell("npx tsx -e \"console.log(1)\""))
        self.assertTrue(run._is_inline_debug_shell("node -e 'process.exit(0)'"))
        self.assertTrue(run._is_inline_debug_shell("python3 -c 'print(1)'"))
        self.assertTrue(run._is_inline_debug_shell("cat > /tmp/dbg.mjs <<'EOF'\nconsole.log(1)\nEOF"))
        self.assertFalse(run._is_inline_debug_shell("npx vitest run tests/core/rollover.test.ts --reporter=dot"))
        self.assertFalse(run._is_inline_debug_shell("npm run typecheck && npm run build"))
        self.assertFalse(run._is_inline_debug_shell("pytest -q --tb=short tests/test_a.py"))

    def _run_mocked_ds_agent(self, root: Path, responses: list[dict], allowed_files: list[str], max_steps: int = 30):
        resp_iter = iter(responses)
        captured_bodies: list[dict] = []

        def fake_urlopen(req, timeout=120):
            captured_bodies.append(json.loads(req.data.decode("utf-8")))
            return _FakeHTTPResp(next(resp_iter))

        cfg = copy.deepcopy(run.DEFAULT_CONFIG)
        with patch.object(run, "_resolve_deepseek_direct_credentials", return_value=("sk-test", "https://api.deepseek.com/v1")), \
             patch("urllib.request.urlopen", side_effect=fake_urlopen), \
             patch.object(run, "log_event"), \
             patch.object(run, "update_live_state"):
            res = run._deepseek_coding_agent(
                ["deepseek", "--prompt", "{prompt}"],
                "implement task",
                cwd=root,
                role="L3-code",
                task_id="T-LOOP",
                max_steps=max_steps,
                state_root=root,
                active_model="deepseek-chat",
                cfg=cfg,
                allowed_files=allowed_files,
            )
        return res, captured_bodies

    def test_post_edit_inline_debug_loop_stopped_at_7_and_preserves_edits(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / ".ai" / "tasks" / "T-LOOP").mkdir(parents=True)
            target = root / "a.ts"
            target.write_text("export const v = 1;\n", encoding="utf-8")

            responses = [
                # Step 1: 正常改 1 次文件（edit_count 变为 1）
                _mk_tool_resp([{"id": "c1", "function": {"name": "edit_file", "arguments": json.dumps({"path": "a.ts", "old_str": "v = 1", "new_str": "v = 2"})}}]),
            ]
            # Steps 2..8: 连续 7 次不同的内联脚本调试（模拟 T17a 跑 30 次 npx tsx -e）
            for i in range(1, 8):
                responses.append(
                    _mk_tool_resp([{"id": f"s{i}", "function": {"name": "run_shell", "arguments": json.dumps({"command": f"python3 -c 'print({i})'"})}}])
                )
            # Wrap-up diagnosis call
            responses.append(_mk_text_resp("已完成 a.ts 修改，正在调试输出。"))

            res, bodies = self._run_mocked_ds_agent(root, responses, ["a.ts"], max_steps=30)
            self.assertIsNotNone(res)
            code, out, err = res
            # 已有改动落盘：优雅收口返回 0 交门禁验证，不丢弃代码也不跑满 30 步
            self.assertEqual(code, 0)
            self.assertEqual(target.read_text(encoding="utf-8"), "export const v = 2;\n")
            self.assertIn("[SHELL_LOOP_GUARD]", out)
            # 8 步工具 + 1 次 wrapup = 9 次请求，远小于 30 步
            self.assertEqual(len(bodies), 9)
            # 第 4 次内联调试（第 5 步）结果里应包含温和提醒
            step5_tool_msg = bodies[5]["messages"][-1]["content"]
            self.assertIn("连续运行 4 次临时内联调试脚本", step5_tool_msg)

    def test_consecutive_failed_edits_stopped_at_6_while_successful_edits_never_blocked(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / ".ai" / "tasks" / "T-LOOP").mkdir(parents=True)
            target = root / "a.ts"
            target.write_text("export const v = 1;\n", encoding="utf-8")

            responses = [
                # 先成功改 1 次
                _mk_tool_resp([{"id": "ok1", "function": {"name": "edit_file", "arguments": json.dumps({"path": "a.ts", "old_str": "v = 1", "new_str": "v = 2"})}}]),
            ]
            # 接着连续 6 次失败 edit_file（模拟 T15a 38 次盲改）
            for i in range(1, 7):
                responses.append(
                    _mk_tool_resp([{"id": f"bad{i}", "function": {"name": "edit_file", "arguments": json.dumps({"path": "a.ts", "old_str": f"nonexistent_{i}", "new_str": "x"})}}])
                )
            responses.append(_mk_text_resp("old_str 未匹配，请门禁检查。"))

            res, bodies = self._run_mocked_ds_agent(root, responses, ["a.ts"], max_steps=30)
            code, out, _ = res
            self.assertEqual(code, 0)
            self.assertIn("[EDIT_LOOP_GUARD]", out)
            self.assertIn("-> ERROR:", out)
            self.assertEqual(len(bodies), 8)
            # 第 3 次失败后收到强提醒
            self.assertIn("已连续 3 次文件编辑失败", bodies[4]["messages"][-1]["content"])

            # 反向验证：连续 8 次“成功”的 edit_file 绝不会被误杀
            target.write_text("\n".join(f"const k{i} = {i};" for i in range(1, 10)) + "\n", encoding="utf-8")
            ok_resps = [
                _mk_tool_resp([{"id": f"g{i}", "function": {"name": "edit_file", "arguments": json.dumps({"path": "a.ts", "old_str": f"k{i} = {i};", "new_str": f"k{i} = {i * 10};"})}}])
                for i in range(1, 9)
            ] + [_mk_text_resp("全部 8 处修改完成")]
            res2, bodies2 = self._run_mocked_ds_agent(root, ok_resps, ["a.ts"], max_steps=30)
            self.assertEqual(res2[0], 0)
            self.assertNotIn("[EDIT_LOOP_GUARD]", res2[1])
            self.assertEqual(len(bodies2), 9)

    def test_post_edit_normal_shell_streak_nudge_reset_and_oos_escalation(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / ".ai" / "tasks" / "T-LOOP").mkdir(parents=True)
            target = root / "a.ts"
            target.write_text("export const v = 1;\n", encoding="utf-8")

            # 改 1 次 -> 跑 8 次普通 shell（触发提醒但绝不截停）-> 再改 1 次（重置计数）-> 再跑 5 次普通 shell -> 正常结束
            responses = [
                _mk_tool_resp([{"id": "e1", "function": {"name": "edit_file", "arguments": json.dumps({"path": "a.ts", "old_str": "v = 1", "new_str": "v = 2"})}}]),
            ]
            for i in range(1, 9):
                responses.append(_mk_tool_resp([{"id": f"n{i}", "function": {"name": "run_shell", "arguments": json.dumps({"command": f"echo ok_{i}"})}}]))
            responses.append(
                _mk_tool_resp([{"id": "e2", "function": {"name": "edit_file", "arguments": json.dumps({"path": "a.ts", "old_str": "v = 2", "new_str": "v = 3"})}}])
            )
            for i in range(10, 15):
                responses.append(_mk_tool_resp([{"id": f"m{i}", "function": {"name": "run_shell", "arguments": json.dumps({"command": f"echo ok_{i}"})}}]))
            responses.append(_mk_text_resp("全部验收通过"))

            res, bodies = self._run_mocked_ds_agent(root, responses, ["a.ts"], max_steps=30)
            self.assertEqual(res[0], 0)
            self.assertNotIn("[SHELL_LOOP_GUARD]", res[1])
            self.assertEqual(target.read_text(encoding="utf-8"), "export const v = 3;\n")
            self.assertIn("连续运行 8 步 shell 命令", bodies[9]["messages"][-1]["content"])

            # 连续 12 步普通 shell 不改码 -> 截停并收口；若收口报 BLOCKED_OUT_OF_SCOPE 则返回 code=126 且保留原文
            oos_resps = [
                _mk_tool_resp([{"id": "ee", "function": {"name": "edit_file", "arguments": json.dumps({"path": "a.ts", "old_str": "v = 3", "new_str": "v = 4"})}}]),
            ] + [
                _mk_tool_resp([{"id": f"k{i}", "function": {"name": "run_shell", "arguments": json.dumps({"command": f"echo check_{i}"})}}])
                for i in range(1, 13)
            ] + [
                _mk_text_resp("BLOCKED_OUT_OF_SCOPE: tests/core/notifier.test.ts 缺少新必填字段。")
            ]
            res_oos, _ = self._run_mocked_ds_agent(root, oos_resps, ["a.ts"], max_steps=30)
            self.assertEqual(res_oos[0], 126)
            self.assertIn("tests/core/notifier.test.ts", res_oos[2])

    def test_batch_edit_file_tool_end_to_end_inside_deepseek_agent(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / ".ai" / "tasks" / "T-LOOP").mkdir(parents=True)
            target = root / "a.ts"
            target.write_text("const x = 1;\nconst y = 2;\n", encoding="utf-8")

            responses = [
                _mk_tool_resp([
                    {
                        "id": "b1",
                        "function": {
                            "name": "edit_file",
                            "arguments": json.dumps({
                                "path": "a.ts",
                                "edits": [
                                    {"old_str": "const x = 1;", "new_str": "const x = 10;"},
                                    {"old_str": "const y = 2;", "new_str": "const y = 20;"},
                                ],
                            }),
                        },
                    }
                ]),
                _mk_text_resp("1 步完成两处修改"),
            ]
            res, _ = self._run_mocked_ds_agent(root, responses, ["a.ts"], max_steps=10)
            self.assertEqual(res[0], 0)
            self.assertEqual(target.read_text(encoding="utf-8"), "const x = 10;\nconst y = 20;\n")

    def test_truncated_write_file_json_reports_length_error_and_recovers_via_append(self):
        # 复现 T9 真实场景：大文件一次性 write_file 撞 8K 上限导致 arguments JSON 被截断
        truncated_json = '{"path": "extension/content.js", "content": "' + ("const a = 1;\\n" * 600)
        parsed, err = run._parse_tool_call_arguments("write_file", truncated_json, finish_reason="length")
        self.assertIsNone(parsed)
        self.assertIn("超过模型最大长度限制", err)
        self.assertIn("append=true", err)
        self.assertNotIn("path 不能为空", err)

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / ".ai" / "tasks" / "T-LOOP").mkdir(parents=True)
            truncated_resp = {
                "choices": [
                    {
                        "finish_reason": "length",
                        "message": {
                            "content": "",
                            "tool_calls": [
                                {"id": "cut1", "function": {"name": "write_file", "arguments": truncated_json}}
                            ],
                        },
                    }
                ],
                "usage": {"prompt_tokens": 2000, "completion_tokens": 8192, "prompt_cache_hit_tokens": 1800, "prompt_cache_miss_tokens": 200},
            }
            responses = [
                truncated_resp,
                _mk_tool_resp([{"id": "w1", "function": {"name": "write_file", "arguments": json.dumps({"path": "extension/content.js", "content": "const part1 = 1;\n"})}}]),
                _mk_tool_resp([{"id": "w2", "function": {"name": "write_file", "arguments": json.dumps({"path": "extension/content.js", "content": "const part2 = 2;\n", "append": True})}}]),
                _mk_text_resp("已分段写入完成"),
            ]
            res, bodies = self._run_mocked_ds_agent(root, responses, ["extension/content.js"], max_steps=10)
            self.assertEqual(res[0], 0)
            self.assertEqual(bodies[0].get("max_tokens"), 8192)
            # 第 1 步截断后，模型收到的是清晰的超长截断 + append=true 提示，而非错误的 "path 不能为空"
            tool_err_msg = bodies[1]["messages"][-1]["content"]
            self.assertIn("超过模型最大长度限制", tool_err_msg)
            self.assertIn("append=true", tool_err_msg)
            self.assertNotIn("path 不能为空", tool_err_msg)
            # 最终两段完整落盘
            self.assertEqual((root / "extension" / "content.js").read_text(encoding="utf-8"), "const part1 = 1;\nconst part2 = 2;\n")


class OutOfScopeAndAnsiAndPromptTests(unittest.TestCase):
    """优化 #4、#5、#6、#7：OOS 防截断 + 下游 CSS 联动 + ANSI 清洗 + 撞步数精简续修 + 精准避坑过滤。"""

    def test_blocked_out_of_scope_never_lost_in_long_stdout(self):
        long_prefix = "\n".join(f"[Worker step {i}] Completed: read_file (path=src/a.ts)" for i in range(1, 80))
        oos_para = (
            "BLOCKED_OUT_OF_SCOPE: tests/core/notifier.test.ts 第 16 行 PAYLOAD 缺少必填字段 "
            "kind/segmentIndex/totalSegments，导致 npm run typecheck 报 TS2739；该文件不在白名单内。"
        )
        long_suffix = "\n已完成的白名单内改动：\n" + ("- src/main/ipc.ts 更新详情\n" * 40)
        full_out = f"{long_prefix}\n{oos_para}\n{long_suffix}"

        run.reset_l3_runs("T16e-test")
        run._record_l3_run("T16e-test", "L3-code", 126, full_out, "", 45.0)
        is_oos, report = run._is_out_of_scope_report(run.get_last_l3_run("T16e-test"))
        self.assertTrue(is_oos)
        self.assertIn("BLOCKED_OUT_OF_SCOPE:", report)
        self.assertIn("tests/core/notifier.test.ts", report)
        self.assertNotIn("[Worker step 1]", report)

    def test_downstream_css_playbook_suppression_only_when_pending_css_exists(self):
        t_comp = {"id": "T16f1", "files": ["src/renderer/panel/TaskManagerSection.tsx"], "status": "todo"}
        t_css_pending = {"id": "T16f3", "files": ["src/renderer/panel/panel.css"], "status": "todo"}
        t_css_done = {"id": "T16f3", "files": ["src/renderer/panel/panel.css"], "status": "done"}

        self.assertTrue(run._task_has_pending_downstream_css(t_comp, [t_comp, t_css_pending]))
        self.assertFalse(run._task_has_pending_downstream_css(t_comp, [t_comp, t_css_done]))
        self.assertFalse(run._task_has_pending_downstream_css(t_comp, [t_comp]))

        pb_deferred = run.load_role_playbooks("l3", task=t_comp, defer_css_to_downstream=True, max_chars=2000)
        self.assertIn("样式由后续 CSS 任务负责", pb_deferred)
        self.assertNotIn("必须同步在对应 `.css` 中补全全部新类名", pb_deferred)

        pb_normal = run.load_role_playbooks("l3", task=t_comp, defer_css_to_downstream=False, max_chars=2000)
        self.assertIn("必须同步在对应 `.css` 中补全全部新类名", pb_normal)

    def test_ansi_stripping_and_stack_aware_self_test_instruction(self):
        colored = "\x1b[31m❯\x1b[39m tests/core/windowLayout.test.ts \x1b[2m(68 tests | \x1b[31m2 failed\x1b[39m)\x1b[22m"
        cleaned = run.strip_ansi(colored)
        self.assertEqual(cleaned, "❯ tests/core/windowLayout.test.ts (68 tests | 2 failed)")
        self.assertNotIn("\x1b", run.trim_failure_log(colored, "", 500))

        ts_hint = run._build_l3_self_test_instruction({"files": ["src/a.ts"], "verify_cmd": "npm run typecheck && npx vitest run tests/a.test.ts"})
        self.assertIn("--reporter=dot", ts_hint)
        self.assertNotIn("pytest 务必加", ts_hint)

        py_hint = run._build_l3_self_test_instruction({"files": ["app.py", "tests/test_app.py"], "verify_cmd": "pytest"})
        self.assertIn("-q --tb=short", py_hint)

    @patch("run._record_l3_run")
    @patch("run.run_cli", return_value=(0, "done", ""))
    def test_hit_max_steps_resume_uses_lean_prompt_with_full_criteria_guardrail(self, mock_cli, _rec):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / ".ai").mkdir()
            (root / ".ai" / "SPEC.md").write_text("# 规范\n" + ("通用UI大规范\n" * 100), encoding="utf-8")
            (root / ".ai" / "MEMORY.md").write_text("## Project Lessons (项目避坑铁律)\n- 不要写死行内 style\n", encoding="utf-8")
            (root / "src").mkdir()
            (root / "src" / "rollover.ts").write_text("export const x = 1;\n", encoding="utf-8")

            cfg = copy.deepcopy(run.DEFAULT_CONFIG)
            task = {
                "id": "T17a",
                "title": "修复跨日重置",
                "criteria": "必须在0点自动把昨日未完成任务标记为延期并保留连击数",
                "spec_excerpt": "rollover.ts 暴露 computeRollover(state, today)",
                "files": ["src/rollover.ts"],
                "verify_cmd": "npx vitest run tests/rollover.test.ts",
                "attempt_history": [{"round": 1, "stage": "verify", "summary": "2 failed"}],
            }
            ansi_err = "\x1b[31mFAIL\x1b[39m expected 3 to be 2"

            # 情况 1：目标文件均已存在且已有改动，仅因撞步数中断 -> 走精简续修 + 完整保留 criteria & spec_excerpt
            with patch.object(run, "get_changed_files", return_value=[(" M", "src/rollover.ts")]), \
                 patch.object(run, "sh", return_value=(0, " src/rollover.ts | 12 +++", "")):
                run.l3_code(root, cfg, task, ansi_err, prev_incomplete=True)

            prompt = mock_cli.call_args.args[1]
            self.assertIn("撞步数精简续修模式", prompt)
            self.assertIn(task["criteria"], prompt)
            self.assertIn(task["spec_excerpt"], prompt)
            self.assertIn("FAIL expected 3 to be 2", prompt)
            self.assertNotIn("\x1b", prompt)
            self.assertNotIn("[全局硬规范]", prompt)
            self.assertNotIn("[项目避坑铁律]", prompt)
            self.assertEqual(mock_cli.call_args.kwargs["max_steps"], 40)

            # 情况 2：若尚有目标新建文件未创建 -> 必须回退完整 L3-code Prompt（防漏文件）
            task_missing = copy.deepcopy(task)
            task_missing["files"] = ["src/rollover.ts", "src/new_helper.ts"]
            with patch.object(run, "get_changed_files", return_value=[(" M", "src/rollover.ts")]), \
                 patch.object(run, "sh", return_value=(0, " src/rollover.ts | 12 +++", "")):
                run.l3_code(root, cfg, task_missing, ansi_err, prev_incomplete=True)

            prompt_full = mock_cli.call_args.args[1]
            self.assertIn("[全局硬规范]", prompt_full)
            self.assertEqual(mock_cli.call_args.kwargs["max_steps"], 60)

    def test_domain_lesson_filter_and_clean_hard_rules_truncation(self):
        lessons = [
            "组件若依赖外部 CSS 语义类控制悬停或聚焦浮现（如 opacity/visibility/display），严禁在 JSX 行内 style 中写死对应属性。",
            "次级操作切忌同时混用行级 :hover/:focus-within 展开与显式开关，严禁行内 style 重复写死 color。",
            "用 max-width: 0 折叠 flex 次级操作容器时必须声明 white-space: nowrap 与 flex-shrink: 0 避免中文折行。",
            "后续任务在实现任务更新服务与编辑表单时，若仅修改 durationMin 需调用 normalizeBreakConfig/validateBreakConfig。",
            "分段计时状态机中凡跨段准备下一段专注的迁移，必须同步推进 segmentIndex。",
            "分段任务在 task_done 派发提醒载荷时 durationSec 必须取累计纯专注秒数。",
        ]
        logic_task = {"files": ["src/core/rollover.ts", "src/main/storageSchema.ts"]}
        ui_task = {"files": ["src/renderer/panel/TaskManagerSection.tsx"]}

        filtered_logic = run._filter_lessons_by_domain(lessons, logic_task)
        self.assertEqual(len(filtered_logic), 3)
        self.assertTrue(any("normalizeBreakConfig" in x for x in filtered_logic))
        self.assertTrue(any("状态机" in x for x in filtered_logic))
        self.assertTrue(any("durationSec" in x for x in filtered_logic))

        filtered_ui = run._filter_lessons_by_domain(lessons, ui_task)
        self.assertEqual(len(filtered_ui), 6)

        # extract_hard_rules 按整行截断，不再腰斩半个词（如 "时长 ≤"）
        spec = "## 规范\n" + "\n".join(f"- 规则第 {i} 条：完整句子不能被从中间截断。" for i in range(1, 35))
        res = run.extract_hard_rules(spec, max_chars=260)
        self.assertLessEqual(len(res), 260)
        self.assertTrue(res.endswith("。"), repr(res))


class PromptOptimizationTests(unittest.TestCase):
    """提示词全面优化验证：去冲突、去截断、去私货、分场景规范、外部 CLI 兼容与 P0/P1 UI 必拦护栏。"""

    def test_playbooks_consistent_complete_and_free_of_legacy_terms(self):
        legacy_terms = ("ComfyUI", "ShotReworkDrawer", "EpisodeDeliveryPanel", "voiceMix", "failedUrl", "-vv --tb=short")
        for pb in (run.PLAYBOOKS_DIR).glob("*.md"):
            txt = pb.read_text(encoding="utf-8")
            for term in legacy_terms:
                self.assertNotIn(term, txt, f"{pb.name} still contains {term}")

        py_pb = (run.PLAYBOOKS_DIR / "python.md").read_text(encoding="utf-8")
        self.assertIn("-q --tb=short", py_pb)
        self.assertIn("edit_file", py_pb)

        # R 审计：非前端任务不截断且不含前端守卫段；前端任务动态附带通用前端守卫段且不截断放行规则
        r_logic = run.load_role_playbooks("r", task={"files": ["src/core/rollover.ts"]}, max_chars=850)
        self.assertIn("无阻断缺陷直接放行给 L2", r_logic)
        self.assertNotIn("[review-r-frontend]", r_logic)

        r_ui = run.load_role_playbooks("r", task={"files": ["src/renderer/PanelApp.tsx"]}, max_chars=850)
        self.assertIn("无阻断缺陷直接放行给 L2", r_ui)
        self.assertIn("[review-r-frontend]", r_ui)

        # L3 前端任务：typescript + frontend-design 在 1100 字上限内完整保留结尾条款（不再腰斩）
        l3_ui = run.load_role_playbooks("l3", task={"files": ["src/renderer/App.tsx", "src/renderer/app.css"]}, max_chars=1100)
        self.assertIn("可操作中文错误态", l3_ui)

    def test_extract_hard_rules_mode_separation_and_fallback(self):
        spec = (
            "# 项目蓝图\n"
            "## 1. 项目定位与目标\n"
            + ("这是一段很长的产品愿景与营销介绍文案。\n" * 25)
            + "## 3. 视觉设计系统与首屏排版规范\n"
            "- 画布底色 `#F7F8FA`，主强调色 `#334155`，数字启用 tabular-nums。\n"
            "## 4. 核心架构与模块划分\n"
            "- core 纯逻辑层禁止导入 electron。\n"
            "## 5. 编码规范与边界禁区\n"
            "- 严禁修改 .ai/ 目录或删改既有单测断言。\n"
        )
        rev_rules = run.extract_hard_rules(spec, max_chars=400, mode="review")
        self.assertIn("core 纯逻辑层禁止导入 electron", rev_rules)
        self.assertIn("严禁修改 .ai/ 目录", rev_rules)
        self.assertNotIn("营销介绍文案", rev_rules)

        ui_rules = run.extract_hard_rules(spec, max_chars=400, mode="ui")
        self.assertIn("#334155", ui_rules)
        self.assertIn("严禁修改 .ai/ 目录", ui_rules)

        # 无标准标题蓝图必须平滑回退，绝不返回空串
        plain_spec = "这是一个无标题的简易规格说明，包含接口契约与校验要求。" * 30
        fb_rules = run.extract_hard_rules(plain_spec, max_chars=200, mode="review")
        self.assertTrue(len(fb_rules) > 100)

    @patch("run._record_l3_run")
    @patch("run.run_cli", return_value=(0, "done", ""))
    def test_l3_prompt_keeps_external_cli_rules_and_matches_tool_limits(self, mock_cli, _rec):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / ".ai").mkdir()
            (root / ".ai" / "SPEC.md").write_text(
                "## 1. 定位\n" + ("产品故事\n" * 40)
                + "## 3. 视觉设计系统\n- 主色 `#334155`\n"
                + "## 5. 编码规范与禁区\n- 严禁越界改文件\n",
                encoding="utf-8",
            )
            cfg = copy.deepcopy(run.DEFAULT_CONFIG)
            cfg["stacks"] = ["typescript"]

            # 1) 纯逻辑桌面 TS 任务：保留外部 CLI 必需的 OOS/NO_CHANGES 规则、260 行对齐、不灌 nohup 后台服务噪音、硬规范走 review 模式
            logic_task = {
                "id": "T1",
                "title": "逻辑计算",
                "criteria": "纯函数通过测试",
                "files": ["src/core/calc.ts"],
                "verify_cmd": "npx vitest run tests/calc.test.ts",
            }
            with patch.object(run, "get_changed_files", return_value=[]):
                run.l3_code(root, cfg, logic_task, None)
            p_logic = mock_cli.call_args.args[1]
            self.assertIn("BLOCKED_OUT_OF_SCOPE", p_logic)
            self.assertIn("NO_CHANGES_NEEDED", p_logic)
            self.assertIn("200~260", p_logic)
            self.assertNotIn("300~400", p_logic)
            self.assertNotIn("ComfyUI", p_logic)
            self.assertNotIn("防后台服务卡死管道", p_logic)
            self.assertIn("严禁越界改文件", p_logic)

            # 2) UI 任务：硬规范走 ui 模式，必保视觉主色 #334155
            ui_task = {
                "id": "T2",
                "title": "卡片组件",
                "criteria": "样式对齐设计系统",
                "files": ["src/renderer/Card.tsx", "src/renderer/card.css"],
                "verify_cmd": "npm run typecheck && npm run build",
            }
            with patch.object(run, "get_changed_files", return_value=[]):
                run.l3_code(root, cfg, ui_task, None)
            p_ui = mock_cli.call_args.args[1]
            self.assertIn("#334155", p_ui)

    @patch("run.run_l2_cli", return_value=(0, '{"approved": true, "reason": "ok", "lesson": ""}', "", False))
    def test_l2_review_grading_and_ui_conditional_rubric(self, mock_l2):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / ".ai").mkdir()
            cfg = copy.deepcopy(run.DEFAULT_CONFIG)

            # 非 UI 任务：含 P0/P1 vs P2 与精准打回格式，不灌视觉排版词
            run.l2_review(root, cfg, {"id": "T1", "title": "核心算法", "criteria": "正确", "files": ["src/core/a.ts"]}, "diff...")
            p_logic = mock_l2.call_args.args[1]
            self.assertIn("P0/P1 必拦", p_logic)
            self.assertIn("P2 放行", p_logic)
            self.assertIn("[文件名 / 函数或组件名]", p_logic)
            self.assertNotIn("白底套白框", p_logic)

            # UI 任务：把视觉硬伤显式锁死在 P1 必拦中
            run.l2_review(root, cfg, {"id": "T2", "title": "面板界面", "criteria": "好看", "files": ["src/renderer/Panel.tsx"]}, "diff...")
            p_ui = mock_l2.call_args.args[1]
            self.assertIn("白底套白框", p_ui)
            self.assertIn("文字粘连", p_ui)

    @patch("run.run_l1_plan_cli", return_value=(0, '{"T16f": [{"id":"T16f1","title":"a","files":["a.tsx","a.css"]}]}', "", False))
    def test_l1_split_and_refine_spec_guardrails(self, mock_l1_plan):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / ".ai").mkdir()
            (root / ".ai" / "SPEC.md").write_text("# 原始蓝图\n## 1. 目标\n保留已有功能。\n", encoding="utf-8")
            cfg = copy.deepcopy(run.DEFAULT_CONFIG)

            run._split_only_oversized_tasks(
                root,
                cfg,
                [{"id": "T16f", "title": "面板", "files": ["a.tsx", "b.tsx", "a.css"]}],
                {"T16f"},
                ["T16f 超标"],
            )
            split_prompt = mock_l1_plan.call_args.args[1]
            self.assertIn("严禁把组件 `.tsx/.jsx/.vue` 改类名与它对应的 `.css` 样式拆成两个任务", split_prompt)

            with patch.object(run, "run_cli", return_value=(0, "# 新蓝图\n## 1. 目标\n已更新。\n", "")) as mock_cli:
                run.l1_refine_spec(root, cfg, "新增深色模式")
                refine_prompt = mock_cli.call_args.args[1]
                self.assertIn("原地替换", refine_prompt)
                self.assertIn("必须完整保留，不得为缩短篇幅而删减已确认内容", refine_prompt)
                self.assertNotIn("3,500", refine_prompt)


class QuickDiagnosisAndRunCenterTests(unittest.TestCase):
    """验证 Quick 零改动诊断不再被 [Plan step 1] 吞掉，且 Run Center 正确识别 SIGTERM (143) 为已停止而非报错。"""

    def test_extract_plan_notes_prioritizes_guard_summary_over_early_plan_step(self):
        stdout = (
            "[Plan step 1] 我先查看仓库结构，了解项目配置。\n"
            "[Worker step 1] Completed: run_shell (command=ls -la)\n"
            "[Worker step 12] Completed: run_shell (command=brew services restart mysql)\n"
            "[READ_LOOP_GUARD] L3-fix 已连续运行 10 步 shell 调试但本轮 0 文件改动，提前截停省 Token\n"
            "[Guard Summary] 1. 具体现象：localhost:3306 端口关闭，mysqld 缺少 libabsl_base.2605.0.0.dylib。\n"
            "3. BLOCKED_OUT_OF_SCOPE: 根因在本机 MySQL 环境损坏，无需改仓库源码。"
        )
        notes = run._extract_plan_notes(stdout)
        self.assertIn("libabsl_base.2605.0.0.dylib", notes)
        self.assertIn("BLOCKED_OUT_OF_SCOPE", notes)
        self.assertNotIn("我先查看仓库结构", notes)

    def test_app_runner_treats_sigterm_143_as_stopped_not_failed(self):
        import web

        runner = web.AppRunner()
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            # 退出码 143（SIGTERM）应记为 stopped，而非 failed
            ok, _ = runner.start(root, "sh -c 'echo ready; exit 143'", mode="run")
            self.assertTrue(ok)
            for _ in range(50):
                snap = runner.snapshot(str(root))
                if snap["status"] != "running":
                    break
                import time
                time.sleep(0.05)
            snap = runner.snapshot(str(root))
            self.assertEqual(snap["status"], "stopped")
            self.assertEqual(snap["exit_code"], 143)
            self.assertEqual(snap["tail_error"], "")

            # 真正的启动崩溃（exit 1）依然必须记为 failed
            ok2, _ = runner.start(root, "sh -c 'echo SyntaxError: broken; exit 1'", mode="run")
            self.assertTrue(ok2)
            for _ in range(50):
                snap2 = runner.snapshot(str(root))
                if snap2["status"] != "running":
                    break
                import time
                time.sleep(0.05)
            snap2 = runner.snapshot(str(root))
            self.assertEqual(snap2["status"], "failed")
            self.assertEqual(snap2["exit_code"], 1)
            self.assertIn("SyntaxError", snap2["tail_error"])


class IncrementalLintGateTests(unittest.TestCase):
    """验证 GATE_LINT 增量收窄（改谁查谁）与未改动存量旧债归属核验兜底。"""

    def test_scope_lint_cmd_narrows_eslint_and_ruff_but_keeps_typecheck_intact(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "package.json").write_text(
                json.dumps({"scripts": {"lint": "eslint .", "typecheck": "tsc --noEmit"}}),
                encoding="utf-8",
            )
            (root / "api").mkdir()
            (root / "api" / "extRouter.ts").write_text("export const ok = 1;\n", encoding="utf-8")
            (root / "api" / "boot.ts").write_text("export const b = 2;\n", encoding="utf-8")
            (root / "README.md").write_text("# hi\n", encoding="utf-8")
            (root / "app.py").write_text("x = 1\n", encoding="utf-8")

            # 1) pnpm run lint -> 仅查本次改动的 TS 文件
            eff, scoped, note = run._scope_lint_cmd_to_changed(
                root, "pnpm run lint", [(" M", "api/boot.ts"), ("??", "api/extRouter.ts"), (" M", "README.md")]
            )
            self.assertTrue(scoped)
            self.assertEqual(note, "")
            self.assertEqual(eff, "pnpm exec eslint api/boot.ts api/extRouter.ts")

            # 2) 仅改文档时跳过全仓 ESLint
            eff_md, scoped_md, note_md = run._scope_lint_cmd_to_changed(root, "pnpm run lint", [(" M", "README.md")])
            self.assertTrue(scoped_md)
            self.assertEqual(eff_md, "")
            self.assertIn("跳过", note_md)

            # 3) typecheck 不是文件级 linter，必须原样保留
            eff_tc, scoped_tc, _ = run._scope_lint_cmd_to_changed(root, "pnpm run typecheck", [(" M", "api/boot.ts")])
            self.assertFalse(scoped_tc)
            self.assertEqual(eff_tc, "pnpm run typecheck")

            # 4) Python ruff check . -> 仅查本次改动的 .py 文件
            eff_py, scoped_py, _ = run._scope_lint_cmd_to_changed(root, "ruff check .", [(" M", "app.py"), (" M", "README.md")])
            self.assertTrue(scoped_py)
            self.assertEqual(eff_py, "ruff check app.py")

    def test_untouched_legacy_lint_attribution_and_guardrails(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            (root / "api" / "lib").mkdir(parents=True)
            (root / "src" / "pages").mkdir(parents=True)
            (root / "api" / "extRouter.ts").write_text("export const x = 1;\n", encoding="utf-8")
            (root / "api" / "lib" / "http.ts").write_text("export const h: any = 1;\n", encoding="utf-8")
            (root / "src" / "pages" / "StudyPage.tsx").write_text("export const S = () => null;\n", encoding="utf-8")

            legacy_log = (
                f"{root}/api/lib/http.ts\n"
                "  58:21  error  Unexpected any  @typescript-eslint/no-explicit-any\n\n"
                f"{root}/src/pages/StudyPage.tsx:156:3\n"
                "  156:3  error  Cannot update ref during render\n"
            )
            t1_changed = [("??", "api/extRouter.ts")]
            t1_allowed = ["api/extRouter.ts"]

            # 1) 100% 报错在未改动存量老文件 -> 识别为纯存量旧债
            is_leg, files = run._lint_errors_are_all_untouched_legacy(root, legacy_log, t1_changed, t1_allowed)
            self.assertTrue(is_leg)
            self.assertEqual(files, ["api/lib/http.ts", "src/pages/StudyPage.tsx"])

            # 2) 只要有 1 处报错落在本任务改动文件 -> 严禁放行！
            mixed_log = legacy_log + f"\n{root}/api/extRouter.ts\n  10:5  error  Unused var\n"
            is_leg2, _ = run._lint_errors_are_all_untouched_legacy(root, mixed_log, t1_changed, t1_allowed)
            self.assertFalse(is_leg2)

            # 3) 配置崩溃/无有效文件路径 -> 严禁放行！
            crash_log = "Oops! Something went wrong! ESLint: 9.0.0\nSyntaxError: Unexpected token in eslint.config.js"
            is_leg3, _ = run._lint_errors_are_all_untouched_legacy(root, crash_log, t1_changed, t1_allowed)
            self.assertFalse(is_leg3)

            # 4) 白名单为全仓 ['*']（如专职清理任务） -> 必须修，绝不跳过！
            is_leg4, _ = run._lint_errors_are_all_untouched_legacy(root, legacy_log, t1_changed, ["*"])
            self.assertFalse(is_leg4)

    def test_verify_cmd_embedded_lint_scoping_and_truncated_oos_recovery(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "package.json").write_text(
                json.dumps({"scripts": {"lint": "eslint .", "check": "tsc -b", "build": "vite build"}}),
                encoding="utf-8",
            )
            (root / "src" / "pages").mkdir(parents=True)
            (root / "src" / "pages" / "Home.tsx").write_text("export const Home = () => null;\n", encoding="utf-8")
            (root / "src" / "index.css").write_text("body {}\n", encoding="utf-8")

            # 1) verify_cmd 夹带 pnpm run lint -> 仅收窄中间 lint 段，check 与 build 原样严格保留
            v_eff, v_scoped = run._scope_verify_cmd_lint_parts(
                root,
                "pnpm run check && pnpm run lint && pnpm run build",
                [(" M", "src/index.css"), (" M", "src/pages/Home.tsx")],
            )
            self.assertTrue(v_scoped)
            self.assertEqual(v_eff, "pnpm run check && pnpm exec eslint src/pages/Home.tsx && pnpm run build")

            # 2) 若仅改 CSS 无 JS/TS 文件 -> 去掉冗余 lint 段，仍完整保留 check && build
            v_css, v_css_scoped = run._scope_verify_cmd_lint_parts(
                root,
                "pnpm run check && pnpm run lint && pnpm run build",
                [(" M", "src/index.css")],
            )
            self.assertTrue(v_css_scoped)
            self.assertEqual(v_css, "pnpm run check && pnpm run build")

            # 3) allow_missing=True 允许为尚未新建的目标文件提前生成增量自测命令
            v_new, v_new_scoped = run._scope_verify_cmd_lint_parts(
                root,
                "pnpm run check && pnpm run lint && pnpm run build",
                [(" M", "src/pages/Home.tsx"), (" M", "src/pages/NewPage.tsx")],
                allow_missing=True,
            )
            self.assertTrue(v_new_scoped)
            self.assertEqual(
                v_new,
                "pnpm run check && pnpm exec eslint src/pages/Home.tsx src/pages/NewPage.tsx && pnpm run build",
            )

        # 4) 复现 T4 真实截断场景：BLOCKED_OUT_OF_SCOPE: 写在末尾被截断在反引号处，提取器必须保留完整 [Guard Summary]
        t4_out = (
            "[Worker step 12] Completed: run_shell (command=git diff)\n"
            "[READ_LOOP_GUARD] L3-fix 提前截停\n"
            "[Guard Summary] 1. 运行 `pnpm run lint` 后，18 个 error 全在白名单外：api/lib/http.ts、src/pages/StudyPage.tsx。\n"
            "2. 白名单内文件零报错。\n\n"
            "BLOCKED_OUT_OF_SCOPE: 验收命令 `"
        )
        excerpt = run._extract_out_of_scope_excerpt(t4_out, "")
        self.assertIn("api/lib/http.ts", excerpt)
        self.assertIn("src/pages/StudyPage.tsx", excerpt)
        self.assertIn("BLOCKED_OUT_OF_SCOPE:", excerpt)


class ReliabilityHardeningTests(unittest.TestCase):
    """覆盖 7 项稳定性加固修复的回归单元测试。"""

    def test_deepseek_direct_json_retries_transient_502_and_avoids_missing_cli_fallback(self):
        import io
        import urllib.error

        captured_bodies = []

        class _FakeResp:
            def __init__(self, payload: dict):
                self._raw = json.dumps(payload).encode("utf-8")

            def read(self):
                return self._raw

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

        # 1) 首次 502 瞬时失败 -> 第 2 次重试成功，且非 reasoner 自动携带 max_tokens=8192
        calls = {"n": 0}

        def _fake_urlopen_flaky(req, timeout=30):
            calls["n"] += 1
            captured_bodies.append(json.loads(req.data.decode("utf-8")))
            if calls["n"] == 1:
                raise urllib.error.HTTPError(
                    req.full_url, 502, "Bad Gateway", hdrs={}, fp=io.BytesIO(b"upstream timeout")
                )
            return _FakeResp({
                "choices": [{"message": {"content": '{"verdict":"PASS"}'}}],
                "usage": {"prompt_tokens": 100, "completion_tokens": 20},
            })

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg = dict(run.DEFAULT_CONFIG)
            with (
                patch.object(run, "_resolve_deepseek_direct_credentials", return_value=("sk-test", "https://api.deepseek.com/v1")),
                patch("urllib.request.urlopen", side_effect=_fake_urlopen_flaky),
                patch("time.sleep", return_value=None),
            ):
                res = run._deepseek_direct_json_chat(
                    root, cfg, ["deepseek", "--model", "deepseek-chat"], "返回 JSON", "R-review", "T1"
                )
            self.assertIsNotNone(res)
            code, content, err = res
            self.assertEqual(code, 0)
            self.assertIn("PASS", content)
            self.assertEqual(err, "")
            self.assertEqual(calls["n"], 2)
            self.assertEqual(captured_bodies[0].get("max_tokens"), 8192)

            # 2) 连续 3 次 502 且无外部 deepseek CLI -> 直接返回 (1, "", err) 而非 None，杜绝 FileNotFoundError
            calls_fail = {"n": 0}

            def _fake_urlopen_always_502(req, timeout=30):
                calls_fail["n"] += 1
                raise urllib.error.HTTPError(
                    req.full_url, 502, "Bad Gateway", hdrs={}, fp=io.BytesIO(b"down")
                )

            with (
                patch.object(run, "_resolve_deepseek_direct_credentials", return_value=("sk-test", "https://api.deepseek.com/v1")),
                patch.object(run, "resolve_cli_binary", return_value=None),
                patch("urllib.request.urlopen", side_effect=_fake_urlopen_always_502),
                patch("time.sleep", return_value=None),
            ):
                res_fail = run._deepseek_direct_json_chat(
                    root, cfg, ["deepseek", "--model", "deepseek-chat"], "返回 JSON", "R-review", "T1"
                )
            self.assertIsNotNone(res_fail)
            self.assertEqual(res_fail[0], 1)
            self.assertIn("502", res_fail[2])
            self.assertEqual(calls_fail["n"], 3)

            # 3) 兼容网关不支持 response_format 返回 400 -> 自动剥离 response_format 后一次成功
            rf_bodies = []

            def _fake_urlopen_no_rf(req, timeout=30):
                b = json.loads(req.data.decode("utf-8"))
                rf_bodies.append(b)
                if "response_format" in b:
                    raise urllib.error.HTTPError(
                        req.full_url, 400, "Bad Request", hdrs={}, fp=io.BytesIO(b"response_format unsupported")
                    )
                return _FakeResp({"choices": [{"message": {"content": '{"ok":true}'}}], "usage": {}})

            with (
                patch.object(run, "_resolve_deepseek_direct_credentials", return_value=("sk-test", "https://proxy.example/v1")),
                patch("urllib.request.urlopen", side_effect=_fake_urlopen_no_rf),
            ):
                res_rf = run._deepseek_direct_json_chat(
                    root, cfg, ["deepseek", "--model", "deepseek-chat"], "返回 JSON", "R-review", "T1"
                )
            self.assertIsNotNone(res_rf)
            self.assertEqual(res_rf[0], 0)
            self.assertIn("response_format", rf_bodies[0])
            self.assertNotIn("response_format", rf_bodies[1])

    def test_atomic_write_and_central_error_skips_temp_dirs(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            # 1) save_tasks / save_config 原子写，无残留 .tmp
            run.save_tasks(root, [{"id": "T1", "title": "demo"}])
            run.save_config(root, {"verify_cmd": "pytest -q"})
            self.assertEqual(json.loads(run.ai_paths(root)["tasks"].read_text(encoding="utf-8"))[0]["id"], "T1")
            self.assertEqual(json.loads(run.ai_paths(root)["config"].read_text(encoding="utf-8"))["verify_cmd"], "pytest -q")
            leftover_tmps = list(run.ai_paths(root)["dir"].glob("*.tmp"))
            self.assertEqual(leftover_tmps, [])

            # 2) 默认 CENTRAL_ERRORS_DIR 下，对临时目录调用 record_central_error 不污染仓库日志
            real_jsonl = run.CENTRAL_ERRORS_DIR / "errors.jsonl"
            before_txt = real_jsonl.read_text(encoding="utf-8") if real_jsonl.exists() else None
            run.record_central_error(root, kind="cli_error", summary="TEMP_POLLUTION_CHECK_SHOULD_SKIP", task_id="T-TMP")
            after_txt = real_jsonl.read_text(encoding="utf-8") if real_jsonl.exists() else None
            self.assertEqual(before_txt, after_txt)

            # 3) 显式重定向 CENTRAL_ERRORS_DIR 时正常落盘
            import os
            custom_err_dir = root / "custom_errors"
            with (
                patch.dict(os.environ, {"AITEAM_DISABLE_CENTRAL_ERROR_LOG": ""}),
                patch.object(run, "CENTRAL_ERRORS_DIR", custom_err_dir),
            ):
                run.record_central_error(root, kind="cli_error", summary="REDIRECTED_ERROR_OK", task_id="T-OK")
            self.assertTrue((custom_err_dir / "errors.jsonl").is_file())
            self.assertIn("REDIRECTED_ERROR_OK", (custom_err_dir / "errors.jsonl").read_text(encoding="utf-8"))

    def test_scoped_rollback_preserves_unrelated_staged_and_cleans_intent_to_add(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            subprocess.run(["git", "init", "-q"], cwd=root, check=True)
            subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=root, check=True)
            subprocess.run(["git", "config", "user.name", "Test"], cwd=root, check=True)
            (root / "kept.txt").write_text("v1\n", encoding="utf-8")
            (root / "tracked.txt").write_text("orig\n", encoding="utf-8")
            subprocess.run(["git", "add", "."], cwd=root, check=True)
            subprocess.run(["git", "commit", "-q", "-m", "init"], cwd=root, check=True)

            # 用户提前暂存了合法改动 kept.txt
            (root / "kept.txt").write_text("v2_staged\n", encoding="utf-8")
            subprocess.run(["git", "add", "kept.txt"], cwd=root, check=True)

            # 越界改动：修改 tracked.txt + 新建 untracked + git add -N 的新文件
            (root / "tracked.txt").write_text("dirty\n", encoding="utf-8")
            (root / "illegal_new.txt").write_text("bad\n", encoding="utf-8")
            (root / "intent_new.txt").write_text("bad_intent\n", encoding="utf-8")
            subprocess.run(["git", "add", "-N", "intent_new.txt"], cwd=root, check=True)

            run.rollback_changes(
                root,
                [(" M", "tracked.txt"), ("??", "illegal_new.txt"), (" A", "intent_new.txt")],
            )

            # tracked 恢复到 HEAD，两个新文件都被彻底删除
            self.assertEqual((root / "tracked.txt").read_text(encoding="utf-8"), "orig\n")
            self.assertFalse((root / "illegal_new.txt").exists())
            self.assertFalse((root / "intent_new.txt").exists())
            # 用户暂存的 kept.txt 必须完整保留在暂存区！
            staged = subprocess.run(
                ["git", "diff", "--cached", "--name-only"], cwd=root, capture_output=True, text=True, check=True
            ).stdout.strip()
            self.assertEqual(staged, "kept.txt")
            # intent_new.txt 不应再残留在 git status 中
            changed_after = [rel for _, rel in run.get_changed_files(root)]
            self.assertEqual(changed_after, ["kept.txt"])

    def test_ollama_parse_error_whitelist_and_max_steps_exit_125(self):
        # 1) 截断 JSON 不再静默变 {}，而是返回 __parse_error__
        trunc_msg = {
            "role": "assistant",
            "tool_calls": [{
                "id": "call_cut",
                "type": "function",
                "function": {"name": "write_file", "arguments": '{"path": "big.ts", "content": "' + ("a" * 6200)},
            }],
        }
        calls = run._extract_ollama_tool_calls(trunc_msg)
        self.assertEqual(len(calls), 1)
        self.assertIn("__parse_error__", calls[0][2])
        self.assertIn("append=true", calls[0][2]["__parse_error__"])

        # 2) Ollama 白名单拦截 + 耗尽步数返回 125
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            subprocess.run(["git", "init", "-q"], cwd=root, check=True)
            cmd = ["deepseek", "--base-url", "http://127.0.0.1:11434/v1", "--api-key", "ollama", "--prompt", "{prompt}"]
            stream_side = [
                {
                    "choices": [{"message": {
                        "role": "assistant",
                        "content": "",
                        "tool_calls": [{
                            "id": "c1", "type": "function",
                            "function": {"name": "write_file", "arguments": {"path": "forbidden.txt", "content": "nope"}},
                        }],
                    }}],
                    "usage": {"prompt_tokens": 10, "completion_tokens": 5},
                },
                {
                    "choices": [{"message": {
                        "role": "assistant",
                        "content": "",
                        "tool_calls": [{
                            "id": "c2", "type": "function",
                            "function": {"name": "write_file", "arguments": {"path": "allowed.txt", "content": "ok\n"}},
                        }],
                    }}],
                    "usage": {"prompt_tokens": 10, "completion_tokens": 5},
                },
                {
                    "choices": [{"message": {"role": "assistant", "content": "done"}}],
                    "usage": {"prompt_tokens": 10, "completion_tokens": 5},
                },
            ]
            with patch.object(run, "_ollama_stream_chat", side_effect=stream_side):
                code, _txt, _err = run._ollama_coding_agent(
                    cmd, "写文件", root, "L3-code", "T-OLL", 8, root, "qwen2.5-coder:14b",
                    allowed_files=["allowed.txt"],
                )
            self.assertEqual(code, 0)
            self.assertFalse((root / "forbidden.txt").exists())
            self.assertEqual((root / "allowed.txt").read_text(encoding="utf-8"), "ok\n")

            # 3) 重复失败调用触发截停 -> 返回 125（非 0）
            loop_resp = {
                "choices": [{"message": {
                    "role": "assistant",
                    "content": "",
                    "tool_calls": [{
                        "id": "c_loop", "type": "function",
                        "function": {"name": "edit_file", "arguments": {"path": "allowed.txt", "target": "MISSING", "replacement": "X"}},
                    }],
                }}],
                "usage": {"prompt_tokens": 10, "completion_tokens": 5},
            }
            with patch.object(run, "_ollama_stream_chat", return_value=loop_resp):
                code2, txt2, err2 = run._ollama_coding_agent(
                    cmd, "循环失败", root, "L3-code", "T-OLL-LOOP", 8, root, "qwen2.5-coder:14b",
                    allowed_files=["allowed.txt"],
                )
            self.assertEqual(code2, 125)
            self.assertIn("max steps", err2)
            self.assertIn("[Guard Summary]", txt2)

    def test_append_newline_seam_in_scope_oos_and_big_file_hint(self):
        import warnings

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            p = root / "chunk.ts"
            p.write_text("export const a = 1;", encoding="utf-8")  # 无末尾换行
            run._append_file_content(p, "export const b = 2;\n")
            self.assertEqual(p.read_text(encoding="utf-8"), "export const a = 1;\nexport const b = 2;\n")
            # 已有末尾换行时不再多插空行
            run._append_file_content(p, "export const c = 3;\n")
            self.assertEqual(
                p.read_text(encoding="utf-8"),
                "export const a = 1;\nexport const b = 2;\nexport const c = 3;\n",
            )

            # big_file_hint 不泄漏未关闭文件句柄（零 ResourceWarning）
            big = root / "big.ts"
            big.write_text("const x = 1;\n" * 900, encoding="utf-8")
            with warnings.catch_warnings(record=True) as caught:
                warnings.simplefilter("always", ResourceWarning)
                hint = run.big_file_hint(root, {"files": ["big.ts"]})
            self.assertIn("big.ts(900 行)", hint)
            res_warns = [w for w in caught if issubclass(w.category, ResourceWarning)]
            self.assertEqual(res_warns, [])

        # 0-Token 白名单内误报拦截
        self.assertEqual(
            run._oos_report_only_mentions_allowed_files(
                "BLOCKED_OUT_OF_SCOPE: 需要修改 src/foo.ts 修复类型错误",
                ["src/foo.ts", "src/bar.ts"],
            ),
            ["src/foo.ts"],
        )
        # 提及白名单外文件 -> 不拦截，放行给协调员
        self.assertEqual(
            run._oos_report_only_mentions_allowed_files(
                "BLOCKED_OUT_OF_SCOPE: 需要修改 src/foo.ts 和 src/outside.ts",
                ["src/foo.ts"],
            ),
            [],
        )
        # 提及依赖/环境关键词 -> 保守放行给协调员
        self.assertEqual(
            run._oos_report_only_mentions_allowed_files(
                "BLOCKED_OUT_OF_SCOPE: src/foo.ts 依赖 package.json 中缺失依赖",
                ["src/foo.ts"],
            ),
            [],
        )

    def test_job_manager_kills_entire_process_group(self):
        import os
        import time
        import web

        jm = web.JobManager()
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pid_file = root / "child.pid"
            # 用 Popen 模拟 JobManager 启动带孙子进程的任务
            script = (
                f"import subprocess, time, pathlib; "
                f"p = subprocess.Popen(['sleep', '30']); "
                f"pathlib.Path({str(pid_file)!r}).write_text(str(p.pid)); "
                f"time.sleep(30)"
            )
            with jm._lock:
                jm.status = "running"
                jm.action = "exec"
                jm.proc = subprocess.Popen(
                    [sys.executable, "-c", script],
                    cwd=str(root),
                    stdout=subprocess.PIPE,
                    stderr=subprocess.STDOUT,
                    text=True,
                    start_new_session=(os.name != "nt"),
                )
            for _ in range(40):
                if pid_file.exists():
                    break
                time.sleep(0.05)
            self.assertTrue(pid_file.exists())
            grandchild_pid = int(pid_file.read_text().strip())

            self.assertTrue(jm.stop())
            if jm.proc and jm.proc.stdout:
                jm.proc.stdout.close()
            time.sleep(0.2)
            # 确认孙子进程也被进程组终止清理干净
            alive = True
            try:
                os.kill(grandchild_pid, 0)
            except ProcessLookupError:
                alive = False
            except PermissionError:
                alive = True
            self.assertFalse(alive, f"孙子进程 {grandchild_pid} 未随 JobManager.stop() 进程组一起清理！")

    def test_hot_restart_refuses_409_when_job_running_unless_forced(self):
        import web

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            handler_cls = web.make_handler(root)
            h = object.__new__(handler_cls)
            h.path = "/api/server/restart"
            sent = []
            h._read_json = lambda: {"dir": str(root)}
            h._send_json = lambda payload, status=200: sent.append((int(status), payload))
            with patch.object(web.JOBS, "is_running", return_value=True), patch.object(web.JOBS, "action", "exec"):
                h.do_POST()
            self.assertEqual(len(sent), 1)
            status, data = sent[0]
            self.assertEqual(status, 409)
            self.assertTrue(data.get("busy"))
            self.assertEqual(data.get("action"), "exec")

    def test_l2_direct_fix_scopes_verify_cmd_without_name_error(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            subprocess.run(["git", "init", "-q"], cwd=root, check=True)
            (root / "package.json").write_text(
                json.dumps({"scripts": {"lint": "eslint .", "check": "tsc -b"}}),
                encoding="utf-8",
            )
            (root / "src").mkdir()
            (root / "src" / "Page.tsx").write_text("export const P = () => null;\n", encoding="utf-8")
            task = {
                "id": "T11",
                "title": "修复词库列表",
                "files": ["src/Page.tsx"],
                "verify_cmd": "pnpm run check && pnpm run lint",
                "criteria": "展示错误态与重试按钮",
                "attempt_history": [{"stage": "l2_review"}],
            }
            captured_prompts = []

            def _fake_run_cli(cmd, prompt, **kwargs):
                captured_prompts.append(prompt)
                return 0, "ok", ""

            with patch.object(run, "run_cli", side_effect=_fake_run_cli):
                ok = run.l2_direct_fix(root, dict(run.DEFAULT_CONFIG), task, "L2 内容验收未通过：请补错误态")
            self.assertTrue(ok)
            self.assertEqual(len(captured_prompts), 1)
            self.assertIn("pnpm exec eslint src/Page.tsx", captured_prompts[0])

    def test_no_undefined_names_in_run_and_web_ast(self):
        """静态 AST 巡检：杜绝 run.py / web.py 中出现未定义变量导致的运行时 NameError。"""
        import ast
        import builtins

        builtin_names = set(dir(builtins)) | {
            "__file__", "__name__", "__doc__", "__package__", "__spec__", "__annotations__",
        }

        def _collect_scope_defs(stmts):
            defs = set()

            def _walk(node):
                if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                    defs.add(node.name)
                    return
                if isinstance(node, (ast.ListComp, ast.SetComp, ast.DictComp, ast.GeneratorExp, ast.Lambda)):
                    return
                if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Store):
                    defs.add(node.id)
                elif isinstance(node, ast.ExceptHandler) and node.name:
                    defs.add(node.name)
                elif isinstance(node, ast.Import):
                    for a in node.names:
                        defs.add(a.asname or a.name.split(".")[0])
                elif isinstance(node, ast.ImportFrom):
                    for a in node.names:
                        defs.add(a.asname or a.name)
                for child in ast.iter_child_nodes(node):
                    _walk(child)

            for s in stmts:
                _walk(s)
            return defs

        repo_root = Path(__file__).resolve().parent.parent
        for rel in ("run.py", "web.py"):
            src = (repo_root / rel).read_text(encoding="utf-8")
            tree = ast.parse(src, filename=rel)
            mod_defs = set(builtin_names) | _collect_scope_defs(tree.body)
            undef = []

            def _check(node, visible):
                if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    for d in node.decorator_list:
                        _check(d, visible)
                    for d in node.args.defaults + [x for x in node.args.kw_defaults if x]:
                        _check(d, visible)
                    local = set(visible) | _collect_scope_defs(node.body)
                    for a in node.args.posonlyargs + node.args.args + node.args.kwonlyargs:
                        local.add(a.arg)
                    if node.args.vararg:
                        local.add(node.args.vararg.arg)
                    if node.args.kwarg:
                        local.add(node.args.kwarg.arg)
                    for s in node.body:
                        _check(s, local)
                elif isinstance(node, ast.ClassDef):
                    for b in node.bases:
                        _check(b, visible)
                    local = set(visible) | _collect_scope_defs(node.body)
                    for s in node.body:
                        _check(s, local)
                elif isinstance(node, ast.Lambda):
                    local = set(visible)
                    for a in node.args.posonlyargs + node.args.args + node.args.kwonlyargs:
                        local.add(a.arg)
                    if node.args.vararg:
                        local.add(node.args.vararg.arg)
                    if node.args.kwarg:
                        local.add(node.args.kwarg.arg)
                    _check(node.body, local)
                elif isinstance(node, (ast.ListComp, ast.SetComp, ast.DictComp, ast.GeneratorExp)):
                    local = set(visible)
                    for gen in node.generators:
                        _check(gen.iter, local)
                        for n in ast.walk(gen.target):
                            if isinstance(n, ast.Name) and isinstance(n.ctx, ast.Store):
                                local.add(n.id)
                        for cond in gen.ifs:
                            _check(cond, local)
                    if isinstance(node, ast.DictComp):
                        _check(node.key, local)
                        _check(node.value, local)
                    else:
                        _check(node.elt, local)
                elif isinstance(node, ast.Name) and isinstance(node.ctx, ast.Load):
                    if node.id not in visible:
                        undef.append((node.lineno, node.id))
                else:
                    for child in ast.iter_child_nodes(node):
                        _check(child, visible)

            for s in tree.body:
                _check(s, mod_defs)
            self.assertEqual(undef, [], f"{rel} 存在未定义标识符：{undef}")

    def test_auto_adapt_default_roles_and_chrome_extension_run_guide(self):
        # 1) 未保存全局配队且本机只装了 agy、未装 kimi -> 自动把 l2/final_review/l3_kimi 适配到 agy
        empty_creds = {"api_keys": {}, "cli_paths": {}, "ollama": {}, "default_profile": {}}
        with (
            patch.object(run, "load_global_credentials", return_value=empty_creds),
            patch.object(run, "resolve_cli_binary", side_effect=lambda b: "/usr/local/bin/agy" if b == "agy" else None),
            patch.object(run, "_resolve_provider_effective_credentials", return_value=("", "", "none")),
        ):
            adapted = run.apply_global_defaults_to_config(run.DEFAULT_CONFIG)
        self.assertEqual(adapted["l1_cmd"][0], "agy")
        self.assertEqual(adapted["l2_cmd"][0], "agy")
        self.assertEqual(adapted["final_review_cmd"][0], "agy")
        self.assertEqual(adapted["l3_kimi_cmd"][0], "agy")

        # 2) 零 CLI 仅填 DeepSeek Key -> 自动适配全部角色到零 CLI DeepSeek
        with (
            patch.object(run, "load_global_credentials", return_value=empty_creds),
            patch.object(run, "resolve_cli_binary", return_value=None),
            patch.object(run, "_resolve_provider_effective_credentials", return_value=("sk-ds", "https://api.deepseek.com/v1", "studio")),
        ):
            adapted_ds = run.apply_global_defaults_to_config(run.DEFAULT_CONFIG)
        self.assertEqual(adapted_ds["l1_cmd"][0], "deepseek")
        self.assertEqual(adapted_ds["l2_cmd"][0], "deepseek")
        self.assertEqual(adapted_ds["final_review_cmd"][0], "deepseek")

        # 3) Chrome 扩展 manifest.json 自动识别交付指南并可同步到 README.md
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "manifest.json").write_text(json.dumps({"manifest_version": 3, "name": "QuickClip"}), encoding="utf-8")
            guide = run.detect_run_guide(root)
            self.assertEqual(guide["app_type"], "extension")
            self.assertIn("chrome://extensions/", guide["summary"])
            changed, _msg = run.sync_readme_run_section(root, guide, force=True)
            self.assertTrue(changed)
            self.assertIn("chrome://extensions/", (root / "README.md").read_text(encoding="utf-8"))

    def test_ui_english_i18n_completeness(self):
        import re
        import shutil
        import subprocess
        from html.parser import HTMLParser

        ui_path = Path(__file__).resolve().parent.parent / "ui" / "index.html"
        src = ui_path.read_text(encoding="utf-8")
        cjk_re = re.compile(r"[\u4e00-\u9fff]")

        m_i18n = re.search(r"const I18N = (\{[\s\S]*?\n\});", src)
        self.assertIsNotNone(m_i18n, "ui/index.html 缺少 const I18N 定义")

        node_bin = shutil.which("node")
        if node_bin:
            res = subprocess.run(
                [node_bin, "-e", f"const I18N = {m_i18n.group(1)}; console.log(JSON.stringify(I18N));"],
                capture_output=True,
                text=True,
                check=True,
            )
            i18n = json.loads(res.stdout)
            zh_keys = set(i18n["zh"].keys())
            en_keys = set(i18n["en"].keys())
            self.assertEqual(zh_keys - en_keys, set(), f"仅在 I18N.zh 中的 key: {sorted(zh_keys - en_keys)}")
            self.assertEqual(en_keys - zh_keys, set(), f"仅在 I18N.en 中的 key: {sorted(en_keys - zh_keys)}")

            leaked_cjk = {
                k: v for k, v in i18n["en"].items()
                if cjk_re.search(str(v)) and k != "set_lang_title"
            }
            self.assertEqual(leaked_cjk, {}, f"I18N.en 含未翻译中文: {leaked_cjk}")
        else:
            zh_keys = en_keys = set()

        body_start = src.index("<body")
        script_start = src.index("<script>", body_start)
        body_html = src[body_start:script_start]
        body_start_line = src[:body_start].count("\n") + 1

        if zh_keys:
            for attr in ("data-i18n", "data-i18n-ph", "data-i18n-title", "data-i18n-html"):
                for m in re.finditer(rf'{attr}="([^"]+)"', body_html):
                    key = m.group(1)
                    self.assertIn(key, zh_keys, f"HTML 引用了缺失的 {attr}={key!r}")
                    self.assertIn(key, en_keys, f"HTML 引用了缺失英文的 {attr}={key!r}")

            for key in sorted(set(re.findall(r'\bt\(["\']([a-zA-Z0-9_]+)["\']\)', src[m_i18n.end():]))):
                self.assertIn(key, zh_keys, f"JS t({key!r}) 缺失于 I18N.zh")
                self.assertIn(key, en_keys, f"JS t({key!r}) 缺失于 I18N.en")

        class _StaticI18nAudit(HTMLParser):
            def __init__(self):
                super().__init__()
                self.stack = []
                self.issues = []

            def handle_starttag(self, tag, attrs):
                ad = dict(attrs)
                ln = self.getpos()[0] + body_start_line - 1
                if "placeholder" in ad and cjk_re.search(ad["placeholder"] or "") and "data-i18n-ph" not in ad:
                    self.issues.append(f"L{ln}: <{tag}> placeholder missing data-i18n-ph")
                if "title" in ad and cjk_re.search(ad["title"] or "") and "data-i18n-title" not in ad:
                    self.issues.append(f"L{ln}: <{tag}> title missing data-i18n-title")
                has_i18n = ("data-i18n" in ad) or ("data-i18n-html" in ad) or ad.get("id") == "lang-zh"
                if tag not in ("input", "br", "hr", "img", "meta", "link"):
                    self.stack.append((tag, has_i18n))

            def handle_endtag(self, tag):
                for i in range(len(self.stack) - 1, -1, -1):
                    if self.stack[i][0] == tag:
                        self.stack = self.stack[:i]
                        break

            def handle_data(self, data):
                txt = data.strip()
                if not txt or not cjk_re.search(txt):
                    return
                if any(item[1] for item in self.stack):
                    return
                ln = self.getpos()[0] + body_start_line - 1
                self.issues.append(f"L{ln}: untranslated static text {txt[:40]!r}")

        parser = _StaticI18nAudit()
        parser.feed(body_html)
        self.assertEqual(parser.issues, [], f"发现未接入 data-i18n 的静态中文元素: {parser.issues[:10]}")


if __name__ == "__main__":
    unittest.main()
