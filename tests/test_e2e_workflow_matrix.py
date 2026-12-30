"""端到端全流程工作流仿真矩阵（0 元离线自动试车场）：
使用真实临时 Git 仓库 + 真实 execute_all() / quick_fix() / 真实门禁 / 真实 Git 提交与回滚，
仅在模型 HTTP/CLI 边界注入脚本化假模型，在几秒内全自动演练 5 种常见用户项目形态与 9 条关键状态机分支。
"""

from __future__ import annotations

import copy
import json
import os
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import run


def _git(cwd: Path, *args: str) -> str:
    res = subprocess.run(
        ["git", *args],
        cwd=str(cwd),
        capture_output=True,
        text=True,
        check=True,
    )
    return res.stdout.strip()


def _init_project_repo(
    root: Path,
    files: dict[str, str],
    *,
    tasks: list[dict],
    cfg_overrides: dict | None = None,
    spec_text: str = "# 项目规格书\n- 核心功能：计算模块\n- 硬性约束：严禁改动无关文件\n",
) -> dict:
    """初始化真实 Git 项目、切到独立工作分支，并落盘 .ai/config.json、spec.md、tasks.json。"""
    _git(root, "init", "-q")
    _git(root, "config", "user.email", "aiteam-e2e@example.com")
    _git(root, "config", "user.name", "AI Team E2E")
    for rel, content in files.items():
        p = root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(content, encoding="utf-8")
    _git(root, "add", ".")
    _git(root, "commit", "-q", "-m", "chore: initial commit")
    # 切到非受保护工作分支，模拟真实 aiteam exec 场景
    _git(root, "checkout", "-q", "-b", "aiteam/e2e-test")

    cfg = run.normalize_l3_config(copy.deepcopy(run.DEFAULT_CONFIG))
    cfg["stacks"] = ["python"]
    cfg["verify_cmd"] = f"{sys.executable} -m unittest discover -s . -p 'test_*.py'"
    cfg["lint_cmd"] = ""
    cfg["auto_branch"] = False
    cfg["github_auto_push"] = False
    cfg["github_auto_pr"] = False
    cfg["max_retries"] = 6
    cfg["browser_inspect"] = {**cfg.get("browser_inspect", {}), "enabled": False}
    if cfg_overrides:
        cfg.update(cfg_overrides)
        cfg = run.normalize_l3_config(cfg)

    run.ensure_git_exclude(root)
    paths = run.ai_paths(root)
    paths["dir"].mkdir(parents=True, exist_ok=True)
    run.save_config(root, cfg)
    paths["spec"].write_text(spec_text, encoding="utf-8")
    paths["memory"].write_text("# 项目避坑铁律\n\n## Project Lessons\n", encoding="utf-8")
    run.save_tasks(root, tasks)
    return cfg


def _load_tasks(root: Path) -> list[dict]:
    return json.loads(run.ai_paths(root)["tasks"].read_text(encoding="utf-8"))


class _FakeHTTPResp:
    def __init__(self, payload: dict):
        self._raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")

    def read(self) -> bytes:
        return self._raw

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False


class EndToEndWorkflowMatrixTests(unittest.TestCase):
    """覆盖 5 种真实项目形态 × 9 条核心工作流分支的端到端测试。"""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        # 在无外部 CLI 的 CI/沙盒环境中跳过外部二进制探测，保留全部真实工作流门禁与 Git 校验
        p_pf = patch.object(run, "preflight_check_models", side_effect=lambda _r, cfg, *_a, **_kw: cfg)
        p_pf.start()
        self.addCleanup(p_pf.stop)

    def test_e2e_01_new_python_repo_happy_path_commits_cleanly(self):
        """场景 1（从 0 新建项目 · 首轮全绿）：L3 编码 -> 边界 -> 单测 -> R 审查 -> L2 验收 -> 真实 Git 提交。"""
        task = {
            "id": "T1",
            "title": "实现加法函数与单元测试",
            "files": ["calc.py", "test_calc.py"],
            "verify_cmd": f"{sys.executable} -m unittest test_calc.py",
            "criteria": "add(a, b) 返回两数之和且单测通过",
            "status": "pending",
        }
        _init_project_repo(self.root, {"README.md": "# demo\n"}, tasks=[task])
        called_roles = []

        def fake_direct_json(root, cfg, cmd, prompt, role, task_id, *a, **kw):
            called_roles.append(role)
            if role.startswith("R-review"):
                return 0, json.dumps({"approved": True, "reason": "代码清晰，逻辑正确"}), ""
            return None

        def fake_run_cli(cmd, prompt, cwd, role, task_id="-", **kw):
            called_roles.append(role)
            if role.startswith("L3"):
                (cwd / "calc.py").write_text("def add(a, b):\n    return a + b\n", encoding="utf-8")
                (cwd / "test_calc.py").write_text(
                    "import unittest\nfrom calc import add\n\n"
                    "class T(unittest.TestCase):\n"
                    "    def test_add(self):\n"
                    "        self.assertEqual(add(2, 3), 5)\n",
                    encoding="utf-8",
                )
                return 0, "已完成 calc.py 与 test_calc.py", ""
            if role == "L2-review":
                return 0, json.dumps({"approved": True, "reason": "完全符合验收标准", "lesson": ""}), ""
            raise AssertionError(f"未预期角色调用: {role}")

        with (
            patch.object(run, "_direct_json_chat", side_effect=fake_direct_json),
            patch.object(run, "run_cli", side_effect=fake_run_cli),
        ):
            run.execute_all(self.root, only_task="T1")

        tasks = _load_tasks(self.root)
        self.assertEqual(tasks[0]["status"], "done")
        self.assertEqual(run.get_changed_files(self.root), [])
        self.assertIsNone(run.load_checkpoint(self.root))
        log_msg = _git(self.root, "log", "-1", "--pretty=%s")
        self.assertIn("T1", log_msg)
        self.assertIn("R-review", called_roles)
        self.assertIn("L2-review", called_roles)

    def test_e2e_02_verify_fail_retries_l3_then_passes_and_commits(self):
        """场景 2（单测失败自动打回修好）：第 1 轮写错被真实单测拦截 -> 第 2 轮根据报错修好并提交。"""
        task = {
            "id": "T2",
            "title": "实现乘法函数",
            "files": ["calc.py", "test_calc.py"],
            "verify_cmd": f"{sys.executable} -m unittest test_calc.py",
            "criteria": "mul(a, b) 返回两数之积",
            "status": "pending",
        }
        _init_project_repo(self.root, {"README.md": "# demo\n"}, tasks=[task])
        l3_calls = []

        def fake_direct_json(root, cfg, cmd, prompt, role, task_id, *a, **kw):
            if role.startswith("R-review"):
                return 0, json.dumps({"approved": True, "reason": "通过"}), ""
            return None

        def fake_run_cli(cmd, prompt, cwd, role, task_id="-", **kw):
            if role.startswith("L3"):
                l3_calls.append(prompt)
                if len(l3_calls) == 1:
                    (cwd / "calc.py").write_text("def mul(a, b):\n    return a + b  # bug\n", encoding="utf-8")
                    (cwd / "test_calc.py").write_text(
                        "import unittest\nfrom calc import mul\n\n"
                        "class T(unittest.TestCase):\n"
                        "    def test_mul(self):\n"
                        "        self.assertEqual(mul(3, 4), 12)\n",
                        encoding="utf-8",
                    )
                else:
                    # 确认真实单测报错日志已喂给第 2 轮 L3
                    self.assertIn("7 != 12", prompt)
                    (cwd / "calc.py").write_text("def mul(a, b):\n    return a * b\n", encoding="utf-8")
                return 0, "已修改 calc.py", ""
            if role == "L2-review":
                return 0, json.dumps({"approved": True, "reason": "通过", "lesson": ""}), ""
            raise AssertionError(f"未预期角色调用: {role}")

        with (
            patch.object(run, "_direct_json_chat", side_effect=fake_direct_json),
            patch.object(run, "run_cli", side_effect=fake_run_cli),
        ):
            run.execute_all(self.root, only_task="T2")

        self.assertEqual(len(l3_calls), 2)
        self.assertEqual(_load_tasks(self.root)[0]["status"], "done")
        self.assertIn("a * b", (self.root / "calc.py").read_text(encoding="utf-8"))

    def test_e2e_03_out_of_whitelist_partial_rollback_preserves_legal_edit(self):
        """场景 3（越界精准局部回滚）：L3 同时改了合法文件和越界文件 -> 只撤回越界文件，保住合法改动 1 轮过关。"""
        task = {
            "id": "T3",
            "title": "只改白名单内文件",
            "files": ["calc.py"],
            "verify_cmd": f"{sys.executable} -m unittest test_calc.py",
            "criteria": "返回 42 且不改动 README.md",
            "status": "pending",
        }
        _init_project_repo(
            self.root,
            {
                "README.md": "# original readme\n",
                "calc.py": "def answer():\n    return 0\n",
                "test_calc.py": (
                    "import unittest\nfrom calc import answer\n\n"
                    "class T(unittest.TestCase):\n"
                    "    def test_ans(self):\n"
                    "        self.assertEqual(answer(), 42)\n"
                ),
            },
            tasks=[task],
        )

        def fake_direct_json(root, cfg, cmd, prompt, role, task_id, *a, **kw):
            if role.startswith("R-review"):
                return 0, json.dumps({"approved": True, "reason": "通过"}), ""
            return None

        def fake_run_cli(cmd, prompt, cwd, role, task_id="-", **kw):
            if role.startswith("L3"):
                # 合法改动 + 3 种越界改动（已跟踪、未跟踪、临时文件）
                (cwd / "calc.py").write_text("def answer():\n    return 42\n", encoding="utf-8")
                (cwd / "README.md").write_text("# hijacked!\n", encoding="utf-8")
                (cwd / "illegal_new.py").write_text("x = 1\n", encoding="utf-8")
                (cwd / "tmp_debug.tmp").write_text("scratch\n", encoding="utf-8")
                return 0, "done", ""
            if role == "L2-review":
                return 0, json.dumps({"approved": True, "reason": "通过", "lesson": ""}), ""
            raise AssertionError(f"未预期角色调用: {role}")

        with (
            patch.object(run, "_direct_json_chat", side_effect=fake_direct_json),
            patch.object(run, "run_cli", side_effect=fake_run_cli),
        ):
            run.execute_all(self.root, only_task="T3")

        self.assertEqual(_load_tasks(self.root)[0]["status"], "done")
        # 越界文件被彻底还原/删除，合法改动成功入库
        self.assertEqual((self.root / "README.md").read_text(encoding="utf-8"), "# original readme\n")
        self.assertFalse((self.root / "illegal_new.py").exists())
        self.assertFalse((self.root / "tmp_debug.tmp").exists())
        committed_files = _git(self.root, "diff-tree", "--no-commit-id", "--name-only", "-r", "HEAD").splitlines()
        self.assertEqual(committed_files, ["calc.py"])

    def test_e2e_04_legacy_repo_with_preexisting_lint_errors_and_new_error_guard(self):
        """场景 4（带历史 Lint 旧债的存量老项目）：忽略未改动的旧文件报错，但本次改动引入新 Lint 报错仍必须拦截。"""
        # 用真实可执行假 eslint 脚本：只要传入的文件含 BAD_LINT 就返回 1（含历史 legacy_bad.ts）
        fake_eslint = (
            "#!/bin/sh\n"
            "for f in \"$@\"; do\n"
            "  if [ \"$f\" = \".\" ]; then\n"
            "    echo \"src/legacy_bad.ts:1:1 error Unexpected any\"\n"
            "    exit 1\n"
            "  fi\n"
            "  if [ -f \"$f\" ] && grep -q 'BAD_LINT' \"$f\"; then\n"
            "    echo \"$f:1:1 error BAD_LINT detected\"\n"
            "    exit 1\n"
            "  fi\n"
            "done\n"
            "exit 0\n"
        )
        task = {
            "id": "T4",
            "title": "在带历史旧债的老仓库中修改功能文件",
            "files": ["src/feature.ts"],
            "verify_cmd": "npx eslint .",
            "criteria": "feature.ts 无 Lint 报错且导出 ok=true",
            "status": "pending",
        }
        _init_project_repo(
            self.root,
            {
                "package.json": json.dumps({"scripts": {"lint": "eslint ."}}),
                "src/legacy_bad.ts": "export const old: any = 'BAD_LINT';\n",
                "src/feature.ts": "export const ok = false;\n",
            },
            tasks=[task],
            cfg_overrides={"stacks": ["typescript"], "lint_cmd": "npx eslint .", "verify_cmd": "npx eslint ."},
        )
        # 安装项目本地假 npx 到 PATH 头部（完全离线、零 npm 依赖）
        bin_dir = self.root / ".test_bin"
        bin_dir.mkdir()
        npx_path = bin_dir / "npx"
        npx_path.write_text(
            "#!/bin/sh\n"
            "if [ \"$1\" = \"eslint\" ]; then shift; exec \"$PWD/.test_bin/eslint\" \"$@\"; fi\n"
            "exit 0\n",
            encoding="utf-8",
        )
        eslint_path = bin_dir / "eslint"
        eslint_path.write_text(fake_eslint, encoding="utf-8")
        npx_path.chmod(npx_path.stat().st_mode | stat.S_IXUSR)
        eslint_path.chmod(eslint_path.stat().st_mode | stat.S_IXUSR)
        # 将 .test_bin 写入 .git/info/exclude 避免干扰 git status
        with (self.root / ".git" / "info" / "exclude").open("a", encoding="utf-8") as ef:
            ef.write("\n.test_bin/\n")

        l3_round = {"n": 0}

        def fake_direct_json(root, cfg, cmd, prompt, role, task_id, *a, **kw):
            if role.startswith("R-review"):
                return 0, json.dumps({"approved": True, "reason": "通过"}), ""
            return None

        def fake_run_cli(cmd, prompt, cwd, role, task_id="-", **kw):
            if role.startswith("L3"):
                l3_round["n"] += 1
                if l3_round["n"] == 1:
                    # 第 1 轮自己引入 BAD_LINT -> 必须被增量 Lint 拦截！
                    (cwd / "src/feature.ts").write_text("export const ok = 'BAD_LINT';\n", encoding="utf-8")
                else:
                    # 第 2 轮修干净 -> 即使 legacy_bad.ts 仍有 BAD_LINT，增量 Lint 也必须放行！
                    (cwd / "src/feature.ts").write_text("export const ok = true;\n", encoding="utf-8")
                return 0, "updated feature.ts", ""
            if role == "L2-review":
                return 0, json.dumps({"approved": True, "reason": "通过", "lesson": ""}), ""
            raise AssertionError(f"未预期角色调用: {role}")

        env_patch = {"PATH": f"{bin_dir}:{os.environ.get('PATH', '')}"}
        with (
            patch.dict(os.environ, env_patch),
            patch.object(run, "_direct_json_chat", side_effect=fake_direct_json),
            patch.object(run, "run_cli", side_effect=fake_run_cli),
        ):
            run.execute_all(self.root, only_task="T4")

        self.assertEqual(l3_round["n"], 2, "第 1 轮自身新报错必须被打回，第 2 轮忽略历史旧债通过")
        self.assertEqual(_load_tasks(self.root)[0]["status"], "done")
        # 确认未动的存量旧文件原封不动
        self.assertIn("BAD_LINT", (self.root / "src/legacy_bad.ts").read_text(encoding="utf-8"))

    def test_e2e_05_native_deepseek_8k_truncation_recovers_via_append_end_to_end(self):
        """场景 5（超长文件 8K 截断 + 原生 DeepSeek 引擎全链路）：截断后自动分段 append 续写并提交。"""
        task = {
            "id": "T5",
            "title": "写入大模块并跑通单测",
            "files": ["big_mod.py"],
            "verify_cmd": f"{sys.executable} -m unittest test_big.py",
            "criteria": "导出 part_one 与 part_two",
            "status": "pending",
        }
        _init_project_repo(
            self.root,
            {
                "test_big.py": (
                    "import unittest\nimport big_mod\n\n"
                    "class T(unittest.TestCase):\n"
                    "    def test_parts(self):\n"
                    "        self.assertEqual(big_mod.part_one(), 1)\n"
                    "        self.assertEqual(big_mod.part_two(), 2)\n"
                )
            },
            tasks=[task],
            cfg_overrides={"use_native_deepseek_agent": True},
        )
        # 模拟 DeepSeek API：第 1 步截断 JSON -> 第 2 步写前半段（故意不带结尾换行）-> 第 3 步 append 后半段 -> 第 4 步收尾
        api_resps = [
            {
                "choices": [{
                    "finish_reason": "length",
                    "message": {
                        "content": "",
                        "tool_calls": [{
                            "id": "tc_1", "type": "function",
                            "function": {"name": "write_file", "arguments": '{"path": "big_mod.py", "content": "' + ("x" * 6400)},
                        }],
                    },
                }],
                "usage": {"prompt_tokens": 500, "completion_tokens": 8192},
            },
            {
                "choices": [{
                    "finish_reason": "tool_calls",
                    "message": {
                        "content": "",
                        "tool_calls": [{
                            "id": "tc_2", "type": "function",
                            "function": {"name": "write_file", "arguments": json.dumps({"path": "big_mod.py", "content": "def part_one():\n    return 1"})},
                        }],
                    },
                }],
                "usage": {"prompt_tokens": 600, "completion_tokens": 80},
            },
            {
                "choices": [{
                    "finish_reason": "tool_calls",
                    "message": {
                        "content": "",
                        "tool_calls": [{
                            "id": "tc_3", "type": "function",
                            "function": {"name": "write_file", "arguments": json.dumps({"path": "big_mod.py", "content": "def part_two():\n    return 2\n", "append": True})},
                        }],
                    },
                }],
                "usage": {"prompt_tokens": 700, "completion_tokens": 80},
            },
            {
                "choices": [{
                    "finish_reason": "stop",
                    "message": {"content": "已分段完成 big_mod.py"},
                }],
                "usage": {"prompt_tokens": 750, "completion_tokens": 30},
            },
        ]
        seen_obs = []

        def fake_urlopen(req, timeout=30):
            body = json.loads(req.data.decode("utf-8"))
            for m in body.get("messages") or []:
                if m.get("role") == "tool":
                    seen_obs.append(m.get("content", ""))
            return _FakeHTTPResp(api_resps.pop(0))

        orig_run_cli = run.run_cli

        def routed_run_cli(cmd, prompt, cwd, role, task_id="-", **kw):
            if role == "L2-review":
                return 0, json.dumps({"approved": True, "reason": "分段代码完整", "lesson": ""}), ""
            return orig_run_cli(cmd, prompt, cwd, role, task_id=task_id, **kw)

        with (
            patch.object(run, "_resolve_deepseek_direct_credentials", return_value=("sk-e2e", "https://api.deepseek.com/v1")),
            patch("urllib.request.urlopen", side_effect=fake_urlopen),
            patch.object(run, "_direct_json_chat", return_value=(0, json.dumps({"approved": True, "reason": "通过"}), "")),
            patch.object(run, "run_cli", side_effect=routed_run_cli),
        ):
            run.execute_all(self.root, only_task="T5")

        self.assertEqual(_load_tasks(self.root)[0]["status"], "done")
        # 确认第 1 步截断反馈的是 append=true 指导，而不是 path 不能为空
        self.assertTrue(any("append=true" in o for o in seen_obs))
        self.assertFalse(any("path 不能为空" in o for o in seen_obs))
        # 确认拼接处自动补了换行，语法合法
        content = (self.root / "big_mod.py").read_text(encoding="utf-8")
        self.assertIn("return 1\ndef part_two():", content)

    def test_e2e_06_oos_coordinator_expands_whitelist_and_zero_token_in_scope_intercept(self):
        """场景 6（白名单冲突协调员自愈 + 白名单内误报 0-Token 拦截）。"""
        task = {
            "id": "T6",
            "title": "调整主模块并联动辅助函数",
            "files": ["calc.py"],
            "verify_cmd": f"{sys.executable} -m unittest test_calc.py",
            "criteria": "compute() 返回 100",
            "status": "pending",
        }
        _init_project_repo(
            self.root,
            {
                "calc.py": "from helper import base\ndef compute():\n    return base()\n",
                "helper.py": "def base():\n    return 1\n",
                "test_calc.py": (
                    "import unittest\nfrom calc import compute\n\n"
                    "class T(unittest.TestCase):\n"
                    "    def test_c(self):\n"
                    "        self.assertEqual(compute(), 100)\n"
                ),
            },
            tasks=[task],
        )
        coord_calls = []
        l3_calls = {"n": 0}

        def fake_direct_json(root, cfg, cmd, prompt, role, task_id, *a, **kw):
            if role.startswith("R-review"):
                return 0, json.dumps({"approved": True, "reason": "通过"}), ""
            return None

        def fake_run_cli(cmd, prompt, cwd, role, task_id="-", **kw):
            if role.startswith("L3"):
                l3_calls["n"] += 1
                if l3_calls["n"] == 1:
                    # 第 1 轮误报已在白名单里的 calc.py -> 必须被 0-Token 拦截，绝不调协调员！
                    return 126, "BLOCKED_OUT_OF_SCOPE: 需要修改 calc.py 才能通过测试", ""
                if l3_calls["n"] == 2:
                    # 第 2 轮真缺白名单外 helper.py -> 交给协调员扩容
                    return 126, "BLOCKED_OUT_OF_SCOPE: 根因在白名单外文件 helper.py，需扩容修改", ""
                # 第 3 轮扩容后修改 helper.py 与 calc.py
                (cwd / "helper.py").write_text("def base():\n    return 100\n", encoding="utf-8")
                (cwd / "calc.py").write_text("from helper import base\ndef compute():\n    return base()\n", encoding="utf-8")
                return 0, "扩容后已修好", ""
            if role == "Coordinator":
                coord_calls.append(prompt)
                return 0, json.dumps({
                    "kind": "task_conflict",
                    "action": "update_task",
                    "summary": "扩容白名单加入 helper.py",
                    "evidence": ["helper.py 位于仓库根目录且为直接依赖"],
                    "task_patch": {"files": ["calc.py", "helper.py"]},
                    "resume_stage": "gates",
                }), ""
            if role == "L2-review":
                return 0, json.dumps({"approved": True, "reason": "通过", "lesson": ""}), ""
            raise AssertionError(f"未预期角色调用: {role}")

        with (
            patch.object(run, "_direct_json_chat", side_effect=fake_direct_json),
            patch.object(run, "run_cli", side_effect=fake_run_cli),
        ):
            run.execute_all(self.root, only_task="T6")

        self.assertEqual(len(coord_calls), 1, "误报白名单内文件不应调用协调员，真越界才调 1 次")
        tasks = _load_tasks(self.root)
        self.assertEqual(tasks[0]["status"], "done")
        self.assertIn("helper.py", tasks[0]["files"])

    def test_e2e_07_l2_reject_escalates_to_l2_direct_fix_and_independent_kimi_review(self):
        """场景 7（L2 验收连打 2 次 -> 触发真实 l2_direct_fix 接管 -> 强制交独立 Kimi 终审，绝不自写自审）。"""
        task = {
            "id": "T7",
            "title": "修复词库空态与错误态",
            "files": ["calc.py"],
            "verify_cmd": f"{sys.executable} -m unittest test_calc.py",
            "criteria": "返回包含 status 与 items 的结构",
            "status": "pending",
        }
        _init_project_repo(
            self.root,
            {
                "calc.py": "def render_state():\n    return 'empty'\n",
                "test_calc.py": (
                    "import unittest\nfrom calc import render_state\n\n"
                    "class T(unittest.TestCase):\n"
                    "    def test_non_empty(self):\n"
                    "        self.assertTrue(bool(render_state()))\n"
                ),
            },
            tasks=[task],
        )
        events = []

        def fake_direct_json(root, cfg, cmd, prompt, role, task_id, *a, **kw):
            events.append(role)
            if role.startswith("R-review"):
                return 0, json.dumps({"approved": True, "reason": "代码合规"}), ""
            if role == "R-judge":
                # 判定连续两次 L2 打回属于同一根因 -> 立即升级 L2 亲自接管！
                return 0, json.dumps({"same": True, "reason": "同一错误态缺失问题"}), ""
            return None

        def fake_run_cli(cmd, prompt, cwd, role, task_id="-", **kw):
            events.append(role)
            if role.startswith("L3"):
                (cwd / "calc.py").write_text(f"def render_state():\n    return 'draft_{len(events)}'\n", encoding="utf-8")
                return 0, "L3 修改完成", ""
            if role == "L2-review":
                return 0, json.dumps({"approved": False, "reason": "缺少错误态分支", "lesson": ""}), ""
            if role == "L2-fix":
                # 真实 l2_direct_fix 走到这里！改出正确实现
                (cwd / "calc.py").write_text("def render_state():\n    return {'status': 'error', 'retry': True}\n", encoding="utf-8")
                return 0, "L2 已完成精确修复", ""
            if role == "Kimi-review":
                return 0, json.dumps({"approved": True, "reason": "独立终审确认完全达标", "lesson": ""}), ""
            raise AssertionError(f"未预期角色调用: {role}")

        with (
            patch.object(run, "_direct_json_chat", side_effect=fake_direct_json),
            patch.object(run, "run_cli", side_effect=fake_run_cli),
        ):
            run.execute_all(self.root, only_task="T7")

        self.assertEqual(_load_tasks(self.root)[0]["status"], "done")
        self.assertIn("L2-fix", events, "必须真正执行 l2_direct_fix 接管路径")
        self.assertIn("Kimi-review", events, "L2 接管修改后必须交独立 Kimi 终审")
        # 严格校验职责分离：L2-fix 之后绝不能再出现 L2-review 自写自审
        l2_fix_idx = events.index("L2-fix")
        self.assertNotIn("L2-review", events[l2_fix_idx + 1 :])

    def test_e2e_08_checkpoint_resume_skips_recoding_and_commits(self):
        """场景 8（中途强停断点续接）：断点在 gates 且工作区已有合法改动 -> 跳过重复编码直接门禁审查提交。"""
        task = {
            "id": "T8",
            "title": "断点续跑验证",
            "files": ["calc.py"],
            "verify_cmd": f"{sys.executable} -m unittest test_calc.py",
            "criteria": "返回 99",
            "status": "pending",
        }
        _init_project_repo(
            self.root,
            {
                "calc.py": "def val():\n    return 0\n",
                "test_calc.py": (
                    "import unittest\nfrom calc import val\n\n"
                    "class T(unittest.TestCase):\n"
                    "    def test_val(self):\n"
                    "        self.assertEqual(val(), 99)\n"
                ),
            },
            tasks=[task],
        )
        # 模拟上次编码已完成并落盘，停在 gates 阶段
        (self.root / "calc.py").write_text("def val():\n    return 99\n", encoding="utf-8")
        run.save_checkpoint(self.root, "T8", 1, "gates", "L3", "l3_normal")
        called_roles = []

        def fake_direct_json(root, cfg, cmd, prompt, role, task_id, *a, **kw):
            called_roles.append(role)
            if role.startswith("R-review"):
                return 0, json.dumps({"approved": True, "reason": "通过"}), ""
            return None

        def fake_run_cli(cmd, prompt, cwd, role, task_id="-", **kw):
            called_roles.append(role)
            if role == "L2-review":
                return 0, json.dumps({"approved": True, "reason": "通过", "lesson": ""}), ""
            raise AssertionError(f"断点在 gates 不应重新调用编码角色: {role}")

        with (
            patch.object(run, "_direct_json_chat", side_effect=fake_direct_json),
            patch.object(run, "run_cli", side_effect=fake_run_cli),
        ):
            run.execute_all(self.root, only_task="T8", allow_dirty=True)

        self.assertEqual(_load_tasks(self.root)[0]["status"], "done")
        self.assertNotIn("L3-code", called_roles)
        self.assertIn("R-review", called_roles)
        self.assertIn("L2-review", called_roles)
        self.assertIsNone(run.load_checkpoint(self.root))

    def test_e2e_09_quick_fix_env_diagnosis_and_ollama_local_e2e(self):
        """场景 9（快修零改动环境诊断 + 纯本地 Ollama 全流程执行）。"""
        # 9A: quick_fix 零改动环境诊断，不应吞掉 [Guard Summary] 也不应破坏仓库
        _init_project_repo(self.root, {"app.py": "x = 1\n"}, tasks=[])
        diag_out = (
            "[Plan step 1] 我先看一下仓库目录\n"
            "[Guard Summary] 1. 本机 MySQL 缺少 libabsl_base.dylib，属于本机环境问题。\n"
            "2. 仓库源码无需改动。\n"
            "BLOCKED_OUT_OF_SCOPE: 请执行 brew reinstall mysql 修复本机服务。"
        )
        with patch.object(run, "run_cli", return_value=(0, diag_out, "")):
            with self.assertRaises(SystemExit) as cm:
                run.quick_fix(self.root, "排查数据库启动失败", no_review=True, no_commit=True)
        self.assertIn("第 1 轮已定位为本机环境", str(cm.exception))
        flow_json = json.loads((self.root / ".ai" / "tasks" / "quick" / "flow.json").read_text(encoding="utf-8"))
        # 确认流日志完整记录了真实诊断，而不是早期的 "我先看一下仓库目录"
        flow_dump = json.dumps(flow_json, ensure_ascii=False)
        self.assertIn("libabsl_base.dylib", flow_dump)

        # 9B: 纯本地 Ollama 引擎真实跑通 execute_all（含越界拦截 + 合法写盘 + 真实单测 + Git 提交）
        with tempfile.TemporaryDirectory() as tmp2:
            root2 = Path(tmp2)
            task = {
                "id": "T9",
                "title": "本地 Ollama 实现函数",
                "files": ["calc.py"],
                "verify_cmd": f"{sys.executable} -m unittest test_calc.py",
                "criteria": "返回 hello",
                "status": "pending",
            }
            _init_project_repo(
                root2,
                {
                    "README.md": "# keep\n",
                    "test_calc.py": (
                        "import unittest\nfrom calc import greet\n\n"
                        "class T(unittest.TestCase):\n"
                        "    def test_g(self):\n"
                        "        self.assertEqual(greet(), 'hello')\n"
                    ),
                },
                tasks=[task],
                cfg_overrides={"l3_mode": "local"},
            )
            oll_steps = [
                {
                    "choices": [{"message": {
                        "role": "assistant", "content": "",
                        "tool_calls": [{
                            "id": "o1", "type": "function",
                            "function": {"name": "write_file", "arguments": {"path": "README.md", "content": "hack"}},
                        }],
                    }}],
                    "usage": {"prompt_tokens": 50, "completion_tokens": 10},
                },
                {
                    "choices": [{"message": {
                        "role": "assistant", "content": "",
                        "tool_calls": [{
                            "id": "o2", "type": "function",
                            "function": {"name": "write_file", "arguments": {"path": "calc.py", "content": "def greet():\n    return 'hello'\n"}},
                        }],
                    }}],
                    "usage": {"prompt_tokens": 60, "completion_tokens": 15},
                },
                {
                    "choices": [{"message": {"role": "assistant", "content": "本地模型完成"}}],
                    "usage": {"prompt_tokens": 70, "completion_tokens": 10},
                },
            ]
            orig_run_cli = run.run_cli

            def routed_cli_oll(cmd, prompt, cwd, role, task_id="-", **kw):
                if role == "L2-review":
                    return 0, json.dumps({"approved": True, "reason": "通过", "lesson": ""}), ""
                return orig_run_cli(cmd, prompt, cwd, role, task_id=task_id, **kw)

            with (
                patch.object(run, "_ollama_stream_chat", side_effect=oll_steps),
                patch.object(run, "_direct_json_chat", return_value=(0, json.dumps({"approved": True, "reason": "通过"}), "")),
                patch.object(run, "run_cli", side_effect=routed_cli_oll),
            ):
                run.execute_all(root2, only_task="T9")

            self.assertEqual(_load_tasks(root2)[0]["status"], "done")
            self.assertEqual((root2 / "README.md").read_text(encoding="utf-8"), "# keep\n")
            self.assertIn("hello", (root2 / "calc.py").read_text(encoding="utf-8"))

    def test_e2e_10_escalation_auto_resume_and_web_state_collection(self):
        """场景 10（熔断后自动带诊断续跑恢复 + Web 控制台状态全量序列化无崩溃）。"""
        import web

        task = {
            "id": "T10",
            "title": "熔断诊断后自动续跑收尾",
            "files": ["calc.py"],
            "verify_cmd": f"{sys.executable} -m unittest test_calc.py",
            "criteria": "返回 777",
            "status": "pending",
        }
        _init_project_repo(
            self.root,
            {
                "calc.py": "def magic():\n    return 0\n",
                "test_calc.py": (
                    "import unittest\nfrom calc import magic\n\n"
                    "class T(unittest.TestCase):\n"
                    "    def test_m(self):\n"
                    "        self.assertEqual(magic(), 777)\n"
                ),
            },
            tasks=[task],
            cfg_overrides={"auto_resume_after_escalation": True, "enable_l1_assist": False},
        )
        # 构造链路：R1 L3 失败 -> R2 L3 同错升级 L2 接管 -> R3 L2 接管仍未通过 -> 触发 Kimi 诊断并自动续跑 -> 续跑 1 轮修好通过！
        l2_fix_count = {"n": 0}
        resumed_seen = {"flag": False}

        def fake_direct_json(root, cfg, cmd, prompt, role, task_id, *a, **kw):
            if role.startswith("R-review"):
                return 0, json.dumps({"approved": True, "reason": "通过"}), ""
            if role == "R-judge":
                return 0, json.dumps({"same": True, "reason": "同一返回错误"}), ""
            return None

        def fake_run_cli(cmd, prompt, cwd, role, task_id="-", **kw):
            if role.startswith("L3"):
                if "KIMI_DIAG_FIX_777" in prompt:
                    resumed_seen["flag"] = True
                    (cwd / "calc.py").write_text("def magic():\n    return 777\n", encoding="utf-8")
                else:
                    (cwd / "calc.py").write_text("def magic():\n    return 1\n", encoding="utf-8")
                return 0, "edited calc.py", ""
            if role == "L2-fix":
                l2_fix_count["n"] += 1
                (cwd / "calc.py").write_text("def magic():\n    return 2\n", encoding="utf-8")
                return 0, "l2 tried", ""
            if role in ("Kimi-escalate", "L1-escalate"):
                return 0, "KIMI_DIAG_FIX_777：直接把 calc.py 中 magic() 改返回 777 即可。", ""
            if role in ("L2-review", "Kimi-review"):
                return 0, json.dumps({"approved": True, "reason": "通过", "lesson": ""}), ""
            raise AssertionError(f"未预期角色调用: {role}")

        with (
            patch.object(run, "_direct_json_chat", side_effect=fake_direct_json),
            patch.object(run, "run_cli", side_effect=fake_run_cli),
        ):
            run.execute_all(self.root, only_task="T10")

        self.assertGreaterEqual(l2_fix_count["n"], 1)
        self.assertTrue(resumed_seen["flag"], "熔断后应自动携带 Kimi 诊断续跑交回 L3 修复")
        self.assertEqual(_load_tasks(self.root)[0]["status"], "done")
        # 同步检验 Web 控制台状态全量采集 + JSON 序列化 0 异常
        state = web.collect_project_state(self.root)
        serialized = json.dumps(state, ensure_ascii=False)
        self.assertIn("T10", serialized)
        self.assertEqual(state["tasks"][0]["status"], "done")


if __name__ == "__main__":
    unittest.main()
