#!/usr/bin/env python3
from __future__ import annotations

import argparse
import fnmatch
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional

AI_TEAM_HOME = Path(__file__).resolve().parent
PLAYBOOKS_DIR = AI_TEAM_HOME / "playbooks"

DEFAULT_CONFIG: dict[str, Any] = {
    "l1_cmd": ["agy", "-p", "{prompt}"],
    "l2_cmd": ["kimi", "-p", "{prompt}"],
    "l3_cmd": [
        "deepseek",
        "--workspace",
        ".",
        "--no-global",
        "--quiet",
        "--max-steps",
        "{max_steps}",
        "--prompt",
        "{prompt}",
    ],
    "max_retries": 3,
    "l3_max_steps": 40,
    "auto_escalate_to_l2": True,
    "memory_max_chars": 2400,
    "diff_max_chars": 12000,
    "spec_hard_rules_max_chars": 1500,
    "lint_cmd": "",
    "verify_cmd": "",
    "ignore_dirs": [
        ".git",
        ".ai",
        "node_modules",
        ".venv",
        "venv",
        "__pycache__",
        ".pytest_cache",
        ".mypy_cache",
        ".ruff_cache",
        "dist",
        "build",
        ".next",
        "target",
        "coverage",
    ],
    "diff_exclude_globs": [
        "*.lock",
        "package-lock.json",
        "pnpm-lock.yaml",
        "yarn.lock",
        "uv.lock",
        "Cargo.lock",
        "*.min.js",
        "*.min.css",
    ],
}


def now_iso() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


def sh(
    cmd: list[str] | str,
    cwd: Path,
    shell: bool = False,
    timeout: Optional[int] = None,
) -> tuple[int, str, str]:
    res = subprocess.run(
        cmd,
        cwd=str(cwd),
        shell=shell,
        capture_output=True,
        text=True,
        timeout=timeout,
    )
    return res.returncode, res.stdout.strip(), res.stderr.strip()


def trim_failure_log(stdout: str, stderr: str, max_chars: int = 2200) -> str:
    combined = "\n".join(part for part in [stdout, stderr] if part).strip()
    if len(combined) <= max_chars:
        return combined
    head = combined[:500]
    tail = combined[-(max_chars - 560) :]
    return f"{head}\n...\n[日志已截断，保留末尾关键报错]\n...\n{tail}"


def extract_json(text: str, expect: str = "any") -> Any:
    cleaned = re.sub(r"<think>.*?</think>", "", text, flags=re.DOTALL).strip()

    fenced = re.findall(r"```(?:json)?\s*(.*?)```", cleaned, flags=re.DOTALL | re.IGNORECASE)
    candidates = fenced + [cleaned]

    opener_order = {"list": ("[",), "dict": ("{",), "any": ("{", "[")}.get(expect, ("{", "["))
    decoder = json.JSONDecoder()

    for block in candidates:
        block = block.strip()
        if not block:
            continue
        try:
            parsed = json.loads(block)
            if _matches_expect(parsed, expect):
                return parsed
        except json.JSONDecodeError:
            pass

        for idx, ch in enumerate(block):
            if ch not in opener_order:
                continue
            try:
                parsed, _ = decoder.raw_decode(block[idx:])
                if _matches_expect(parsed, expect):
                    return parsed
            except json.JSONDecodeError:
                continue

    raise ValueError(f"未能解析出合法 JSON (expect={expect})：\n{cleaned[:600]}")


def _matches_expect(obj: Any, expect: str) -> bool:
    if expect == "list":
        return isinstance(obj, list)
    if expect == "dict":
        return isinstance(obj, dict)
    return isinstance(obj, (list, dict))


def ai_paths(root: Path) -> dict[str, Path]:
    ai_dir = root / ".ai"
    return {
        "dir": ai_dir,
        "config": ai_dir / "config.json",
        "spec": ai_dir / "SPEC.md",
        "tasks": ai_dir / "tasks.json",
        "memory": ai_dir / "memory.md",
        "history": ai_dir / "history.jsonl",
    }


def detect_project(root: Path) -> dict[str, Any]:
    stacks: list[str] = []
    verify_cmd = ""
    lint_cmd = ""

    pkg_file = root / "package.json"
    if pkg_file.exists():
        stacks.append("typescript" if (root / "tsconfig.json").exists() else "node")
        try:
            pkg = json.loads(pkg_file.read_text(encoding="utf-8"))
            scripts = pkg.get("scripts", {})
            pm = "pnpm" if (root / "pnpm-lock.yaml").exists() else "yarn" if (root / "yarn.lock").exists() else "npm"
            if "test" in scripts:
                verify_cmd = f"{pm} test"
            if "typecheck" in scripts:
                lint_cmd = f"{pm} run typecheck"
            elif "lint" in scripts:
                lint_cmd = f"{pm} run lint"
        except Exception:
            pass

    if (root / "pyproject.toml").exists() or (root / "requirements.txt").exists() or (root / "setup.py").exists():
        stacks.append("python")
        if not verify_cmd:
            verify_cmd = "python3 -m pytest"
        if not lint_cmd and shutil.which("ruff"):
            lint_cmd = "ruff check ."

    if (root / "go.mod").exists():
        stacks.append("go")
        if not verify_cmd:
            verify_cmd = "go test ./..."
        if not lint_cmd:
            lint_cmd = "go vet ./..."

    if (root / "Cargo.toml").exists():
        stacks.append("rust")
        if not verify_cmd:
            verify_cmd = "cargo test"
        if not lint_cmd:
            lint_cmd = "cargo check"

    if not stacks:
        stacks.append("general")

    return {"stacks": stacks, "verify_cmd": verify_cmd, "lint_cmd": lint_cmd}


def load_config(root: Path) -> dict[str, Any]:
    paths = ai_paths(root)
    cfg = json.loads(json.dumps(DEFAULT_CONFIG))
    if paths["config"].exists():
        user_cfg = json.loads(paths["config"].read_text(encoding="utf-8"))
        cfg.update(user_cfg)
    return cfg


def ensure_git_repo(root: Path) -> None:
    code, out, _ = sh(["git", "rev-parse", "--is-inside-work-tree"], cwd=root)
    if code != 0 or out != "true":
        sys.exit(f"目标目录不是 Git 仓库：{root}\n请先执行 `git init && git add -A && git commit -m 'init'`。")


def has_head_commit(root: Path) -> bool:
    code, _, _ = sh(["git", "rev-parse", "--verify", "HEAD"], cwd=root)
    return code == 0


def ensure_git_exclude(root: Path) -> None:
    code, git_dir_str, _ = sh(["git", "rev-parse", "--git-dir"], cwd=root)
    if code != 0 or not git_dir_str:
        return
    git_dir = Path(git_dir_str)
    if not git_dir.is_absolute():
        git_dir = root / git_dir
    exclude_file = git_dir / "info" / "exclude"
    exclude_file.parent.mkdir(parents=True, exist_ok=True)
    existing = exclude_file.read_text(encoding="utf-8") if exclude_file.exists() else ""
    lines = [line.strip() for line in existing.splitlines()]
    if ".ai/" not in lines and ".ai" not in lines:
        prefix = "\n" if existing and not existing.endswith("\n") else ""
        exclude_file.write_text(f"{existing}{prefix}.ai/\n", encoding="utf-8")


def ensure_initialized(root: Path, force_config: bool = False) -> dict[str, Any]:
    ensure_git_repo(root)
    ensure_git_exclude(root)
    paths = ai_paths(root)
    paths["dir"].mkdir(parents=True, exist_ok=True)

    detected = detect_project(root)
    if force_config or not paths["config"].exists():
        cfg = json.loads(json.dumps(DEFAULT_CONFIG))
        cfg["stacks"] = detected["stacks"]
        cfg["verify_cmd"] = detected["verify_cmd"]
        cfg["lint_cmd"] = detected["lint_cmd"]
        paths["config"].write_text(json.dumps(cfg, ensure_ascii=False, indent=2), encoding="utf-8")
    else:
        cfg = load_config(root)

    if not paths["memory"].exists():
        paths["memory"].write_text(
            "# AI Team Shared Memory\n\n"
            "## Project Lessons (环境与避坑)\n"
            "- （暂无）\n\n"
            "## Handoff Notes (已完成任务交接)\n",
            encoding="utf-8",
        )
    return cfg


def build_repo_map(root: Path, ignore_dirs: list[str], max_depth: int = 4, max_entries: int = 120) -> str:
    ignore_set = set(ignore_dirs)
    entries: list[str] = []

    def walk(cur: Path, depth: int) -> None:
        if len(entries) >= max_entries or depth > max_depth:
            return
        try:
            children = sorted(cur.iterdir(), key=lambda p: (not p.is_dir(), p.name.lower()))
        except PermissionError:
            return
        for child in children:
            if len(entries) >= max_entries:
                return
            if child.name in ignore_set or child.name == ".DS_Store":
                continue
            rel = child.relative_to(root).as_posix()
            if child.is_dir():
                entries.append(f"{rel}/")
                walk(child, depth + 1)
            else:
                entries.append(rel)

    walk(root, 1)
    if len(entries) >= max_entries:
        entries.append("... (更多文件已省略)")
    return "\n".join(entries) if entries else "(空仓库)"


def load_playbooks(stacks: list[str], max_chars: int = 1400) -> str:
    if not PLAYBOOKS_DIR.exists():
        return ""
    selected: list[str] = []
    for name in list(dict.fromkeys(stacks + ["general"])):
        pb = PLAYBOOKS_DIR / f"{name}.md"
        if pb.exists():
            selected.append(f"### Playbook ({name})\n{pb.read_text(encoding='utf-8').strip()}")
    text = "\n\n".join(selected).strip()
    return text[:max_chars]


def load_memory(root: Path, max_chars: int = 2400) -> str:
    mem_file = ai_paths(root)["memory"]
    if not mem_file.exists():
        return ""
    text = mem_file.read_text(encoding="utf-8").strip()
    if len(text) <= max_chars:
        return text
    # 保留 Lessons 头部 + 最新的 Handoff 尾部
    marker = "## Handoff Notes"
    idx = text.find(marker)
    if idx == -1:
        return text[-max_chars:]
    header = text[: idx + len(marker)]
    tail_budget = max(400, max_chars - len(header) - 40)
    tail = text[-tail_budget:]
    return f"{header}\n... (早期交接已折叠)\n{tail}"


def append_memory(root: Path, task_id: str, title: str, handoff: str, lesson: str) -> None:
    mem_file = ai_paths(root)["memory"]
    content = mem_file.read_text(encoding="utf-8") if mem_file.exists() else (
        "# AI Team Shared Memory\n\n## Project Lessons (环境与避坑)\n\n## Handoff Notes (已完成任务交接)\n"
    )

    lesson = (lesson or "").strip()
    if lesson and lesson not in content:
        marker = "## Handoff Notes"
        if "（暂无）" in content:
            content = content.replace("- （暂无）\n", f"- {lesson}\n", 1)
        elif marker in content:
            content = content.replace(marker, f"- {lesson}\n\n{marker}", 1)
        else:
            content += f"\n- {lesson}\n"

    handoff = (handoff or "").strip()
    if handoff:
        if not content.endswith("\n"):
            content += "\n"
        content += f"- [{task_id}] {title}：{handoff}\n"

    mem_file.write_text(content, encoding="utf-8")


def log_event(root: Path, event: dict[str, Any]) -> None:
    hist = ai_paths(root)["history"]
    event = {"ts": now_iso(), **event}
    with hist.open("a", encoding="utf-8") as f:
        f.write(json.dumps(event, ensure_ascii=False) + "\n")


def run_cli(
    cmd_template: list[str],
    prompt: str,
    cwd: Path,
    role: str,
    task_id: str = "-",
    max_steps: Optional[int] = None,
) -> tuple[int, str, str]:
    cmd = []
    for part in cmd_template:
        val = part.replace("{prompt}", prompt)
        if max_steps is not None:
            val = val.replace("{max_steps}", str(max_steps))
        cmd.append(val)

    binary = cmd[0]
    if not shutil.which(binary):
        sys.exit(
            f"[{role}] 未找到命令 `{binary}`。\n"
            f"请安装 `{binary}`，或在 {cwd / '.ai/config.json'} 中修改对应命令配置。"
        )

    t0 = time.monotonic()
    code, out, err = sh(cmd, cwd=cwd, shell=False)
    duration = round(time.monotonic() - t0, 2)
    log_event(
        cwd,
        {
            "role": role,
            "task_id": task_id,
            "cmd": binary,
            "exit_code": code,
            "duration_s": duration,
            "prompt_chars": len(prompt),
            "output_chars": len(out),
        },
    )
    return code, out, err


RUNTIME_NOISE_DIRS = {".ai", "__pycache__", ".pytest_cache", ".mypy_cache", ".ruff_cache"}
RUNTIME_NOISE_NAMES = {".DS_Store"}
RUNTIME_NOISE_SUFFIXES = {".pyc", ".pyo"}


def _norm_rel(path_str: str) -> str:
    return path_str[2:] if path_str.startswith("./") else path_str


def _is_runtime_noise(rel_path: str) -> bool:
    parts = Path(rel_path).parts
    if any(part in RUNTIME_NOISE_DIRS for part in parts):
        return True
    name = parts[-1] if parts else rel_path
    if name in RUNTIME_NOISE_NAMES:
        return True
    return Path(name).suffix in RUNTIME_NOISE_SUFFIXES


def get_changed_files(root: Path) -> list[tuple[str, str]]:
    """返回 [(status_xy, rel_path), ...]，包含未跟踪新建文件，自动跳过 .ai/ 与运行缓存"""
    res = subprocess.run(
        ["git", "status", "--porcelain", "-z", "-uall"],
        cwd=str(root),
        capture_output=True,
    )
    if res.returncode != 0:
        raise RuntimeError(f"git status 失败：{res.stderr.decode('utf-8', errors='replace')}")
    raw = res.stdout.decode("utf-8", errors="replace")
    tokens = [t for t in raw.split("\0") if t]
    items: list[tuple[str, str]] = []
    i = 0
    while i < len(tokens):
        entry = tokens[i]
        xy = entry[:2]
        rel = _norm_rel(entry[3:])
        if xy[0] in ("R", "C") or xy[1] in ("R", "C"):
            i += 2
        else:
            i += 1
        if _is_runtime_noise(rel):
            continue
        items.append((xy, rel))
    return items


def is_allowed_file(rel_path: str, allowed_patterns: list[str]) -> bool:
    norm = _norm_rel(rel_path)
    for pat in allowed_patterns:
        pat_norm = _norm_rel(pat)
        if norm == pat_norm or fnmatch.fnmatch(norm, pat_norm):
            return True
    return False


def rollback_changes(root: Path, changed: list[tuple[str, str]]) -> None:
    has_head = has_head_commit(root)
    if has_head:
        sh(["git", "reset", "-q", "HEAD"], cwd=root)
    tracked_paths: list[str] = []
    for xy, rel in changed:
        if xy == "??":
            target = root / rel
            if target.is_file() or target.is_symlink():
                target.unlink(missing_ok=True)
        else:
            tracked_paths.append(rel)
    if tracked_paths and has_head:
        sh(["git", "checkout", "--", *tracked_paths], cwd=root)


def get_filtered_diff(root: Path, changed: list[tuple[str, str]], cfg: dict[str, Any]) -> str:
    allowed_paths = [rel for _, rel in changed]
    untracked = [rel for xy, rel in changed if xy == "??"]
    if untracked:
        sh(["git", "add", "-N", "--", *untracked], cwd=root)

    excludes = [f":!{pat}" for pat in cfg.get("diff_exclude_globs", [])]
    base_args = ["git", "diff", "HEAD" if has_head_commit(root) else "--cached", "--", *allowed_paths, *excludes]
    _, stat_out, _ = sh(["git", "diff", "--stat", "HEAD" if has_head_commit(root) else "--cached", "--", *allowed_paths], cwd=root)
    _, diff_out, _ = sh(base_args, cwd=root)

    if untracked:
        sh(["git", "reset", "-q", "--", *untracked], cwd=root)

    max_chars = int(cfg.get("diff_max_chars", 12000))
    if len(diff_out) > max_chars:
        diff_out = diff_out[:max_chars] + "\n... [Diff 已截断以节省 Token]"
    return f"变更概览：\n{stat_out}\n\n详细 Diff：\n{diff_out}".strip()


def stage_and_commit(root: Path, changed: list[tuple[str, str]], message: str) -> bool:
    paths = [rel for _, rel in changed]
    if not paths:
        return False
    code, _, err = sh(["git", "add", "--", *paths], cwd=root)
    if code != 0:
        raise RuntimeError(f"git add 失败：{err}")
    staged_code, _, _ = sh(["git", "diff", "--cached", "--quiet"], cwd=root)
    if staged_code == 0:
        return False
    code, out, err = sh(["git", "commit", "-m", message], cwd=root)
    if code != 0:
        raise RuntimeError(f"git commit 失败：{err or out}")
    return True


def extract_hard_rules(spec_text: str, max_chars: int = 1500) -> str:
    """从 SPEC.md 中优先提取规范与禁区摘要，避免每次喂全量 SPEC 给 L3"""
    if len(spec_text) <= max_chars:
        return spec_text
    lines = spec_text.splitlines()
    keep: list[str] = []
    capturing = True
    for line in lines:
        if line.startswith("## ") or line.startswith("# "):
            capturing = any(
                k in line for k in ("规范", "禁区", "约定", "验证", "测试", "命令", "Rule", "Constraint", "Verify")
            )
        if capturing:
            keep.append(line)
    summary = "\n".join(keep).strip()
    if not summary:
        summary = spec_text[:max_chars]
    return summary[:max_chars]


def failure_signature(stage: str, msg: str) -> str:
    head = "\n".join(line.strip() for line in msg.splitlines()[-6:] if line.strip())
    return hashlib.sha1(f"{stage}:{head}".encode("utf-8")).hexdigest()[:12]


def format_attempt_ledger(history: list[dict[str, str]]) -> str:
    if not history:
        return ""
    lines = [f"- 第{h['round']}轮 [{h['stage']}]: {h['summary']}" for h in history[-5:]]
    return "历史失败记录（严禁重复相同错误方案）：\n" + "\n".join(lines)


def l1_spec(root: Path, goal: str) -> None:
    cfg = ensure_initialized(root)
    paths = ai_paths(root)
    repo_map = build_repo_map(root, cfg.get("ignore_dirs", []))
    playbooks = load_playbooks(cfg.get("stacks", []))
    memory = load_memory(root, max_chars=1000)

    prompt = f"""你是项目总管（L1 决策层），负责顶层架构与工程规范决策。
目标：{goal}

项目技术栈：{cfg.get("stacks", [])}
默认测试命令参考：{cfg.get("verify_cmd") or "由你根据项目确定"}
默认静态检查参考：{cfg.get("lint_cmd") or "无"}

当前仓库文件树（本地脚本生成，无需重复遍历）：
{repo_map}

{f"历史经验与避坑：{memory}" if memory else ""}
{playbooks}

请输出一份高信噪比、精简清晰的规格书（控制在 1200 字以内），必须包含以下三个二级标题：
## 1. 核心架构与模块划分
## 2. 编码规范与边界禁区
（必须包含：严禁修改 .ai/ 目录、严禁删改已有测试凑通过）
## 3. 统一校验与测试命令"""

    code, out, err = run_cli(cfg["l1_cmd"], prompt, cwd=root, role="L1-spec")
    if code != 0 or not out:
        sys.exit(f"[L1] 生成规格书失败：\n{err or out}")
    paths["spec"].write_text(out + "\n", encoding="utf-8")
    print(f"[L1] 已生成 {paths['spec']}，请审阅后执行：plan \"具体任务范围\"")


def l2_plan(root: Path, scope_goal: str) -> None:
    cfg = ensure_initialized(root)
    paths = ai_paths(root)
    if not paths["spec"].exists():
        sys.exit(f"缺少 {paths['spec']}，请先运行 `spec \"项目目标\"`。")

    spec = paths["spec"].read_text(encoding="utf-8")
    repo_map = build_repo_map(root, cfg.get("ignore_dirs", []))
    memory = load_memory(root, max_chars=1500)

    prompt = f"""你是项目 Tech Lead（L2 管理层）。
严格依据以下 L1 规格书：
{spec}

当前仓库文件树：
{repo_map}

{f"项目共享记忆：{memory}" if memory else ""}

当前阶段需求：{scope_goal}

请拆解为 2~6 个粒度小、可独立验证的子任务。
要求：
1. 只输出合法 JSON 数组，不要额外解释。
2. 每个任务必须指定精确的 `files`（允许修改或新建的文件/glob），以及 `context_files`（只需阅读的参考文件，帮执行层少翻目录）。
3. `spec_excerpt` 精简摘录本任务直接相关的接口/约束（<= 200字），避免下层重复读全量文档。
4. 若任务有先后依赖，填 `depends_on`（如 `["T1"]`）。

字段格式严格如下：
[{{"id":"T1","title":"任务标题","criteria":"明确验收标准","files":["允许修改的文件"],"context_files":["只读参考文件"],"spec_excerpt":"本任务关键约束与接口","verify_cmd":"测试命令","depends_on":[],"skip_review":false,"status":"todo","retries":0}}]"""

    code, out, err = run_cli(cfg["l2_cmd"], prompt, cwd=root, role="L2-plan")
    if code != 0 or not out:
        sys.exit(f"[L2] 拆解任务失败：\n{err or out}")

    tasks = extract_json(out, expect="list")
    normalized: list[dict[str, Any]] = []
    for idx, t in enumerate(tasks, 1):
        normalized.append(
            {
                "id": t.get("id", f"T{idx}"),
                "title": t["title"],
                "criteria": t["criteria"],
                "files": t.get("files", []),
                "context_files": t.get("context_files", []),
                "spec_excerpt": t.get("spec_excerpt", ""),
                "verify_cmd": t.get("verify_cmd") or cfg.get("verify_cmd", ""),
                "depends_on": t.get("depends_on", []),
                "skip_review": bool(t.get("skip_review", False)),
                "status": t.get("status", "todo"),
                "retries": int(t.get("retries", 0)),
                "attempt_history": t.get("attempt_history", []),
            }
        )
    paths["tasks"].write_text(json.dumps(normalized, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"[L2] 已生成 {len(normalized)} 个任务到 {paths['tasks']}，请核对后执行 `exec`。")


def l3_code(root: Path, cfg: dict[str, Any], task: dict[str, Any], feedback: Optional[str]) -> None:
    paths = ai_paths(root)
    spec_text = paths["spec"].read_text(encoding="utf-8") if paths["spec"].exists() else ""
    hard_rules = extract_hard_rules(spec_text, int(cfg.get("spec_hard_rules_max_chars", 1500)))
    memory = load_memory(root, max_chars=int(cfg.get("memory_max_chars", 2400)))
    memory_block = f"[项目共享记忆]\n{memory}\n" if memory else ""
    ledger = format_attempt_ledger(task.get("attempt_history", []))

    prompt = f"""你是执行开发工程师（L3 执行层）。请直接修改代码完成以下任务。

[全局硬规范]
{hard_rules}

{memory_block}
[当前任务]
- 编号：{task['id']}
- 标题：{task['title']}
- 验收标准：{task['criteria']}
- 任务局部约束：{task.get('spec_excerpt') or '见全局硬规范'}
- 允许修改/新建的文件（严禁改动其他文件）：{task['files']}
- 建议先阅读的参考文件：{task.get('context_files', [])}
- 验收命令（结束前你必须自己运行并确保通过）：{task['verify_cmd']}
"""
    if ledger:
        prompt += f"\n{ledger}\n"
    if feedback:
        prompt += f"\n[本轮需修复问题]\n{feedback}\n"

    code, out, err = run_cli(
        cfg["l3_cmd"],
        prompt,
        cwd=root,
        role="L3-code",
        task_id=task["id"],
        max_steps=int(cfg.get("l3_max_steps", 40)),
    )
    if code != 0:
        print(f"  [L3 退出码 {code}] {trim_failure_log(out, err, 400)}")


def l2_direct_fix(root: Path, cfg: dict[str, Any], task: dict[str, Any], feedback: str) -> None:
    """当 L3 连续踩同一坑时，升级给更强的 L2 直接出手修一次"""
    ledger = format_attempt_ledger(task.get("attempt_history", []))
    prompt = f"""你是 Tech Lead（L2），L3 执行层在以下任务多次受阻，请直接出手修改代码修复问题：
- 任务：[{task['id']}] {task['title']}
- 验收标准：{task['criteria']}
- 允许修改的文件：{task['files']}
- 验证命令：{task['verify_cmd']}

{ledger}

最新失败信息：
{feedback}

注意：仅修改 {task['files']}，并确保 `{task['verify_cmd']}` 通过。"""
    code, out, err = run_cli(cfg["l2_cmd"], prompt, cwd=root, role="L2-fix", task_id=task["id"])
    if code != 0:
        print(f"  [L2 直接修复退出码 {code}] {trim_failure_log(out, err, 400)}")


def l2_review(root: Path, cfg: dict[str, Any], task: dict[str, Any], diff_text: str) -> tuple[bool, str, str, str]:
    prompt = f"""你是严格的代码审查员与 PM（L2 管理层）。
任务：[{task['id']}] {task['title']}
验收标准：{task['criteria']}
允许修改的文件：{task['files']}

{diff_text}

请检查是否满足验收标准、有无越界或明显隐患，并在通过时顺便提炼跨任务交接便签（不超过 1 句话说明新增/修改的接口、文件或测试前提）。
只输出一个合法 JSON 对象：
{{"approved": true或false, "reason": "具体通过或打回理由", "handoff": "通过时填写1句交接摘要，未通过留空", "lesson": "若发现了值得后续任务避坑的环境/架构规则则写1句，否则留空"}}"""

    code, out, err = run_cli(cfg["l2_cmd"], prompt, cwd=root, role="L2-review", task_id=task["id"])
    if code != 0 or not out:
        return False, f"L2 审查调用失败：{err or out}", "", ""
    res = extract_json(out, expect="dict")
    return (
        bool(res.get("approved")),
        str(res.get("reason", "")),
        str(res.get("handoff", "")),
        str(res.get("lesson", "")),
    )


def l1_escalate(root: Path, cfg: dict[str, Any], task: dict[str, Any], last_feedback: str) -> None:
    paths = ai_paths(root)
    spec = paths["spec"].read_text(encoding="utf-8") if paths["spec"].exists() else ""
    ledger = format_attempt_ledger(task.get("attempt_history", []))
    prompt = f"""任务 [{task['id']}] {task['title']} 在闭环中连续失败并已熔断。
规格书摘要：
{extract_hard_rules(spec, 2000)}

{ledger}

最后一次失败信息：
{last_feedback}

请作为 L1 决策层给出精简根因分析与调整建议（如拆分任务、调整接口或补充规范）。"""
    _, advice, err = run_cli(cfg["l1_cmd"], prompt, cwd=root, role="L1-escalate", task_id=task["id"])
    print("\n--- [L1 熔断建议] ---")
    print(advice or err)
    print("---------------------")


def save_tasks(root: Path, tasks: list[dict[str, Any]]) -> None:
    ai_paths(root)["tasks"].write_text(json.dumps(tasks, ensure_ascii=False, indent=2), encoding="utf-8")


def dependencies_ready(task: dict[str, Any], status_map: dict[str, str]) -> tuple[bool, list[str]]:
    deps = task.get("depends_on", [])
    unmet = [d for d in deps if status_map.get(d) != "done"]
    return len(unmet) == 0, unmet


def execute_all(
    root: Path,
    only_task: Optional[str] = None,
    allow_dirty: bool = False,
    no_review: bool = False,
    dry_run: bool = False,
) -> None:
    cfg = ensure_initialized(root)
    paths = ai_paths(root)
    if not paths["tasks"].exists():
        sys.exit(f"缺少 {paths['tasks']}，请先运行 `plan \"阶段需求\"`。")

    if not allow_dirty:
        dirty = get_changed_files(root)
        if dirty:
            preview = ", ".join(rel for _, rel in dirty[:5])
            sys.exit(
                f"工作区存在未提交改动（{preview} 等 {len(dirty)} 个文件）。\n"
                "为防止失败回滚误伤你本地代码，请先 commit/stash，或传入 `--allow-dirty`。"
            )

    tasks: list[dict[str, Any]] = json.loads(paths["tasks"].read_text(encoding="utf-8"))
    max_retries = int(cfg.get("max_retries", 3))

    for t in tasks:
        if only_task and t["id"] != only_task:
            continue
        if t.get("status") == "done":
            continue

        status_map = {item["id"]: item.get("status", "todo") for item in tasks}
        ready, unmet = dependencies_ready(t, status_map)
        if not ready:
            print(f"[跳过] [{t['id']}] {t['title']} 等待前置任务完成：{unmet}")
            continue

        if dry_run:
            print(f"[Dry-Run] 将执行 [{t['id']}] {t['title']} | files={t['files']} | verify={t['verify_cmd']}")
            continue

        print(f"\n>>> 开始推进 [{t['id']}] {t['title']}")
        feedback: Optional[str] = None
        last_sig: Optional[str] = None
        t.setdefault("attempt_history", [])

        while int(t.get("retries", 0)) < max_retries:
            round_no = int(t.get("retries", 0)) + 1
            # 若连续两次报错指纹相同且开启了 L2 接管，则让 L2 直接修复一次
            use_l2_fix = (
                cfg.get("auto_escalate_to_l2", True)
                and feedback is not None
                and len(t["attempt_history"]) >= 2
                and t["attempt_history"][-1].get("sig") == t["attempt_history"][-2].get("sig")
            )
            if use_l2_fix:
                print(f"  [升级 L2] 连续命中同类错误，改由 L2 直接修复...")
                l2_direct_fix(root, cfg, t, feedback)
            else:
                l3_code(root, cfg, t, feedback)

            # 1. 全量变更扫描（含 untracked 新文件）+ 越界回滚
            changed = get_changed_files(root)
            illegal = [rel for _, rel in changed if not is_allowed_file(rel, t.get("files", []))]
            if illegal:
                rollback_changes(root, changed)
                msg = f"越界修改/创建了未授权文件：{illegal}，已全部回滚，仅允许：{t['files']}"
                print(f"  [越界拦截] {msg}")
                feedback = msg
                t["retries"] = round_no
                t["attempt_history"].append(
                    {"round": round_no, "stage": "boundary", "sig": failure_signature("boundary", msg), "summary": msg[:220]}
                )
                save_tasks(root, tasks)
                continue

            # 2. 可选静态检查（0 Token 门禁）
            lint_cmd = (t.get("lint_cmd") or cfg.get("lint_cmd") or "").strip()
            if lint_cmd:
                lcode, lout, lerr = sh(lint_cmd, cwd=root, shell=True)
                if lcode != 0:
                    trimmed = trim_failure_log(lout, lerr, 1600)
                    print(f"  [静态检查未通过] 第 {round_no} 次打回...")
                    feedback = f"静态检查 `{lint_cmd}` 失败：\n{trimmed}"
                    t["retries"] = round_no
                    t["attempt_history"].append(
                        {
                            "round": round_no,
                            "stage": "lint",
                            "sig": failure_signature("lint", trimmed),
                            "summary": trimmed[-200:].replace("\n", " "),
                        }
                    )
                    save_tasks(root, tasks)
                    continue

            # 3. 确定性测试硬校验
            verify_cmd = (t.get("verify_cmd") or cfg.get("verify_cmd") or "").strip()
            if verify_cmd:
                vcode, vout, verr = sh(verify_cmd, cwd=root, shell=True)
                if vcode != 0:
                    trimmed = trim_failure_log(vout, verr, 2200)
                    sig = failure_signature("verify", trimmed)
                    print(f"  [测试未通过] 第 {round_no} 次打回 (sig={sig})...")
                    feedback = f"验证命令 `{verify_cmd}` 失败：\n{trimmed}"
                    if sig == last_sig:
                        feedback = "注意：与上一轮报错完全相同，请换一种排查思路！\n" + feedback
                    last_sig = sig
                    t["retries"] = round_no
                    t["attempt_history"].append(
                        {
                            "round": round_no,
                            "stage": "verify",
                            "sig": sig,
                            "summary": trimmed[-200:].replace("\n", " "),
                        }
                    )
                    save_tasks(root, tasks)
                    continue

            # 4. L2 审查 Diff 并顺手提炼交接记忆
            handoff = ""
            lesson = ""
            if not no_review and not t.get("skip_review", False):
                diff_text = get_filtered_diff(root, changed, cfg)
                ok, reason, handoff, lesson = l2_review(root, cfg, t, diff_text)
                if not ok:
                    print(f"  [L2 打回] {reason}")
                    feedback = f"L2 审查未通过：{reason}"
                    t["retries"] = round_no
                    t["attempt_history"].append(
                        {
                            "round": round_no,
                            "stage": "review",
                            "sig": failure_signature("review", reason),
                            "summary": reason[:220],
                        }
                    )
                    save_tasks(root, tasks)
                    continue

            # 5. 提交代码 + 写入共享记忆
            committed = stage_and_commit(root, changed, f"feat({t['id']}): {t['title']}")
            if not committed:
                print(f"  [提示] [{t['id']}] 没有需要提交的文件改动。")
            t["status"] = "done"
            save_tasks(root, tasks)
            append_memory(root, t["id"], t["title"], handoff or "已完成并通过校验", lesson)
            print(f"<<< [{t['id']}] 验收通过并已提交！")
            break
        else:
            t["status"] = "blocked"
            save_tasks(root, tasks)
            l1_escalate(root, cfg, t, feedback or "未知失败")
            sys.exit(f"!!! [{t['id']}] 已熔断并上报 L1，请处理后重新运行 exec !!!")


def show_status(root: Path) -> None:
    paths = ai_paths(root)
    if not paths["tasks"].exists():
        print(f"项目 {root} 尚未生成任务清单（无 {paths['tasks']}）。")
        return
    tasks = json.loads(paths["tasks"].read_text(encoding="utf-8"))
    print(f"项目目录：{root}")
    for t in tasks:
        deps = ",".join(t.get("depends_on", [])) or "-"
        print(f"  [{t.get('status', 'todo'):7s}] {t['id']} (retries={t.get('retries', 0)}, deps={deps}) - {t['title']}")


def handle_memory(root: Path, compact: bool = False) -> None:
    cfg = ensure_initialized(root)
    mem_file = ai_paths(root)["memory"]
    text = mem_file.read_text(encoding="utf-8") if mem_file.exists() else ""
    if not compact:
        print(text or "(空)")
        return
    if len(text) < 400:
        print("共享记忆已经很精简，无需压缩。")
        return
    prompt = f"""请将以下项目共享记忆压缩到 800 字以内，严格保留两部分：
1. ## Project Lessons (环境与避坑)
2. ## Handoff Notes (已完成任务交接) — 把多条历史交接合并成当前有效接口/模块状态事实，删掉过时冗余。

原始内容：
{text}"""
    code, out, err = run_cli(cfg["l2_cmd"], prompt, cwd=root, role="L2-compact")
    if code != 0 or not out:
        sys.exit(f"压缩记忆失败：\n{err or out}")
    mem_file.write_text(out.strip() + "\n", encoding="utf-8")
    print(f"已压缩 {mem_file}（{len(text)} -> {len(out)} 字符）。")


def build_parser() -> argparse.ArgumentParser:
    root_common = argparse.ArgumentParser(add_help=False)
    root_common.add_argument("-C", "--dir", dest="dir", default=".", help="目标项目路径（默认当前目录）")

    sub_common = argparse.ArgumentParser(add_help=False)
    sub_common.add_argument("-C", "--dir", dest="sub_dir", default=None, help="目标项目路径（默认当前目录）")

    parser = argparse.ArgumentParser(
        prog="aiteam",
        parents=[root_common],
        description="AI Team 三层协作工作流（L1 决策 / L2 拆解审查 / L3 执行 + 分层共享记忆）",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_init = sub.add_parser("init", parents=[sub_common], help="初始化当前项目 .ai/ 配置与 git exclude")
    p_init.add_argument("--force", action="store_true", help="重新探测并覆盖 .ai/config.json")

    p_spec = sub.add_parser("spec", parents=[sub_common], help="L1 生成精简技术规格书 .ai/SPEC.md")
    p_spec.add_argument("goal", help="项目目标或架构需求")

    p_plan = sub.add_parser("plan", parents=[sub_common], help="L2 根据 SPEC 拆解任务 .ai/tasks.json")
    p_plan.add_argument("scope", help="本阶段需求范围")

    p_exec = sub.add_parser("exec", parents=[sub_common], help="执行 L3+L2 闭环开发与验收")
    p_exec.add_argument("--task", help="仅执行指定任务 ID")
    p_exec.add_argument("--allow-dirty", action="store_true", help="允许工作区存在未提交改动时执行")
    p_exec.add_argument("--no-review", action="store_true", help="跳过 L2 Diff 审查以进一步节省 Token")
    p_exec.add_argument("--dry-run", action="store_true", help="仅预览待执行任务，不实际调用 AI")

    sub.add_parser("status", parents=[sub_common], help="查看当前项目任务进度")

    p_mem = sub.add_parser("memory", parents=[sub_common], help="查看或压缩项目共享记忆 .ai/memory.md")
    p_mem.add_argument("--compact", action="store_true", help="调用 L2 压缩早期交接记录")

    return parser


def main() -> None:
    parser = build_parser()
    args = parser.parse_args()
    target_dir = args.sub_dir if getattr(args, "sub_dir", None) else args.dir
    root = Path(target_dir).expanduser().resolve()

    if args.command == "init":
        cfg = ensure_initialized(root, force_config=args.force)
        print(f"已初始化 {root / '.ai'} | 技术栈={cfg.get('stacks')} | verify='{cfg.get('verify_cmd')}'")
    elif args.command == "spec":
        l1_spec(root, args.goal)
    elif args.command == "plan":
        l2_plan(root, args.scope)
    elif args.command == "exec":
        execute_all(
            root,
            only_task=args.task,
            allow_dirty=args.allow_dirty,
            no_review=args.no_review,
            dry_run=args.dry_run,
        )
    elif args.command == "status":
        show_status(root)
    elif args.command == "memory":
        handle_memory(root, compact=args.compact)


if __name__ == "__main__":
    main()
