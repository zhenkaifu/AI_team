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
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional

AI_TEAM_HOME = Path(__file__).resolve().parent
PLAYBOOKS_DIR = AI_TEAM_HOME / "playbooks"

DEFAULT_CONFIG: dict[str, Any] = {
    "l1_cmd": ["agy", "-p", "{prompt}"],
    "l2_cmd": ["kimi", "-p", "{prompt}"],
    "r_cmd": [
        "deepseek",
        "--workspace",
        ".",
        "--no-global",
        "--read-only",
        "--quiet",
        "--max-steps",
        "{max_steps}",
        "--prompt",
        "{prompt}",
    ],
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
    "max_total_attempts": 6,
    "l3_max_steps": 120,
    "r_max_steps": 8,
    "cli_timeout_s": 600,
    "cli_idle_timeout_s": 90,
    "reconnect_retries": 3,
    "reconnect_backoff_s": [3, 8, 15],
    "notify_macos": True,
    "auto_escalate_to_l2": True,
    "parallel_l3_split": True,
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
        "tasks_dir": ai_dir / "tasks",
        "memory": ai_dir / "memory.md",
        "discovery": ai_dir / "discovery.md",
        "history": ai_dir / "history.jsonl",
        "live": ai_dir / "live.json",
        "logs_dir": ai_dir / "logs",
    }


def _safe_task_id(task_id: str) -> str:
    return re.sub(r"[^A-Za-z0-9_.-]+", "_", task_id).strip("_") or "system"


def task_folder(root: Path, task_id: str) -> Path:
    """每个任务独立文件夹：.ai/tasks/<task_id>/（包含 run.log, flow.json, flow.md）"""
    folder = ai_paths(root)["tasks_dir"] / _safe_task_id(task_id)
    folder.mkdir(parents=True, exist_ok=True)
    return folder


def task_log_path(root: Path, task_id: str = "-") -> Path:
    if not task_id or task_id in ("-", "system"):
        logs_dir = ai_paths(root)["logs_dir"]
        logs_dir.mkdir(parents=True, exist_ok=True)
        return logs_dir / "system.log"
    return task_folder(root, task_id) / "run.log"


def _render_flow_markdown(flow: dict[str, Any]) -> str:
    icon_map = {"ok": "✅", "reject": "❌", "warn": "⚠️", "running": "⏳", "skip": "⏭️"}
    lines = [
        f"# [{flow.get('task_id', '-')}] {flow.get('title', '')}",
        f"- 当前状态：`{flow.get('status', 'running')}`",
        f"- 更新时间：{flow.get('updated_at', '')}",
        "",
    ]
    for rd in flow.get("rounds", []):
        outcome = rd.get("outcome", "running")
        outcome_label = {
            "passed": "✅ 验收通过并提交",
            "rejected": f"❌ 被 {rd.get('reject_by') or '门禁'} 打回",
            "running": "⏳ 进行中",
        }.get(outcome, outcome)
        lines.append(f"## 第 {rd.get('round')} 轮（{outcome_label} · {rd.get('started_at', '')}）")
        for st in rd.get("steps", []):
            ic = icon_map.get(st.get("status", ""), "•")
            dur = f"{st.get('duration_s', 0)}s" if st.get("duration_s") else ""
            meta = ", ".join(x for x in [st.get("model", ""), dur] if x)
            meta_str = f" (`{meta}`)" if meta else ""
            lines.append(f"- {ic} **{st.get('label', st.get('stage'))}**{meta_str}：{st.get('summary', '')}")
        if rd.get("reject_reason"):
            lines.append(f"\n> **打回/失败原因**：{rd['reject_reason']}\n")
        lines.append("")
    if flow.get("escalation"):
        esc = flow["escalation"]
        lines.append(f"## 🚨 L1 熔断诊断（{esc.get('ts', '')}）")
        lines.append(esc.get("advice", ""))
        lines.append("")
    return "\n".join(lines).strip() + "\n"


_STATE_LOCK = threading.Lock()


def record_flow_step(
    root: Path,
    task_id: str,
    task_title: str,
    round_no: int,
    stage: str = "",
    label: str = "",
    model: str = "",
    status: str = "ok",
    duration_s: float = 0.0,
    summary: str = "",
    detail: str = "",
    task_status: Optional[str] = None,
    outcome: Optional[str] = None,
    reject_by: Optional[str] = None,
    reject_reason: Optional[str] = None,
    escalation_advice: Optional[str] = None,
) -> Path:
    """记录任务的历史演进流程到 .ai/tasks/<task_id>/flow.json 与 flow.md"""
    with _STATE_LOCK:
        folder = task_folder(root, task_id)
        flow_file = folder / "flow.json"
        flow: dict[str, Any] = {"task_id": task_id, "title": task_title, "status": "running", "rounds": []}
        if flow_file.exists():
            try:
                flow = json.loads(flow_file.read_text(encoding="utf-8"))
            except Exception:
                pass
        flow["task_id"] = task_id
        if task_title:
            flow["title"] = task_title
        if task_status:
            flow["status"] = task_status
        flow["updated_at"] = now_iso()

        if round_no > 0:
            rounds: list[dict[str, Any]] = flow.setdefault("rounds", [])
            # 当新一轮编码重新开始（如重置后重跑第 1 轮，或中断后重跑第 N 轮）时，
            # 清理掉 >= round_no 的旧残留轮次，保证底部流程图与顶部实时状态严格一致！
            if stage in ("l3_code", "l3a_biz") and status == "running":
                rounds[:] = [r for r in rounds if int(r.get("round", 0)) < round_no]
                flow["status"] = "running"
                if round_no == 1:
                    flow.pop("escalation", None)
            rd = next((r for r in rounds if r.get("round") == round_no), None)
            if rd is None:
                rd = {"round": round_no, "started_at": datetime.now().strftime("%H:%M:%S"), "steps": [], "outcome": "running"}
                rounds.append(rd)
            if stage:
                step_obj = {
                    "stage": stage,
                    "label": label or stage,
                    "model": model,
                    "status": status,
                    "duration_s": round(duration_s, 1),
                    "ts": datetime.now().strftime("%H:%M:%S"),
                    "summary": summary[:300],
                    "detail": detail[:2500],
                }
                existing_idx = next((i for i, s in enumerate(rd["steps"]) if s.get("stage") == stage), None)
                if existing_idx is not None:
                    rd["steps"][existing_idx] = step_obj
                else:
                    rd["steps"].append(step_obj)
            if outcome:
                rd["outcome"] = outcome
                if outcome == "passed":
                    rounds[:] = [r for r in rounds if int(r.get("round", 0)) <= round_no]
            if reject_by:
                rd["reject_by"] = reject_by
            if reject_reason:
                rd["reject_reason"] = reject_reason[:1500]

        if escalation_advice:
            flow["escalation"] = {"ts": datetime.now().strftime("%H:%M:%S"), "advice": escalation_advice[:3000]}

        flow_file.write_text(json.dumps(flow, ensure_ascii=False, indent=2), encoding="utf-8")
        (folder / "flow.md").write_text(_render_flow_markdown(flow), encoding="utf-8")
        return flow_file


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
    names = list(stacks)
    if any(s in ("typescript", "node", "vue") for s in stacks):
        names.append("frontend-design")
    names.append("general")
    selected: list[str] = []
    for name in list(dict.fromkeys(names)):
        pb = PLAYBOOKS_DIR / f"{name}.md"
        if pb.exists():
            selected.append(f"### Playbook ({name})\n{pb.read_text(encoding='utf-8').strip()}")
    text = "\n\n".join(selected).strip()
    return text[:max_chars]


def load_role_playbooks(
    role: str,
    task: Optional[dict[str, Any]] = None,
    stacks: Optional[list[str]] = None,
    is_retry: bool = False,
    max_chars: int = 900,
) -> str:
    """按角色与当前任务文件后缀动态按需加载精简 Playbook，既提质量又省 Token"""
    if not PLAYBOOKS_DIR.exists():
        return ""
    files = [str(f).lower() for f in ((task or {}).get("files") or [])]
    touches_fe = any(
        f.endswith((".vue", ".tsx", ".jsx", ".html", ".css", ".scss")) or "frontend/" in f
        for f in files
    )
    names: list[str] = []
    if role == "r":
        names.append("review-r")
    elif role == "l2":
        if touches_fe:
            names.append("frontend-design")
    elif role == "l3":
        if any(f.endswith(".py") for f in files):
            names.append("python")
        if any(f.endswith(".vue") for f in files):
            names.append("vue")
        if any(f.endswith((".ts", ".tsx")) for f in files):
            names.append("typescript")
        if any(f.endswith((".js", ".jsx")) for f in files):
            names.append("node")
        if touches_fe:
            names.append("frontend-design")
        if not names and stacks:
            names.extend(stacks[:1])
        if is_retry:
            names.append("debugging")

    parts: list[str] = []
    for name in list(dict.fromkeys(names)):
        pb = PLAYBOOKS_DIR / f"{name}.md"
        if pb.exists():
            parts.append(f"[{name}]\n{pb.read_text(encoding='utf-8').strip()}")
    return "\n\n".join(parts).strip()[:max_chars]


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


def update_live_state(root: Path, **fields: Any) -> None:
    """实时写入 .ai/live.json，供可视化控制台和看板自动同步当前运行状态"""
    live_file = ai_paths(root)["live"]
    live_file.parent.mkdir(parents=True, exist_ok=True)
    cur: dict[str, Any] = {}
    if live_file.exists():
        try:
            cur = json.loads(live_file.read_text(encoding="utf-8"))
        except Exception:
            cur = {}
    cur.update(fields)
    cur["updated_at"] = time.time()
    cur["pid"] = os.getpid()
    tmp = live_file.with_suffix(".json.tmp")
    try:
        tmp.write_text(json.dumps(cur, ensure_ascii=False), encoding="utf-8")
        tmp.replace(live_file)
    except Exception:
        pass


def clear_live_state(root: Path) -> None:
    live_file = ai_paths(root)["live"]
    try:
        live_file.write_text(json.dumps({"status": "idle", "updated_at": time.time()}), encoding="utf-8")
    except Exception:
        pass


def debug_log(
    root: Path,
    title: str,
    body: str = "",
    task_id: str = "-",
    max_body_chars: int = 8000,
) -> Path:
    """将运行信息实时写入按任务拆分的日志文件 .ai/logs/<task_id>.log"""
    log_file = task_log_path(root, task_id)
    if log_file.exists() and log_file.stat().st_size > 5 * 1024 * 1024:
        backup = log_file.with_suffix(".log.1")
        backup.unlink(missing_ok=True)
        log_file.rename(backup)

    text = (body or "").strip()
    if len(text) > max_body_chars:
        half = max_body_chars // 2 - 40
        text = f"{text[:half]}\n... [中间省略 {len(text) - max_body_chars} 字符] ...\n{text[-half:]}"

    block = f"\n{'=' * 72}\n[{now_iso()}] {title}\n"
    if text:
        block += f"{'-' * 72}\n{text}\n"
    with log_file.open("a", encoding="utf-8") as f:
        f.write(block)
        f.flush()
    return log_file


def _check_cli_ready(cmd_template: list[str], cwd: Path) -> tuple[bool, str]:
    """轻量探测 CLI 命令是否安装且可执行（不消耗模型 Token）"""
    if not cmd_template:
        return False, "未配置命令"
    binary = cmd_template[0]
    resolved = shutil.which(binary)
    if not resolved:
        return False, f"未找到命令 `{binary}`"
    for flag in ("--version", "-v", "--help", "-h"):
        try:
            code, out, err = sh([resolved, flag], cwd=cwd, shell=False, timeout=15)
            if code == 0 or (out or err):
                return True, binary
        except subprocess.TimeoutExpired:
            continue
        except OSError as exc:
            return False, f"`{binary}` 无法执行：{exc}"
    return False, f"`{binary}` 无法正常运行（探测超时或无响应）"


def preflight_check_models(root: Path, cfg: dict[str, Any], roles: list[str]) -> dict[str, Any]:
    """每次运行前检测所有需要的模型 CLI；若 L2 不可用，自动降级使用 L1 代替"""
    role_key_map = {"l1": "l1_cmd", "l2": "l2_cmd", "r": "r_cmd", "l3": "l3_cmd"}
    results: dict[str, tuple[bool, str]] = {}
    check_order = list(dict.fromkeys(["l1"] + roles)) if "l2" in roles else list(dict.fromkeys(roles))

    for role in check_order:
        key = role_key_map[role]
        results[role] = _check_cli_ready(cfg.get(key, []), root)

    summary_parts: list[str] = []
    # L2 不可用时自动切换为 L1
    if "l2" in roles and not results["l2"][0]:
        if results.get("l1", (False, ""))[0]:
            l1_bin = cfg["l1_cmd"][0]
            l2_bin = cfg.get("l2_cmd", ["?"])[0]
            cfg["l2_cmd"] = list(cfg["l1_cmd"])
            results["l2"] = (True, f"{l1_bin}(代)")
            print(f"[模型自检] L2 ({l2_bin}) 不可用，已自动用 L1 ({l1_bin}) 代替 L2！", flush=True)
        else:
            msg = f"[模型自检] L2 ({results['l2'][1]}) 与 L1 ({results['l1'][1]}) 均不可用，无法继续。"
            debug_log(root, "MODEL_PREFLIGHT_FAIL", msg)
            sys.exit(msg)

    failed_required: list[str] = []
    for role in roles:
        ok, info = results[role]
        label = role.upper()
        if ok:
            summary_parts.append(f"{label}({info}):✓")
        else:
            summary_parts.append(f"{label}:✗")
            failed_required.append(f"{label}: {info}")

    summary = "[模型自检] " + " | ".join(summary_parts)
    print(summary, flush=True)
    debug_log(root, "MODEL_PREFLIGHT", summary + (("\n失败项：" + "; ".join(failed_required)) if failed_required else ""))

    if failed_required:
        sys.exit(
            f"模型自检未通过，以下角色无法运行：\n  - " + "\n  - ".join(failed_required) +
            f"\n请检查 CLI 安装或修改 {root / '.ai/config.json'}。"
        )
    return cfg


DISCONNECT_PATTERNS = (
    "connection reset",
    "connection refused",
    "connection aborted",
    "connection error",
    "connecttimeout",
    "readtimeout",
    "timed out",
    "timeout",
    "broken pipe",
    "unexpected eof",
    "eof occurred",
    "rate limit",
    "too many requests",
    "429",
    "502 bad gateway",
    "503 service",
    "504 gateway",
    "529",
    "overloaded",
    "disconnected",
    "temporarily unavailable",
    "network is unreachable",
    "stream error",
    "apiconnectionerror",
)


def notify_macos(cfg: dict[str, Any], title: str, message: str) -> None:
    if sys.platform != "darwin" or not cfg.get("notify_macos", True):
        return
    if not shutil.which("osascript"):
        return
    safe_title = title.replace('"', "'")
    safe_msg = message.replace('"', "'").replace("\n", " ")[:180]
    try:
        subprocess.run(
            ["osascript", "-e", f'display notification "{safe_msg}" with title "{safe_title}" sound name "Glass"'],
            capture_output=True,
            timeout=5,
        )
    except Exception:
        pass


def _render_cmd(cmd_template: list[str], prompt: str, max_steps: Optional[int]) -> list[str]:
    cmd: list[str] = []
    for part in cmd_template:
        val = part.replace("{prompt}", prompt)
        if max_steps is not None:
            val = val.replace("{max_steps}", str(max_steps))
        cmd.append(val)
    return cmd


def _is_disconnect_error(code: int, out: str, err: str, timed_out: bool) -> bool:
    if timed_out:
        return True
    combined = (err + "\n" + out).lower()
    if any(pat in combined for pat in DISCONNECT_PATTERNS):
        return True
    # 非 0 退出且完全没有有效输出，通常是网络/进程异常中断
    if code != 0 and len(out.strip()) < 20:
        return True
    return False


def _workspace_checkpoint(cwd: Path) -> str:
    """获取当前工作区已做的半成品改动概览，用于断链重连时接续进度（绝不回滚）"""
    _, st_out, _ = sh(["git", "status", "--short"], cwd=cwd)
    _, diff_stat, _ = sh(["git", "diff", "--stat"], cwd=cwd)
    parts = []
    if st_out:
        parts.append(f"当前已修改/新建文件：\n{st_out}")
    if diff_stat:
        parts.append(f"当前代码改动统计：\n{diff_stat}")
    return "\n\n".join(parts) if parts else "（尚未写入文件改动）"


def _build_resume_cmd_and_prompt(
    cmd_template: list[str],
    original_prompt: str,
    cwd: Path,
    max_steps: Optional[int],
    prev_out: str,
    prev_err: str,
) -> tuple[list[str], str, str]:
    """针对不同 CLI 构造断点续接命令：kimi 用 -r session，agy 用 -c，deepseek/通用用工作区+步骤快照续接"""
    bin_name = Path(cmd_template[0]).name.lower()
    resume_short = "刚才连接意外中断了。请直接接着中断前的上下文和进度继续完成剩余工作，严禁从头重新开始！"

    # 1. Kimi CLI 原生 session 续接
    if "kimi" in bin_name:
        m = re.search(r"session_[A-Za-z0-9_-]+", prev_err + "\n" + prev_out)
        if m:
            sid = m.group(0)
            patched = [cmd_template[0], "-r", sid, *cmd_template[1:]]
            return _render_cmd(patched, resume_short, max_steps), resume_short, f"kimi -r {sid}"

    # 2. Antigravity CLI 原生 -c 续接（若上一轮被强杀 interrupted 且 0 输出，则不走残缺会话 -c，改用完整 prompt 干净重试）
    if bin_name == "agy":
        if "interrupted" in prev_err.lower() and not prev_out.strip():
            return _render_cmd(cmd_template, original_prompt, max_steps), original_prompt, "agy fresh-retry"
        patched = [cmd_template[0], "-c", *cmd_template[1:]]
        return _render_cmd(patched, resume_short, max_steps), resume_short, "agy -c"

    # 3. DeepSeek 及其他 CLI：保留工作区已有改动 + 注入中断前最后进度，直接接着做
    checkpoint = _workspace_checkpoint(cwd)
    recent_lines = [ln for ln in prev_out.splitlines() if ln.strip()][-15:]
    recent_progress = "\n".join(recent_lines) if recent_lines else "（无前置输出）"
    continuation_prompt = (
        f"{original_prompt}\n\n"
        f"[断链续接指令——极其重要]\n"
        f"上一轮执行因网络/超时意外中断，工作区里你已经写好的代码都已原封不动保留！\n"
        f"请**直接接着下面已完成的进度继续做完剩余部分**，严禁从头重新调研或重写已完成的代码：\n\n"
        f"{checkpoint}\n\n"
        f"[中断前最后执行轨迹]\n{recent_progress}\n"
    )
    return _render_cmd(cmd_template, continuation_prompt, max_steps), continuation_prompt, "checkpoint-resume"


def run_cli(
    cmd_template: list[str],
    prompt: str,
    cwd: Path,
    role: str,
    task_id: str = "-",
    max_steps: Optional[int] = None,
    detail: str = "",
    project_root: Optional[Path] = None,
) -> tuple[int, str, str]:
    state_root = project_root or cwd
    cfg = load_config(state_root)
    timeout_s = int(cfg.get("cli_timeout_s", 600))
    idle_timeout_s = float(cfg.get("cli_idle_timeout_s", 90))
    bin_lower = Path(cmd_template[0]).name.lower() if cmd_template else ""
    # agy 等非流式深度思考型 CLI 在长 prompt 思考期间可能 90s~240s 无 stdout 刷盘，单独放宽无输出心跳阈值
    if bin_lower in ("agy", "claude"):
        l1_idle = float(cfg.get("l1_idle_timeout_s", 300))
        idle_timeout_s = min(float(timeout_s), max(idle_timeout_s, l1_idle))
    reconnect_retries = int(cfg.get("reconnect_retries", 3))
    backoffs = cfg.get("reconnect_backoff_s", [3, 8, 15])

    cmd = _render_cmd(cmd_template, prompt, max_steps)
    binary = cmd[0]
    if not shutil.which(binary):
        msg = (
            f"[{role}] 未找到命令 `{binary}`。\n"
            f"请安装 `{binary}`，或在 {state_root / '.ai/config.json'} 中修改对应命令配置。"
        )
        debug_log(state_root, f"CLI_MISSING {role} ({task_id})", msg, task_id=task_id)
        sys.exit(msg)

    log_file = task_log_path(state_root, task_id)
    tag = f"[{role} | {binary}]"
    task_part = f" ({task_id})" if task_id != "-" else ""
    desc = f" {detail}" if detail else " 执行中"

    cur_cmd = cmd
    cur_prompt = prompt
    total_duration = 0.0
    code = 1
    out = ""
    err = ""

    for attempt in range(reconnect_retries + 1):
        if attempt == 0:
            print(f"  ⏳ {tag}{task_part}{desc}... (实时日志: {log_file.relative_to(state_root)})", flush=True)
        else:
            print(f"  🔄 {tag}{task_part} 断链重连第 {attempt}/{reconnect_retries} 次（续接进度）...", flush=True)

        update_live_state(
            state_root,
            status="running",
            task_id=task_id,
            role=role,
            binary=Path(binary).name,
            detail=detail or "执行中",
            attempt=attempt + 1,
            started_at=time.time(),
            last_activity_at=time.time(),
        )

        t0 = time.monotonic()
        last_activity = [t0]
        last_live_flush = [t0]
        out_lines: list[str] = []
        err_lines: list[str] = []
        lock = threading.Lock()
        timed_out = False
        stall_timed_out = False

        with log_file.open("a", encoding="utf-8") as lf:
            with _STATE_LOCK:
                lf.write(
                    f"\n{'=' * 72}\n"
                    f"[{now_iso()}] CLI_START {role} ({task_id}) | bin={binary} | attempt={attempt + 1}\n"
                    f"{'-' * 72}\n"
                    f"[PROMPT ({len(cur_prompt)} chars)]\n{cur_prompt}\n"
                    f"{'-' * 72}\n"
                )
                lf.flush()

            proc = subprocess.Popen(
                cur_cmd,
                cwd=str(cwd),
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                bufsize=1,
            )

            def _pump(stream: Any, label: str, buf: list[str]) -> None:
                if stream is None:
                    return
                for line in iter(stream.readline, ""):
                    buf.append(line)
                    now_m = time.monotonic()
                    with lock:
                        last_activity[0] = now_m
                        with _STATE_LOCK:
                            lf.write(f"[{role}:{label}] {line}")
                            if not line.endswith("\n"):
                                lf.write("\n")
                            lf.flush()
                        if now_m - last_live_flush[0] >= 1.5 and line.strip():
                            last_live_flush[0] = now_m
                            update_live_state(state_root, last_activity_at=time.time(), last_line=f"[{role}] {line.strip()}"[:160])
                stream.close()

            t_out = threading.Thread(target=_pump, args=(proc.stdout, "STDOUT", out_lines), daemon=True)
            t_err = threading.Thread(target=_pump, args=(proc.stderr, "STDERR", err_lines), daemon=True)
            t_out.start()
            t_err.start()

            while True:
                ret = proc.poll()
                if ret is not None:
                    code = ret
                    break
                now_m = time.monotonic()
                with lock:
                    idle_s = now_m - last_activity[0]
                if idle_timeout_s > 0 and idle_s >= idle_timeout_s:
                    timed_out = True
                    stall_timed_out = True
                    break
                if timeout_s > 0 and (now_m - t0) >= timeout_s:
                    timed_out = True
                    break
                time.sleep(0.5)

            if timed_out:
                proc.terminate()
                try:
                    proc.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait()
                code = 124
                with _STATE_LOCK:
                    if stall_timed_out:
                        lf.write(f"[STALL_TIMEOUT] {role} 连续 {idle_timeout_s:.0f}s 无输出（疑似断联/卡死），立即中止并重连续接\n")
                    else:
                        lf.write(f"[TIMEOUT] {role} 超过总时长 {timeout_s}s，已中止进程准备重连\n")
                    lf.flush()

            t_out.join(timeout=5)
            t_err.join(timeout=5)

            duration = round(time.monotonic() - t0, 2)
            total_duration = round(total_duration + duration, 2)
            with _STATE_LOCK:
                lf.write(f"[{now_iso()}] CLI_END {role} ({task_id}) | code={code} | {duration}s | timed_out={timed_out} | stall={stall_timed_out}\n")
                lf.flush()

        out = "".join(out_lines).strip()
        err = "".join(err_lines).strip()

        if _is_disconnect_error(code, out, err, timed_out) and attempt < reconnect_retries:
            wait_s = backoffs[min(attempt, len(backoffs) - 1)] if backoffs else 3
            reason_hint = (
                f"静默断联({idle_timeout_s:.0f}s无输出)" if stall_timed_out
                else f"超时({timeout_s}s)" if timed_out
                else f"退出码={code}/连接异常"
            )
            cur_cmd, cur_prompt, mode = _build_resume_cmd_and_prompt(
                cmd_template, prompt, cwd, max_steps, out, err
            )
            update_live_state(state_root, status="reconnecting", detail=f"{role} {reason_hint}，{wait_s}s 后重连 ({mode})")
            print(
                f"  ⚠️  {tag}{task_part} 检测到断链 ({reason_hint})，{wait_s}s 后通过 [{mode}] 续接...",
                flush=True,
            )
            if wait_s > 0:
                time.sleep(wait_s)
            continue
        break

    status_icon = "✓" if code == 0 else f"✗(code={code})"
    print(f"  {status_icon} {tag}{task_part} 结束 ({total_duration}s)", flush=True)

    log_event(
        state_root,
        {
            "role": role,
            "task_id": task_id,
            "cmd": binary,
            "exit_code": code,
            "duration_s": total_duration,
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


def append_north_star(root: Path, notes: list[str]) -> None:
    """把 L1 访谈中用户亲口拍板的产品共识写入 .ai/memory.md，供 L2 验收内容与效果使用"""
    clean_notes = [n.strip() for n in notes if n and n.strip()]
    if not clean_notes:
        return
    mem_file = ai_paths(root)["memory"]
    content = mem_file.read_text(encoding="utf-8") if mem_file.exists() else (
        "# AI Team Shared Memory\n\n## Project Lessons (环境与避坑)\n- （暂无）\n\n## Handoff Notes (已完成任务交接)\n"
    )
    section_header = "## Product North Star (用户拍板的产品共识)"
    if section_header not in content:
        block = section_header + "\n" + "\n".join(f"- {n}" for n in clean_notes) + "\n\n"
        marker = "## Project Lessons"
        if marker in content:
            content = content.replace(marker, block + marker, 1)
        else:
            content = block + content
    else:
        add_lines = [f"- {n}" for n in clean_notes if n not in content]
        if add_lines:
            content = content.replace(section_header + "\n", section_header + "\n" + "\n".join(add_lines) + "\n", 1)
    mem_file.write_text(content, encoding="utf-8")


def _l1_continue_cmd(cmd_template: list[str]) -> list[str]:
    if Path(cmd_template[0]).name.lower() == "agy" and "-c" not in cmd_template:
        return [cmd_template[0], "-c", *cmd_template[1:]]
    return list(cmd_template)


def l1_discovery_turn(
    root: Path,
    cfg: dict[str, Any],
    goal: str,
    qa_history: list[dict[str, str]],
    round_no: int,
) -> dict[str, Any]:
    """L1 单轮需求访谈：复述理解、提出带选项的关键问题、主动给出产品建议（可供 CLI 和 Web UI 复用）"""
    repo_map = build_repo_map(root, cfg.get("ignore_dirs", []))
    memory = load_memory(root, max_chars=800)
    use_continue = round_no > 1 and Path(cfg["l1_cmd"][0]).name.lower() == "agy"
    cmd = _l1_continue_cmd(cfg["l1_cmd"]) if use_continue else cfg["l1_cmd"]

    if use_continue:
        last_reply = qa_history[-1]["user"] if qa_history else ""
        prompt = f"""用户的最新回复：
{last_reply}

请基于刚才的讨论继续判断是否已经足够清晰来起草完整的项目蓝图。
如果还有关键方向/功能未明确，请再问 1~3 个最核心问题（自带 A/B/C 推荐选项）并给出主动建议；如果已经清晰，将 `ready_to_draft` 设为 true。
只输出一个合法 JSON 对象：
{{"understanding":"2句话复述目前对产品的理解","ready_to_draft":true或false,"questions":[{{"q":"问题","options":["A. 推荐选项","B. 备选"]}}],"suggestions":["主动建议/加分点子"],"north_star_notes":["目前已确认的用户核心产品原则"]}}"""
    else:
        qa_text = ""
        if qa_history:
            qa_text = "\n已进行的讨论记录：\n" + "\n".join(
                f"第{i}轮-L1理解：{h.get('understanding', '')}\n第{i}轮-用户回复：{h.get('user', '')}"
                for i, h in enumerate(qa_history, 1)
            )
        prompt = f"""你是项目总管兼产品合伙人（L1 决策层）。
用户想建造一个项目，但初始表达可能还不充分。你的首要任务是**先真正理解用户想做什么、主动启发他补充好点子、帮他明确方向和功能边界**，而不是急着盲猜写文档。

用户初始想法：{goal}
项目技术栈：{cfg.get("stacks", [])}
当前仓库文件树：
{repo_map}
{f"已有项目记忆：{memory}" if memory else ""}
{qa_text}

请先做一轮高效的启发式沟通：
1. 用 2 句话复述你理解的「用户想造什么、解决什么痛点」；
2. 提出本轮最影响方向的 2~3 个关键问题，**每个问题给出 A/B/C 选项（并标出推荐项）**，方便用户快速选择；
3. **主动给用户 2~3 个产品建议或加分点子**（包括建议做什么亮点、以及建议一期先砍掉什么）；
4. 如果需求已经非常具体明确，可直接设 `ready_to_draft: true`。

只输出一个合法 JSON 对象：
{{"understanding":"2句话复述目前理解","ready_to_draft":false,"questions":[{{"q":"问题","options":["A. 选项1（推荐）","B. 选项2","C. 选项3"]}}],"suggestions":["主动建议1","主动建议2"],"north_star_notes":["已确认的核心原则"]}}"""

    code, out, err = run_cli(cmd, prompt, cwd=root, role="L1-discover", detail=f"第 {round_no} 轮需求对齐与产品建议")
    if code != 0 or not out:
        sys.exit(f"[L1] 需求访谈调用失败：\n{err or out}")
    return extract_json(out, expect="dict")


def l1_generate_blueprint(
    root: Path,
    cfg: dict[str, Any],
    goal: str,
    qa_history: Optional[list[dict[str, str]]] = None,
) -> str:
    """生成完整 .ai/SPEC.md 项目蓝图（可供 CLI 和 Web UI 复用）"""
    repo_map = build_repo_map(root, cfg.get("ignore_dirs", []))
    playbooks = load_playbooks(cfg.get("stacks", []))
    memory = load_memory(root, max_chars=1000)
    memory_block = f"历史经验与避坑：\n{memory}\n" if memory else ""
    qa_block = ""
    if qa_history:
        lines = []
        for idx, h in enumerate(qa_history, 1):
            lines.append(f"### 第 {idx} 轮对齐")
            if h.get("understanding"):
                lines.append(f"- L1 理解：{h['understanding']}")
            if h.get("suggestions"):
                lines.append(f"- L1 建议：{'; '.join(h['suggestions'])}")
            if h.get("user"):
                lines.append(f"- 用户拍板：{h['user']}")
        qa_block = "已与用户多轮对齐的产品共识（必须严格落实）：\n" + "\n".join(lines) + "\n\n"

    prompt = f"""你是项目总管兼产品总设计师（L1 决策层）。
你的核心使命不是只写技术文档，而是**带领下面的小 AI 团队做出一个真正能让人使用、并且好用的项目**。
项目需求/目标：{goal}

{qa_block}项目技术栈：{cfg.get("stacks", [])}
默认测试命令参考：{cfg.get("verify_cmd") or "由你根据项目确定"}
默认静态检查参考：{cfg.get("lint_cmd") or "无"}

当前仓库文件树（本地脚本生成，无需重复遍历）：
{repo_map}

{memory_block}{playbooks}

请输出一份清晰、可执行、面向真实用户价值的项目设计蓝图（1500~2500 字），必须包含以下五个二级标题：
## 1. 项目定位、方向与目标
- 解决什么真实痛点、面向谁使用、什么场景下会觉得「真好用」
- 明确产品演进方向、本阶段核心目标，以及明确不做什么（Non-Goals）
## 2. 核心功能清单与用户体验流程
- 按优先级列出具体要实现的功能模块（每个功能写清用户操作/输入、系统输出、异常提示与好用标准）
- 描述端到端的用户使用路径或核心数据流
## 3. 核心架构与模块划分
- 关键目录/文件职责、核心接口与数据结构
## 4. 编码规范与边界禁区
- 必须包含：严禁修改 .ai/ 目录、严禁删改已有测试凑通过、严禁静默降级或敷衍实现
## 5. 统一校验与测试命令"""

    code, out, err = run_cli(cfg["l1_cmd"], prompt, cwd=root, role="L1-spec", detail="正在起草完整项目蓝图")
    if code != 0 or not out:
        sys.exit(f"[L1] 生成设计蓝图失败：\n{err or out}")
    return out.strip() + "\n"


def l1_refine_spec(root: Path, cfg: dict[str, Any], revision_note: str) -> str:
    """基于现有 .ai/SPEC.md 增量修订蓝图（可供 CLI 和 Web UI 复用）"""
    paths = ai_paths(root)
    if not paths["spec"].exists():
        sys.exit(f"缺少 {paths['spec']}，请先运行 `spec` 生成蓝图。")
    cur_spec = paths["spec"].read_text(encoding="utf-8")
    prompt = f"""你是项目总管兼产品总设计师（L1 决策层）。
以下是当前项目设计蓝图（.ai/SPEC.md）：
{cur_spec}

用户提出的修订意见：
{revision_note}

请直接输出修订后的完整项目蓝图（保留原有五大二级标题结构，精准落实用户的调整，不要丢失未要求改动的重要约束）。"""
    code, out, err = run_cli(cfg["l1_cmd"], prompt, cwd=root, role="L1-refine", detail="正在按你的意见修订蓝图")
    if code != 0 or not out:
        sys.exit(f"[L1] 修订蓝图失败：\n{err or out}")
    updated = out.strip() + "\n"
    paths["spec"].write_text(updated, encoding="utf-8")
    return updated


def l1_spec(
    root: Path,
    goal: str,
    one_shot: bool = False,
    refine: Optional[str] = None,
) -> None:
    cfg = preflight_check_models(root, ensure_initialized(root), ["l1"])
    paths = ai_paths(root)

    if refine:
        l1_refine_spec(root, cfg, refine)
        print(f"[L1] 已按你的意见更新 {paths['spec']}。")
        return

    # 显式 --one-shot 或非交互式终端（如自动化脚本）直接一步出蓝图
    if one_shot or not sys.stdin.isatty():
        spec_text = l1_generate_blueprint(root, cfg, goal)
        paths["spec"].write_text(spec_text, encoding="utf-8")
        print(f"[L1] 已生成 {paths['spec']}，请审阅后执行：plan \"具体任务范围\"")
        return

    # 交互式蓝图共创模式：多轮追问 + 主动建议 + 当场微调定稿
    print(f"\n=== [L1 产品共创模式] 初始想法：{goal} ===")
    print("提示：可直接回复选项（如 '1A 2B'）或补充想法；输入 'go' 立即生成蓝图；输入 'q' 退出并保存草稿。\n")

    qa_history: list[dict[str, str]] = []
    north_star: list[str] = []

    for round_no in range(1, 6):
        turn = l1_discovery_turn(root, cfg, goal, qa_history, round_no)
        understanding = str(turn.get("understanding", "")).strip()
        questions = turn.get("questions") or []
        suggestions = turn.get("suggestions") or []
        for note in turn.get("north_star_notes") or []:
            if note and note not in north_star:
                north_star.append(str(note))

        print(f"\n--- [L1 第 {round_no} 轮理解与建议] ---")
        if understanding:
            print(f"【我目前的理解】\n  {understanding}")
        if suggestions:
            print("\n【L1 主动给你的点子 / 建议】")
            for idx, s in enumerate(suggestions, 1):
                print(f"  💡 建议{idx}: {s}")
        if questions:
            print("\n【需要你拍板的关键问题】")
            for idx, qitem in enumerate(questions, 1):
                if isinstance(qitem, dict):
                    print(f"  Q{idx}. {qitem.get('q', '')}")
                    for opt in qitem.get("options") or []:
                        print(f"      {opt}")
                else:
                    print(f"  Q{idx}. {qitem}")

        ready = bool(turn.get("ready_to_draft", False))
        prompt_hint = (
            "\nL1 认为信息已足够，直接回车或输入 'go' 生成蓝图（也可继续补充意见，'q' 退出）："
            if ready
            else "\n你的回复（如 '1A 2B，采纳建议1' / 输入 'go' 直接出蓝图 / 'q' 退出）："
        )
        try:
            user_input = input(prompt_hint).strip()
        except EOFError:
            user_input = "go"

        if user_input.lower() in ("q", "quit", "exit"):
            paths["discovery"].write_text(
                json.dumps({"goal": goal, "qa_history": qa_history, "north_star": north_star}, ensure_ascii=False, indent=2),
                encoding="utf-8",
            )
            print(f"[L1] 已保存访谈草稿到 {paths['discovery']}，下次可继续。")
            return

        if user_input.lower() in ("go", "生成") or (ready and not user_input):
            break

        qa_history.append({"understanding": understanding, "suggestions": suggestions, "user": user_input})
        paths["discovery"].write_text(
            json.dumps({"goal": goal, "qa_history": qa_history, "north_star": north_star}, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )

    spec_text = l1_generate_blueprint(root, cfg, goal, qa_history=qa_history)
    paths["spec"].write_text(spec_text, encoding="utf-8")

    # 蓝图出稿后当场确认/微调循环
    while True:
        preview_lines = spec_text.splitlines()[:35]
        print("\n================ [L1 项目蓝图预览（前35行）] ================")
        print("\n".join(preview_lines))
        if len(spec_text.splitlines()) > 35:
            print(f"... (完整内容已写入 {paths['spec']})")
        print("============================================================")
        try:
            rev = input("\n满意请直接回车（或输入 y）锁定蓝图；如需调整请直接输入修改意见：").strip()
        except EOFError:
            rev = ""
        if not rev or rev.lower() in ("y", "yes", "ok", "满意"):
            break
        spec_text = l1_refine_spec(root, cfg, rev)

    append_north_star(root, north_star)
    print(f"\n[L1] 蓝图已锁定：{paths['spec']}" + ("（核心产品共识已同步到 .ai/memory.md）" if north_star else ""))
    print('下一步可执行：aiteam plan "第一阶段要落地的功能范围"')


def run_l2_cli(
    cfg: dict[str, Any],
    prompt: str,
    cwd: Path,
    role: str,
    task_id: Optional[str] = None,
    detail: str = "",
    expect_json: Optional[str] = None,
) -> tuple[int, str, str, bool]:
    """统一调用 L2；若运行时调用失败（非0退出/空输出/非合法JSON），自动无缝切换到 L1 替补执行。
    返回 (code, out, err, used_l1_fallback)。
    """
    code, out, err = run_cli(cfg["l2_cmd"], prompt, cwd=cwd, role=role, task_id=task_id, detail=detail)
    ok = (code == 0 and bool(out.strip()))
    fail_note = trim_failure_log(out, err, 200)
    if ok and expect_json:
        try:
            extract_json(out, expect=expect_json)
        except ValueError as exc:
            ok = False
            fail_note = f"返回非合法 JSON：{exc}"
            err = f"{err}\n{fail_note}".strip() if err else fail_note

    if ok:
        return code, out, err, False

    l1_cmd = cfg.get("l1_cmd") or []
    l2_cmd = cfg.get("l2_cmd") or []
    if l1_cmd and l1_cmd != l2_cmd:
        l1_name = Path(l1_cmd[0]).name
        l2_name = Path(l2_cmd[0]).name if l2_cmd else "L2"
        print(
            f"  ⚠️ [L2 运行时异常 -> L1 无缝替补] {role} ({l2_name}) 调用失败（{fail_note}），已立即切换 L1 ({l1_name}) 原地接棒！",
            flush=True,
        )
        debug_log(
            cwd,
            f"L2_FALLBACK_L1 [{task_id or 'system'}] {role}",
            f"l2_cmd={l2_cmd}\ncode={code}\nfail_note={fail_note}\n[STDOUT]\n{out[:1000]}\n[STDERR]\n{err[:1000]}",
            task_id=task_id,
        )
        sub_role = f"L1-sub-{role.replace('L2-', '')}"
        sub_detail = f"L2 异常，L1 无缝替补：{detail}" if detail else "L2 异常，L1 无缝替补"
        code2, out2, err2 = run_cli(l1_cmd, prompt, cwd=cwd, role=sub_role, task_id=task_id, detail=sub_detail)
        return code2, out2, err2, True

    return code, out, err, False


def l2_plan(root: Path, scope_goal: str, append: bool = False) -> None:
    cfg = preflight_check_models(root, ensure_initialized(root), ["l2"])
    paths = ai_paths(root)
    if not paths["spec"].exists():
        sys.exit(f"缺少 {paths['spec']}，请先运行 `spec \"项目目标\"`。")

    spec = paths["spec"].read_text(encoding="utf-8")
    repo_map = build_repo_map(root, cfg.get("ignore_dirs", []))
    memory = load_memory(root, max_chars=1500)

    existing_tasks: list[dict[str, Any]] = []
    next_index = 1
    existing_block = ""
    if append and paths["tasks"].exists():
        existing_tasks = json.loads(paths["tasks"].read_text(encoding="utf-8"))
        nums = [int(m.group(1)) for t in existing_tasks for m in [re.search(r"(\d+)$", str(t.get("id", "")))] if m]
        next_index = (max(nums) + 1) if nums else (len(existing_tasks) + 1)
        summary_lines = [f"- [{t['id']}] ({t.get('status', 'todo')}) {t['title']}" for t in existing_tasks]
        existing_block = (
            "已有任务清单（请勿重复，新任务请从 T"
            + str(next_index)
            + " 开始编号，如需依赖已有任务请填在 depends_on）：\n"
            + "\n".join(summary_lines)
            + "\n"
        )

    prompt = f"""你是产品经理兼项目交付负责人（L2 管理层）。
你的目标是把 L1 的产品蓝图拆解成一步步能让用户真正用起来、并且好用的增量交付任务。
严格依据以下 L1 项目设计蓝图：
{spec}

当前仓库文件树：
{repo_map}

{f"项目共享记忆：{memory}" if memory else ""}
{existing_block}
当前阶段需求：{scope_goal}

请根据当前阶段目标的复杂度与模块边界，合理拆解为若干个**粒度适中、可独立验证的功能闭环子任务**。
要求：
1. 只输出合法 JSON 数组，不要额外解释。
2. **动态决定任务数量（不硬限 6 个，也严禁过度拆碎）**：
   - 小范围需求可拆 2~4 个；中等需求可拆 5~10 个；完整大阶段可按模块拆 10~18 个；
   - **禁止拆得过细**（不要拆成几十上百个“改一行文案/加一个字段”的琐碎微任务），也禁止把多个互不相关的巨型模块硬塞进一个任务。
   - 每个任务应是一个完整可验收的功能切片，`files` 通常控制在 **1~5 个紧密关联文件**（建议将对应的业务文件与测试文件放在同一任务里，方便引擎自动开启双 L3 并行）。
3. **每个任务必须提供详尽的开发说明书，让 L3 拿到就能直接写对**：
   - `criteria`：明确写出**最终交付效果、正常路径、边界/异常情况表现与用户体验预期**，方便后续验收；
   - `spec_excerpt`：**详细写清本任务的技术设计与契约**（建议 300~800 字，不再限制 250 字）：包含涉及的模块/类名/函数名/组件名、API 路径与请求/响应字段名、关键状态流转与异常处理规则；
   - `implementation_steps`：按顺序列出 **3~6 条具体可执行的开发步骤**（精确到哪个文件做什么改动、补什么测试），让 L3 无需反复猜测或盲翻仓库。
4. 每个任务必须指定精确的 `files`（允许修改或新建的文件/glob），以及 `context_files`（只需阅读的参考文件）。
5. 若任务有先后依赖，填 `depends_on`（如 `["T1"]`）。

字段格式严格如下：
[{{"id":"T{next_index}","title":"任务标题","criteria":"明确交付效果、正常/异常表现与验收标准","files":["允许修改的文件"],"context_files":["只读参考文件"],"spec_excerpt":"详尽的接口契约、函数/组件名、数据结构与边界约束","implementation_steps":["1. 在某文件实现某函数/接口...","2. 在某组件联动状态与异常提示...","3. 在某测试文件补充正常与异常单测..."],"verify_cmd":"测试命令","depends_on":[],"skip_review":false,"status":"todo","retries":0}}]"""

    code, out, err, _ = run_l2_cli(
        cfg, prompt, cwd=root, role="L2-plan", detail="正在拆解可执行任务清单", expect_json="list"
    )
    if code != 0 or not out:
        sys.exit(f"[L2/L1] 拆解任务失败：\n{err or out}")

    tasks = extract_json(out, expect="list")
    used_ids = {t["id"] for t in existing_tasks}
    normalized: list[dict[str, Any]] = []
    cur_idx = next_index
    for t in tasks:
        tid = str(t.get("id") or f"T{cur_idx}")
        while tid in used_ids:
            cur_idx += 1
            tid = f"T{cur_idx}"
        used_ids.add(tid)
        cur_idx += 1
        normalized.append(
            {
                "id": tid,
                "title": t["title"],
                "criteria": t["criteria"],
                "files": t.get("files", []),
                "context_files": t.get("context_files", []),
                "spec_excerpt": t.get("spec_excerpt", ""),
                "implementation_steps": t.get("implementation_steps", []) if isinstance(t.get("implementation_steps"), list) else [],
                "verify_cmd": t.get("verify_cmd") or cfg.get("verify_cmd", ""),
                "depends_on": t.get("depends_on", []),
                "skip_review": bool(t.get("skip_review", False)),
                "status": t.get("status", "todo"),
                "retries": int(t.get("retries", 0)),
                "attempt_history": t.get("attempt_history", []),
            }
        )
    merged = existing_tasks + normalized if append else normalized
    paths["tasks"].write_text(json.dumps(merged, ensure_ascii=False, indent=2), encoding="utf-8")
    action_label = f"已追加 {len(normalized)} 个任务（总计 {len(merged)} 个）" if append else f"已生成 {len(normalized)} 个任务"
    print(f"[L2] {action_label}到 {paths['tasks']}，请核对后执行 `exec`。")


def _extract_plan_notes(stdout: str, max_chars: int = 500) -> str:
    """从 L3 输出中提取最后几条 Plan 摘要，避免步数耗尽后下一轮从零重新调研"""
    matches = re.findall(r"\[Plan step \d+\][^\n]*\n[^\n]+", stdout)
    if not matches:
        return ""
    notes = "\n".join(matches[-3:]).strip()
    return notes[-max_chars:]


def l3_code(root: Path, cfg: dict[str, Any], task: dict[str, Any], feedback: Optional[str]) -> tuple[bool, str]:
    paths = ai_paths(root)
    spec_text = paths["spec"].read_text(encoding="utf-8") if paths["spec"].exists() else ""
    hard_rules = extract_hard_rules(spec_text, int(cfg.get("spec_hard_rules_max_chars", 1500)))
    memory = load_memory(root, max_chars=int(cfg.get("memory_max_chars", 2400)))
    memory_block = f"[项目共享记忆]\n{memory}\n" if memory else ""
    skill_rules = load_role_playbooks("l3", task=task, stacks=cfg.get("stacks", []), is_retry=bool(feedback), max_chars=800)
    skill_block = f"[本任务专项技能规范]\n{skill_rules}\n" if skill_rules else ""
    ledger = format_attempt_ledger(task.get("attempt_history", []))
    max_steps = int(cfg.get("l3_max_steps", 120))
    edit_deadline = min(25, max(10, max_steps // 3))

    impl_steps = task.get("implementation_steps") or []
    impl_steps_block = ""
    if impl_steps:
        impl_steps_block = "- 推荐实现步骤：\n" + "\n".join(f"  {s}" for s in impl_steps) + "\n"

    prompt = f"""你是执行开发工程师（L3 执行层）。请直接修改代码完成以下任务。

[步数预算与执行纪律（共 {max_steps} 步，务必遵守）]
1. 用 `grep` 精准定位目标函数/行号，**不要通篇逐段阅读上千行文件**，严禁探查 `.ai/` 目录或与本任务无关的目录（如后端任务不要去翻前端文件）。
2. **必须在第 {edit_deadline} 步前开始实际修改代码**，绝不能把步数全部耗在只读调研上。
3. 最后预留至少 5 步运行验收命令并修复报错。

[全局硬规范]
{hard_rules}

{skill_block}{memory_block}
[当前任务]
- 编号：{task['id']}
- 标题：{task['title']}
- 验收标准：{task['criteria']}
- 详细设计与接口契约：{task.get('spec_excerpt') or '见全局硬规范'}
{impl_steps_block}- 允许修改/新建的文件（严禁改动其他文件）：{task['files']}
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
        max_steps=max_steps,
        detail="正在编写与自测代码",
    )
    if code != 0:
        print(f"  [L3 退出码 {code}] {trim_failure_log(out, err, 400)}", flush=True)
    hit_max_steps = "max steps reached" in (err + "\n" + out).lower()
    if hit_max_steps:
        print(f"  [警告] L3 达到最大步数上限 ({max_steps}) 提前中止", flush=True)
    return hit_max_steps, _extract_plan_notes(out)


def is_test_file(path_str: str) -> bool:
    p = _norm_rel(path_str).lower()
    name = Path(p).name
    parts = Path(p).parts
    if any(part in ("tests", "test", "__tests__") for part in parts[:-1]):
        return True
    if name.startswith("test_") or name.endswith("_test.py") or ".test." in name or ".spec." in name:
        return True
    return False


def split_task_files(files: list[str]) -> tuple[list[str], list[str]]:
    """将任务文件列表拆分为 (业务文件列表, 测试文件列表)"""
    biz: list[str] = []
    tests: list[str] = []
    for f in files:
        if is_test_file(f):
            tests.append(f)
        else:
            biz.append(f)
    return biz, tests


def _symlink_common_envs(root: Path, wt_dir: Path) -> None:
    """将主仓库的虚拟环境与依赖目录软链到 worktree（0 拷贝秒建）"""
    candidates = [".venv", "venv", "node_modules", "backend/.venv", "frontend/node_modules"]
    for rel in candidates:
        src = root / rel
        dst = wt_dir / rel
        if src.exists() and not dst.exists() and dst.parent.exists():
            try:
                dst.symlink_to(src)
            except OSError:
                pass


def l3_parallel_code(
    root: Path,
    cfg: dict[str, Any],
    task: dict[str, Any],
    round_no: int,
    biz_files: list[str],
    test_files: list[str],
    feedback: Optional[str],
) -> tuple[bool, str]:
    """同 Task 内双 L3 并行：L3A 写业务代码（主目录），L3B 写验收测试（独立 git worktree），完成后 0 冲突合并"""
    if not has_head_commit(root):
        return l3_code(root, cfg, task, feedback)

    wt_dir = ai_paths(root)["dir"] / "worktrees" / f"{_safe_task_id(task['id'])}-test"
    wt_dir.parent.mkdir(parents=True, exist_ok=True)
    if wt_dir.exists():
        sh(["git", "worktree", "remove", "--force", str(wt_dir)], cwd=root)
        shutil.rmtree(wt_dir, ignore_errors=True)

    wcode, wout, werr = sh(["git", "worktree", "add", "--detach", str(wt_dir), "HEAD"], cwd=root)
    if wcode != 0:
        print(f"  [并行降级] 创建 worktree 失败（{werr or wout}），退回单 L3 执行...", flush=True)
        return l3_code(root, cfg, task, feedback)

    _symlink_common_envs(root, wt_dir)

    paths = ai_paths(root)
    spec_text = paths["spec"].read_text(encoding="utf-8") if paths["spec"].exists() else ""
    hard_rules = extract_hard_rules(spec_text, int(cfg.get("spec_hard_rules_max_chars", 1500)))
    memory = load_memory(root, max_chars=int(cfg.get("memory_max_chars", 2000)))
    memory_block = f"[项目共享记忆]\n{memory}\n" if memory else ""
    max_steps = int(cfg.get("l3_max_steps", 120))
    edit_deadline = min(25, max(10, max_steps // 3))
    code_model = Path(cfg["l3_cmd"][0]).name

    biz_pb = load_role_playbooks("l3", task={"files": biz_files}, stacks=cfg.get("stacks", []), is_retry=bool(feedback), max_chars=700)
    test_pb = load_role_playbooks("r", task={"files": test_files}, max_chars=600)
    biz_pb_block = f"[业务开发技能规范]\n{biz_pb}\n" if biz_pb else ""
    test_pb_block = f"[测试质量红线]\n{test_pb}\n" if test_pb else ""
    fb_a_block = f"\n[需修复问题]\n{feedback}\n" if feedback else ""
    fb_b_block = f"\n[需补测/修复问题]\n{feedback}\n" if feedback else ""
    impl_steps = task.get("implementation_steps") or []
    impl_steps_block = ("- 推荐实现步骤：\n" + "\n".join(f"  {s}" for s in impl_steps) + "\n") if impl_steps else ""

    prompt_a = f"""你是业务实现工程师（L3A，与测试工程师 L3B 并行协作）。
[分工铁律] 你**只负责修改业务代码文件**，严禁修改任何测试文件（测试由 L3B 并行编写，稍后合并联测）。
[步数预算（共 {max_steps} 步）] 用 grep 精准定位，必须在第 {edit_deadline} 步前开始改代码，严禁翻查 `.ai/` 目录。

[全局硬规范]
{hard_rules}

{biz_pb_block}{memory_block}
[当前任务 - 业务侧]
- 编号：{task['id']}
- 标题：{task['title']}
- 验收标准：{task['criteria']}
- 详细设计与接口契约：{task.get('spec_excerpt') or '见全局硬规范'}
{impl_steps_block}- 允许修改的业务文件（严禁改动其他文件）：{biz_files}
- 建议先阅读的参考文件：{task.get('context_files', [])}
{fb_a_block}"""

    prompt_b = f"""你是独立测试工程师（L3B，与业务工程师 L3A 在隔离 worktree 中并行协作）。
[分工铁律] 你**只负责编写/完善测试文件**，严禁修改业务代码文件！请严格依据验收标准和接口约束写出真实、严格、覆盖正常与异常分支的断言（严禁零断言或假通过）。
[步数预算（共 {max_steps} 步）] 先阅读已有测试风格与接口签名，在第 {edit_deadline} 步前开始编写测试文件，严禁翻查 `.ai/` 目录。

[全局硬规范]
{hard_rules}

{test_pb_block}{memory_block}
[当前任务 - 测试侧]
- 编号：{task['id']}
- 标题：{task['title']}
- 验收标准（每一条都要有明确 assert）：{task['criteria']}
- 详细设计与接口契约：{task.get('spec_excerpt') or '见全局硬规范'}
{impl_steps_block}- 允许修改/新建的测试文件（严禁改动业务文件）：{test_files}
- 业务实现参考文件（只读）：{biz_files + list(task.get('context_files', []))}
- 最终联合验收命令：{task['verify_cmd']}
{fb_b_block}"""

    workers_state = [
        {"role": "L3A-biz", "label": "L3A 业务编码", "status": "running", "files": biz_files},
        {"role": "L3B-test", "label": "L3B 测试编写", "status": "running", "files": test_files},
    ]
    update_live_state(root, stage="l3_code", detail="双 L3 并行中（L3A 写业务 + L3B 写测试）", parallel_workers=workers_state)
    record_flow_step(root, task["id"], task["title"], round_no, "l3a_biz", "L3A 业务编码", code_model, "running", summary=f"并行编写业务文件 ({len(biz_files)} 个)")
    record_flow_step(root, task["id"], task["title"], round_no, "l3b_test", "L3B 测试编写", code_model, "running", summary=f"并行编写测试文件 ({len(test_files)} 个)")
    print(f"  ⚡ [双 L3 并行启动] L3A 业务={biz_files} | L3B 测试={test_files}", flush=True)

    res_a: dict[str, Any] = {"hit_max": False, "notes": "", "dur": 0.0}
    res_b: dict[str, Any] = {"hit_max": False, "notes": "", "dur": 0.0}

    def run_a() -> None:
        t0 = time.monotonic()
        code, out, err = run_cli(cfg["l3_cmd"], prompt_a, cwd=root, role="L3A-biz", task_id=task["id"], max_steps=max_steps, detail="并行编写业务代码", project_root=root)
        dur = round(time.monotonic() - t0, 1)
        hit = "max steps reached" in (err + "\n" + out).lower()
        res_a.update({"hit_max": hit, "notes": _extract_plan_notes(out), "dur": dur})
        workers_state[0]["status"] = "warn" if hit else ("ok" if code == 0 else "error")
        update_live_state(root, parallel_workers=workers_state)
        record_flow_step(root, task["id"], task["title"], round_no, "l3a_biz", "L3A 业务编码", code_model, "warn" if hit else "ok", duration_s=dur, summary="达到步数上限" if hit else "业务代码编写完成")

    def run_b() -> None:
        t0 = time.monotonic()
        code, out, err = run_cli(cfg["l3_cmd"], prompt_b, cwd=wt_dir, role="L3B-test", task_id=task["id"], max_steps=max_steps, detail="并行编写验收测试", project_root=root)
        dur = round(time.monotonic() - t0, 1)
        hit = "max steps reached" in (err + "\n" + out).lower()
        res_b.update({"hit_max": hit, "notes": _extract_plan_notes(out), "dur": dur})
        workers_state[1]["status"] = "warn" if hit else ("ok" if code == 0 else "error")
        update_live_state(root, parallel_workers=workers_state)
        record_flow_step(root, task["id"], task["title"], round_no, "l3b_test", "L3B 测试编写", code_model, "warn" if hit else "ok", duration_s=dur, summary="达到步数上限" if hit else "测试代码编写完成")

    ta = threading.Thread(target=run_a, daemon=True)
    tb = threading.Thread(target=run_b, daemon=True)
    ta.start()
    tb.start()
    ta.join()
    tb.join()

    # 将 L3B 在隔离 worktree 中合法改动的测试文件 0 冲突合并回主工作区
    merged_tests: list[str] = []
    try:
        b_changed = get_changed_files(wt_dir)
        for xy, rel in b_changed:
            if not is_allowed_file(rel, test_files):
                continue
            src = wt_dir / rel
            dst = root / rel
            if "D" in xy and not src.exists():
                dst.unlink(missing_ok=True)
            elif src.is_file():
                dst.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(src, dst)
            merged_tests.append(rel)
    finally:
        sh(["git", "worktree", "remove", "--force", str(wt_dir)], cwd=root)
        shutil.rmtree(wt_dir, ignore_errors=True)
        update_live_state(root, parallel_workers=[])

    merge_summary = f"0 冲突合并 {len(merged_tests)} 个测试文件：{merged_tests}" if merged_tests else "L3B 未产生新测试改动"
    print(f"  🔀 [双 L3 合并完成] {merge_summary}", flush=True)
    debug_log(root, f"PARALLEL_MERGE [{task['id']}] round={round_no}", merge_summary, task_id=task["id"])
    record_flow_step(root, task["id"], task["title"], round_no, "merge", "合并业务+测试", "git", "ok", summary=merge_summary)

    combined_notes = "\n".join(x for x in [res_a["notes"], res_b["notes"]] if x)
    return bool(res_a["hit_max"] or res_b["hit_max"]), combined_notes


def _filter_safe_add_files(candidates: list[str]) -> list[str]:
    banned_suffixes = (".lock",)
    banned_names = {"package-lock.json", "pnpm-lock.yaml", "yarn.lock", "uv.lock", "Cargo.lock"}
    safe: list[str] = []
    for raw in candidates:
        p = _norm_rel(str(raw).strip())
        if not p or p.startswith("/") or ".." in Path(p).parts:
            continue
        if p == ".ai" or p.startswith(".ai/"):
            continue
        name = Path(p).name
        if name in banned_names or name.endswith(banned_suffixes):
            continue
        safe.append(p)
    return safe[:3]


def l2_propose_solution(root: Path, cfg: dict[str, Any], task: dict[str, Any], feedback: str) -> tuple[str, list[str]]:
    """【L2 上级出方案】当 L3 连续 2 次因相同原因被打回时，L2 给出精确修改方案（可审慎增补白名单文件）再交 L3 执行"""
    ledger = format_attempt_ledger(task.get("attempt_history", []))
    prompt = f"""你是上级 Tech Lead（L2）。执行层 L3 在以下任务连续 2 次卡在相同原因上，请你给出**精准、一步到位的修改方案**，让 L3 照着改就能过。
- 任务：[{task['id']}] {task['title']}
- 验收标准：{task['criteria']}
- 当前允许修改的文件：{task['files']}
- 验收命令：{task['verify_cmd']}

{ledger}

最新失败信息：
{feedback}

请只输出一个合法 JSON 对象：
{{"plan": "精确到文件名、函数名、具体怎么改的分步骤方案（300字内）", "add_files": ["仅当现有 files 确实遗漏了必须修改的关联文件时填写，最多2个，否则留空数组"]}}"""
    code, out, err, _ = run_l2_cli(
        cfg, prompt, cwd=root, role="L2-plan-fix", task_id=task["id"],
        detail="L3 连续同错，L2 正在制定解决方案", expect_json="dict",
    )
    if code != 0 or not out:
        return f"请仔细核对失败日志并换一种实现思路：\n{feedback[:600]}", []
    try:
        res = extract_json(out, expect="dict")
        plan = str(res.get("plan", "")).strip() or out[:800]
        add_files = _filter_safe_add_files(res.get("add_files") or [])
        return plan, add_files
    except ValueError:
        return out[:800], []


def l2_direct_fix(root: Path, cfg: dict[str, Any], task: dict[str, Any], feedback: str) -> bool:
    """【L2 亲自下场改代码】当 L2 出的方案交给 L3 仍无法通过时，L2 亲自出手修改代码（若 L2 不可用则自动由 L1 替补）。
    返回 used_l1_fallback（True 表示已由 L1 亲自替补完成）。
    """
    ledger = format_attempt_ledger(task.get("attempt_history", []))
    prompt = f"""你是上级 Tech Lead（L2）。你的方案交由 L3 执行后仍未通过，现在请你**亲自下场修改代码**解决此问题（你的改动将由 L1 审查）：
- 任务：[{task['id']}] {task['title']}
- 验收标准：{task['criteria']}
- 允许修改的文件：{task['files']}
- 验证命令：{task['verify_cmd']}

{ledger}

最新失败信息：
{feedback}

注意：仅修改 {task['files']}，结束后请确保 `{task['verify_cmd']}` 全绿通过。"""
    code, out, err, used_l1 = run_l2_cli(
        cfg, prompt, cwd=root, role="L2-fix", task_id=task["id"], detail="L2 亲自下场修改代码"
    )
    if code != 0:
        who = "L1 替补" if used_l1 else "L2"
        print(f"  [{who} 直接修复退出码 {code}] {trim_failure_log(out, err, 400)}", flush=True)
    return used_l1


def l1_review(root: Path, cfg: dict[str, Any], task: dict[str, Any], diff_text: str) -> tuple[bool, str, str, str]:
    """【L1 审查官】当 L2 亲自下场改代码时，由 L1 独立审查（职责分离，禁止 L2 自审）"""
    prompt = f"""你是项目总管（L1 决策层）。本次代码由 **L2 亲自下场修改**，请你作为上级独立审查其代码质量、功能内容与实际效果是否完全达标。

任务：[{task['id']}] {task['title']}
预期效果与验收标准：{task['criteria']}
允许修改的文件：{task['files']}

{diff_text}

审查铁律：
1. **只审查上方提供的本次工作区 Diff**，严禁翻查历史旧 commit。
2. 重点判断代码逻辑是否严谨、功能与体验是否符合预期且好用。
3. 只输出一个合法 JSON 对象：
{{"approved": true或false, "reason": "具体通过或打回理由", "handoff": "通过时填写1句交接摘要，未通过留空", "lesson": "值得后续任务避坑的规则，否则留空"}}"""
    code, out, err = run_cli(cfg["l1_cmd"], prompt, cwd=root, role="L1-review", task_id=task["id"], detail="L2 亲自改码，由 L1 独立审查")
    if code != 0 or not out:
        return False, f"L1 审查调用失败：{err or out}", "", ""
    try:
        res = extract_json(out, expect="dict")
    except ValueError as exc:
        return False, f"L1 审查返回非 JSON：{exc}", "", ""
    return (
        bool(res.get("approved")),
        str(res.get("reason", "")),
        str(res.get("handoff", "")),
        str(res.get("lesson", "")),
    )


def l1_propose_solution(root: Path, cfg: dict[str, Any], task: dict[str, Any], feedback: str) -> dict[str, Any]:
    """【L1 终极诊断】L2 亲自出手仍未解决时，L1 决定：亲自接管修代码，还是确属外部硬阻塞需人类介入"""
    ledger = format_attempt_ledger(task.get("attempt_history", []))
    prompt = f"""你是项目总管（L1 决策层）。任务 [{task['id']}] {task['title']} 经过 L3 和 L2 亲自修复仍未通过。
- 验收标准：{task['criteria']}
- 允许修改的文件：{task['files']}
- 验收命令：{task['verify_cmd']}

{ledger}

最新失败信息：
{feedback}

请做出决策（只输出一个合法 JSON 对象）：
- 若属于代码/架构/测试难题，请选 `takeover` 由你 L1 亲自下场解决，并给出简短思路与可选增补文件 `add_files`；
- 仅当属于外部硬阻塞（如缺少 API Key、缺少本地模型文件、需人类拍板改产品需求）时，才选 `human_needed`。

{{"action": "takeover或human_needed", "plan": "具体修复思路或给用户的说明", "add_files": []}}"""
    code, out, err = run_cli(cfg["l1_cmd"], prompt, cwd=root, role="L1-diagnose", task_id=task["id"], detail="L2 未能解决，L1 正在决策接管方案")
    if code != 0 or not out:
        return {"action": "takeover", "plan": feedback[:500], "add_files": []}
    try:
        res = extract_json(out, expect="dict")
        return {
            "action": str(res.get("action", "takeover")),
            "plan": str(res.get("plan", "")),
            "add_files": _filter_safe_add_files(res.get("add_files") or []),
        }
    except ValueError:
        return {"action": "takeover", "plan": out[:600], "add_files": []}


def l1_direct_fix(root: Path, cfg: dict[str, Any], task: dict[str, Any], plan: str, feedback: str) -> None:
    """【L1 亲自下场终极解决】由最强模型直接修改代码并跑通验证"""
    ledger = format_attempt_ledger(task.get("attempt_history", []))
    prompt = f"""你是项目总管（L1 决策层）。L3 与 L2 均未能通过本任务，现在请你**亲自下场修改代码**彻底解决：
- 任务：[{task['id']}] {task['title']}
- 验收标准：{task['criteria']}
- 允许修改的文件：{task['files']}
- 验收命令：{task['verify_cmd']}

你的诊断思路：{plan}

{ledger}

最新失败信息：
{feedback}

请仅修改 {task['files']}，并确保 `{task['verify_cmd']}` 全部通过。"""
    code, out, err = run_cli(cfg["l1_cmd"], prompt, cwd=root, role="L1-fix", task_id=task["id"], detail="L1 亲自下场终极修复")
    if code != 0:
        print(f"  [L1 直接修复退出码 {code}] {trim_failure_log(out, err, 400)}", flush=True)


def r_code_review(root: Path, cfg: dict[str, Any], task: dict[str, Any], diff_text: str) -> tuple[bool, str]:
    """【R 代码检查员 (DeepSeek 只读)】在 L2 内容验收前先做工程与代码质量把关"""
    paths = ai_paths(root)
    spec_text = paths["spec"].read_text(encoding="utf-8") if paths["spec"].exists() else ""
    hard_rules = extract_hard_rules(spec_text, 1000)
    r_playbook = load_role_playbooks("r", task=task, max_chars=600)
    r_pb_block = f"\n[代码审计专项清单]\n{r_playbook}\n" if r_playbook else ""

    prompt = f"""你是严格的代码检查员（角色 R，只读检查，严禁修改任何文件）。
你的职责是在提交给产品/内容负责人（L2）验收之前，先拦截所有代码层面的缺陷。

[全局编码红线]
{hard_rules}
{r_pb_block}
[当前任务]
- 编号：[{task['id']}] {task['title']}
- 验收标准：{task['criteria']}
- 允许修改的文件：{task['files']}

[本次工作区变更 Diff]
{diff_text}

检查铁律：
1. **你已经拿到了完整的本次工作区 Diff**；请直接基于 Diff 审查（最多只做 0~3 次只读核对，严禁大范围翻仓库耗尽步数，严禁执行 `git log` 翻查历史旧提交，严禁修改文件）。
2. 重点检查：逻辑 Bug、空值/异常边界处理、是否违背分层或编码红线、是否存在硬编码/注释断言/假通过、关键路径是否缺少单测。
3. 不要纠结代码风格洁癖；有问题请精确指出文件名与原因，没问题直接放行给 L2 审内容与效果。
4. **必须只输出一个合法 JSON 对象**（不要输出长篇大论导致截断）：
{{"approved": true或false, "reason": "具体通过或打回给 L3 修复的技术理由"}}"""

    r_steps = int(cfg.get("r_max_steps", 8))
    code, out, err = run_cli(
        cfg["r_cmd"],
        prompt,
        cwd=root,
        role="R-review",
        task_id=task["id"],
        max_steps=r_steps,
        detail="正在审查代码质量与边界缺陷",
    )

    # 第 1 层解析
    if code == 0 and out:
        try:
            res = extract_json(out, expect="dict")
            return bool(res.get("approved")), str(res.get("reason", ""))
        except ValueError:
            pass

    # 第 2 层兜底：R 耗尽步数或输出非 JSON 时，用纯文本无工具指令原地重试一次（不惩罚 L3！）
    print("  [R 重试] R 首轮未输出合法 JSON，正在以禁止调用工具模式快速重试一次...", flush=True)
    retry_prompt = (
        "【严禁调用任何工具，直接回答！】\n"
        f"请直接根据以下 Diff 判断任务 [{task['id']}] {task['title']} 的代码质量是否通过（验收标准：{task['criteria']}）。\n"
        "只输出一行合法 JSON，不要任何解释：\n"
        '{"approved": true或false, "reason": "简短理由"}\n\n'
        f"{diff_text[:6000]}"
    )
    code2, out2, _ = run_cli(
        cfg["r_cmd"],
        retry_prompt,
        cwd=root,
        role="R-review-retry",
        task_id=task["id"],
        max_steps=3,
        detail="无工具模式重试输出 JSON",
    )
    if code2 == 0 and out2:
        try:
            res2 = extract_json(out2, expect="dict")
            return bool(res2.get("approved")), str(res2.get("reason", ""))
        except ValueError:
            pass

    # 第 3 层兜底：若 R 两次都无法产出合法 JSON，属于 R 自身格式故障，不误杀 L3，直接转交 L2 严格验收
    warn_msg = "代码检查员 R 两次未输出合法 JSON（已跳过 R，直接交由 L2 严格验收）"
    print(f"  [R 降级放行] {warn_msg}", flush=True)
    return True, warn_msg


def l2_review(root: Path, cfg: dict[str, Any], task: dict[str, Any], diff_text: str) -> tuple[bool, str, str, str, bool, bool]:
    """【L2 内容与效果验收官】在 R 通过代码检查后，审核功能内容与实际效果是否符合预期且好用。
    若 L2 运行时调用失败或输出非 JSON，自动无缝切换 L1 原地替补验收，绝不误判为 L3 代码被打回。
    返回 (approved, reason, handoff, lesson, used_l1_fallback, infra_error)。
    """
    l2_pb = load_role_playbooks("l2", task=task, max_chars=500)
    l2_pb_block = f"\n[前端与体验验收标准]\n{l2_pb}\n" if l2_pb else ""
    prompt = f"""你是产品内容与交付效果验收官（L2 管理层）。
代码质量与单测已经由代码检查员 R 审核通过；你的核心职责是**审核内容、产品效果与易用性**，带领小 AI 做出真正能让人使用且好用的项目。
{l2_pb_block}
任务：[{task['id']}] {task['title']}
预期效果与验收标准：{task['criteria']}
允许修改的文件：{task['files']}

{diff_text}

验收铁律：
1. **只审查上方提供的本次工作区 Diff**；严禁执行 `git log` 去翻查或指责历史上已经提交的旧 commit。
2. 重点判断：本次实现的**功能内容、交互逻辑、输出/错误提示、实际效果**是否与任务预期和项目方向存在偏差？是否真正好用、完整、不敷衍？
3. 若发现与预期效果有偏差，直接打回并给出清晰的产品/内容修正方向；若通过，顺便提炼 1 句跨任务交接便签。
4. 只输出一个合法 JSON 对象：
{{"approved": true或false, "reason": "具体通过或打回理由（聚焦功能内容与实际效果）", "handoff": "通过时填写1句交接摘要，未通过留空", "lesson": "若发现了值得后续任务避坑的环境/架构/产品规则则写1句，否则留空"}}"""

    code, out, err, used_l1 = run_l2_cli(
        cfg, prompt, cwd=root, role="L2-review", task_id=task["id"],
        detail="正在验收内容效果与需求一致度", expect_json="dict",
    )
    who = "L1 替补验收" if used_l1 else "L2 内容验收"
    if code != 0 or not out:
        return False, f"{who}调用失败：{trim_failure_log(out, err, 400)}", "", "", used_l1, True
    try:
        res = extract_json(out, expect="dict")
    except ValueError as exc:
        return False, f"{who}返回非 JSON：{exc}", "", "", used_l1, True
    return (
        bool(res.get("approved")),
        str(res.get("reason", "")),
        str(res.get("handoff", "")),
        str(res.get("lesson", "")),
        used_l1,
        False,
    )


def judge_same_failure_reason(
    root: Path,
    cfg: dict[str, Any],
    task: dict[str, Any],
    prev_entry: dict[str, Any],
    cur_entry: dict[str, Any],
) -> tuple[bool, str]:
    """用快速、无工具的 DeepSeek 裁判（含签名精确匹配快速通道）判断连续两次打回是否属于同一个根因错误。
    返回 (is_same_reason, explanation)。
    """
    sig_prev = str(prev_entry.get("sig") or "")
    sig_cur = str(cur_entry.get("sig") or "")
    if sig_prev and sig_prev == sig_cur:
        return True, f"错误签名完全一致 (sig={sig_cur})"

    prev_txt = str(prev_entry.get("reason") or prev_entry.get("summary") or "")[:900]
    cur_txt = str(cur_entry.get("reason") or cur_entry.get("summary") or "")[:900]
    prompt = (
        "【严禁调用任何工具，直接回答！】\n"
        f"任务：[{task['id']}] {task['title']}\n"
        "请判断以下连续两次任务被打回的根本原因，是否属于「同一个错误/同一类未解决的根因」"
        "（例如同一函数 Bug、同一缺失功能、同一测试/接口报错反复未修好），"
        "还是「两个不同的问题」（例如第1次问题已修好，第2次暴露了新问题或不同模块的缺陷）。\n\n"
        f"[上一次打回 | 第 {prev_entry.get('round')} 轮 | 阶段: {prev_entry.get('stage')}]\n{prev_txt}\n\n"
        f"[本次打回 | 第 {cur_entry.get('round')} 轮 | 阶段: {cur_entry.get('stage')}]\n{cur_txt}\n\n"
        "只输出一行合法 JSON，不要任何解释：\n"
        '{"same_reason": true或false, "reason": "一句话判断依据"}'
    )
    judge_cmd = cfg.get("r_cmd") or cfg.get("l3_cmd")
    code, out, _ = run_cli(
        judge_cmd,
        prompt,
        cwd=root,
        role="R-judge",
        task_id=task["id"],
        max_steps=2,
        detail="判断连续两次打回是否同一根因",
    )
    if code == 0 and out:
        try:
            res = extract_json(out, expect="dict")
            same = bool(res.get("same_reason", False))
            why = str(res.get("reason", "")).strip() or ("判定为同一根因" if same else "判定为不同问题")
            return same, why
        except ValueError:
            pass
    return False, "语义判重未返回合法 JSON，保守按不同问题继续"


def l1_escalate(root: Path, cfg: dict[str, Any], task: dict[str, Any], last_feedback: str) -> str:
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
    text = advice or err or ""
    print("\n--- [L1 熔断建议] ---")
    print(text)
    print("---------------------")
    return text


def save_tasks(root: Path, tasks: list[dict[str, Any]]) -> None:
    ai_paths(root)["tasks"].write_text(json.dumps(tasks, ensure_ascii=False, indent=2), encoding="utf-8")


def dependencies_ready(task: dict[str, Any], status_map: dict[str, str]) -> tuple[bool, list[str]]:
    deps = task.get("depends_on", [])
    unmet = [d for d in deps if status_map.get(d) != "done"]
    return len(unmet) == 0, unmet


def overlapping_blocked_tasks(task: dict[str, Any], tasks: list[dict[str, Any]]) -> list[str]:
    """检测是否有已熔断(blocked)任务与当前任务共用同一批修改文件，避免文件冲突强跑"""
    my_files = {_norm_rel(f) for f in task.get("files", [])}
    if not my_files:
        return []
    conflicts: list[str] = []
    for other in tasks:
        if other["id"] == task["id"] or other.get("status") != "blocked":
            continue
        other_files = {_norm_rel(f) for f in other.get("files", [])}
        if my_files & other_files:
            conflicts.append(other["id"])
    return conflicts


def ensure_feature_branch(root: Path, branch_name: str) -> tuple[str, str]:
    """切换到或创建独立功能分支，返回 (原分支名, 目标分支名)"""
    _, orig, _ = sh(["git", "rev-parse", "--abbrev-ref", "HEAD"], cwd=root)
    if orig == branch_name:
        return orig, branch_name
    exists_code, _, _ = sh(["git", "show-ref", "--verify", "--quiet", f"refs/heads/{branch_name}"], cwd=root)
    if exists_code == 0:
        code, out, err = sh(["git", "checkout", branch_name], cwd=root)
    else:
        code, out, err = sh(["git", "checkout", "-b", branch_name], cwd=root)
    if code != 0:
        sys.exit(f"切换功能分支 `{branch_name}` 失败：\n{err or out}")
    print(f"[分支隔离] 已切换到功能分支 `{branch_name}`（原分支 `{orig}`，完成后可自行 merge 或删除）", flush=True)
    return orig, branch_name


def print_report(root: Path, since_iso: Optional[str] = None, header: str = "AI Team 运行简报") -> None:
    paths = ai_paths(root)
    hist_file = paths["history"]
    events: list[dict[str, Any]] = []
    if hist_file.exists():
        for line in hist_file.read_text(encoding="utf-8", errors="replace").splitlines():
            if not line.strip():
                continue
            try:
                ev = json.loads(line)
                if since_iso and ev.get("ts", "") < since_iso:
                    continue
                events.append(ev)
            except json.JSONDecodeError:
                continue

    role_stats: dict[str, dict[str, float]] = {}
    total_s = 0.0
    total_in_chars = 0
    total_out_chars = 0
    for ev in events:
        r = str(ev.get("role", "unknown"))
        st = role_stats.setdefault(r, {"calls": 0, "duration": 0.0, "in_chars": 0, "out_chars": 0})
        st["calls"] += 1
        dur = float(ev.get("duration_s", 0.0))
        st["duration"] += dur
        st["in_chars"] += int(ev.get("prompt_chars", 0))
        st["out_chars"] += int(ev.get("output_chars", 0))
        total_s += dur
        total_in_chars += int(ev.get("prompt_chars", 0))
        total_out_chars += int(ev.get("output_chars", 0))

    print(f"\n================ {header} ================")
    if paths["tasks"].exists():
        tasks = json.loads(paths["tasks"].read_text(encoding="utf-8"))
        done = sum(1 for t in tasks if t.get("status") == "done")
        blocked = sum(1 for t in tasks if t.get("status") == "blocked")
        todo = len(tasks) - done - blocked
        print(f"任务进度：done={done} | blocked={blocked} | todo={todo}（共 {len(tasks)}）")
    if not events:
        print("调用统计：暂无记录")
    else:
        est_tokens = (total_in_chars + total_out_chars) // 3
        print(f"调用总计：{len(events)} 次 | 总耗时 {total_s:.1f}s | 估算消耗约 {est_tokens:,} tokens（按字符粗估）")
        for role, st in sorted(role_stats.items()):
            print(
                f"  - {role:12s}: {int(st['calls']):2d} 次 | {st['duration']:6.1f}s | "
                f"in={int(st['in_chars']):,} chars / out={int(st['out_chars']):,} chars"
            )
    print("================================================\n")


def execute_all(
    root: Path,
    only_task: Optional[str] = None,
    allow_dirty: bool = False,
    no_review: bool = False,
    dry_run: bool = False,
    continue_on_block: bool = False,
    branch: Optional[str] = None,
    parallel_l3: Optional[bool] = None,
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

    orig_branch: Optional[str] = None
    active_branch: Optional[str] = None
    if not dry_run:
        if branch is not None:
            target_branch = branch or f"aiteam/{datetime.now().strftime('%Y%m%d-%H%M')}"
            orig_branch, active_branch = ensure_feature_branch(root, target_branch)
        needed_roles = ["l1", "l2", "l3"] if no_review else ["l1", "l2", "r", "l3"]
        cfg = preflight_check_models(root, cfg, needed_roles)

    run_start_iso = now_iso()
    tasks: list[dict[str, Any]] = json.loads(paths["tasks"].read_text(encoding="utf-8"))
    max_total_attempts = max(int(cfg.get("max_retries", 3)), int(cfg.get("max_total_attempts", 6)))
    done_count = 0
    blocked_ids: list[str] = []

    def _next_escalation_stage(cur_stage: str, task_obj: dict[str, Any], hist: list[dict[str, Any]]) -> str:
        """升级规则：
        - l3_normal：连续 2 次被打回时，先比对错误签名，不一致则调用轻量 DeepSeek 裁判判定是否同一根因；
          仅当确认「同一根因卡壳 2 次」或累计失败达到 max_retries（默认 3 次）时，才升级到 l2_guide（L2 出方案给 L3）。
        - l2_guide -> l2_takeover -> l1_takeover。
        """
        if cur_stage == "l3_normal":
            if len(hist) >= 2:
                same, judge_why = judge_same_failure_reason(root, cfg, task_obj, hist[-2], hist[-1])
                debug_log(
                    root,
                    f"ESCALATION_JUDGE [{task_obj['id']}] same={same}",
                    f"why={judge_why}\nprev={hist[-2]}\ncur={hist[-1]}",
                    task_id=task_obj["id"],
                )
                if same:
                    print(f"  [判重升级 -> L2 出方案] 确认连续 2 次同一根因：{judge_why}", flush=True)
                    return "l2_guide"
                l3_cap = max(2, int(cfg.get("max_retries", 3)))
                if len(hist) >= l3_cap:
                    print(f"  [次数上限 -> L2 出方案] 已累计打回 {len(hist)} 次（虽非同因：{judge_why}），升级 L2 协助", flush=True)
                    return "l2_guide"
                print(f"  [判重放行 -> L3 自修] 两次为不同问题（{judge_why}），暂不打扰 L2，继续由 L3 修复", flush=True)
            return "l3_normal"
        if cur_stage == "l2_guide":
            return "l2_takeover"
        if cur_stage == "l2_takeover":
            return "l1_takeover"
        return "l1_takeover"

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
        file_conflicts = overlapping_blocked_tasks(t, tasks)
        if file_conflicts:
            print(f"[跳过] [{t['id']}] {t['title']} 与已熔断任务 {file_conflicts} 存在重叠修改文件，暂不跳过执行。")
            continue

        if dry_run:
            print(f"[Dry-Run] 将执行 [{t['id']}] {t['title']} | files={t['files']} | verify={t['verify_cmd']}")
            continue

        print(f"\n>>> 开始推进 [{t['id']}] {t['title']}")
        feedback: Optional[str] = t.get("last_feedback") or None
        last_sig: Optional[str] = None
        t.setdefault("attempt_history", [])
        esc_stage: str = str(t.get("esc_stage") or "l3_normal")
        human_stop_reason: Optional[str] = None

        while int(t.get("retries", 0)) < max_total_attempts:
            round_no = int(t.get("retries", 0)) + 1
            print(f"  ▶ 第 {round_no}/{max_total_attempts} 轮 [模式: {esc_stage}]", flush=True)
            update_live_state(
                root,
                status="running",
                task_id=t["id"],
                task_title=t["title"],
                stage="l3_code",
                round=round_no,
                max_retries=max_total_attempts,
            )

            hit_max_steps = False
            plan_notes = ""
            actor = "L3"
            t_code0 = time.monotonic()

            if esc_stage == "l2_guide":
                # 连续 2 次同因 -> 上级 L2 先出精确方案，交回 L3 执行
                print("  [升级 L2 出方案] 连续失败，请 L2 制定精确修复方案交由 L3 执行...", flush=True)
                l2_plan_text, add_files = l2_propose_solution(root, cfg, t, feedback or "请分析前序失败原因")
                if add_files:
                    existing_set = set(t.get("files", []))
                    added = [f for f in add_files if f not in existing_set]
                    if added:
                        t["files"] = list(t.get("files", [])) + added
                        save_tasks(root, tasks)
                        print(f"  [L2 增补白名单] 已安全追加允许修改文件：{added}", flush=True)
                guided_feedback = (
                    f"【上级 L2 指定的修复方案（请严格按此执行）】\n{l2_plan_text}\n\n"
                    f"【上一轮完整打回/报错详情】\n{feedback or ''}"
                )
                code_model = Path(cfg["l3_cmd"][0]).name
                record_flow_step(root, t["id"], t["title"], round_no, "l3_code", "L2方案→L3执行", code_model, "running", summary="按 L2 方案执行修复中...", detail=l2_plan_text)
                hit_max_steps, plan_notes = l3_code(root, cfg, t, guided_feedback)
                record_flow_step(
                    root, t["id"], t["title"], round_no, "l3_code", "L2方案→L3执行", code_model,
                    "warn" if hit_max_steps else "ok",
                    duration_s=time.monotonic() - t_code0,
                    summary="达到步数上限" if hit_max_steps else "已按 L2 方案完成编码",
                    detail=l2_plan_text,
                )
            elif esc_stage == "l2_takeover":
                # L2 方案交由 L3 仍未通过 -> 上级 L2 亲自下场改代码（若 L2 异常则自动由 L1 替补亲修）
                actor = "L2"
                code_model = Path(cfg["l2_cmd"][0]).name
                record_flow_step(root, t["id"], t["title"], round_no, "l3_code", "L2 亲自修复", code_model, "running", summary="L2 方案交 L3 仍未过，L2 亲自下场修改代码...")
                print("  [升级 L2 亲修] L2 亲自下场修改代码（完成后将由 L1 独立审查）...", flush=True)
                used_l1_fix = l2_direct_fix(root, cfg, t, feedback or "")
                if used_l1_fix:
                    actor = "L1"
                    code_model = Path(cfg["l1_cmd"][0]).name
                    record_flow_step(root, t["id"], t["title"], round_no, "l3_code", "L1 替补亲修", code_model, "ok", duration_s=time.monotonic() - t_code0, summary="L2 不可用，已由 L1 无缝替补完成修复")
                else:
                    record_flow_step(root, t["id"], t["title"], round_no, "l3_code", "L2 亲自修复", code_model, "ok", duration_s=time.monotonic() - t_code0, summary="L2 亲自修复完成，等待门禁与 L1 审查")
            elif esc_stage == "l1_takeover":
                # L2 亲自出手仍未通过 -> 最高级 L1 诊断决策，必要时 L1 亲自下场解决
                decision = l1_propose_solution(root, cfg, t, feedback or "")
                if decision.get("action") == "human_needed":
                    human_stop_reason = decision.get("plan") or "L1 判定存在外部硬阻塞，需要人类介入处理。"
                    print(f"  [L1 请求人类介入] {human_stop_reason}", flush=True)
                    break
                add_files = decision.get("add_files") or []
                if add_files:
                    existing_set = set(t.get("files", []))
                    added = [f for f in add_files if f not in existing_set]
                    if added:
                        t["files"] = list(t.get("files", [])) + added
                        save_tasks(root, tasks)
                        print(f"  [L1 增补白名单] 已安全追加允许修改文件：{added}", flush=True)
                actor = "L1"
                code_model = Path(cfg["l1_cmd"][0]).name
                record_flow_step(root, t["id"], t["title"], round_no, "l3_code", "L1 终极亲修", code_model, "running", summary="L1 亲自下场终极修复...", detail=decision.get("plan", ""))
                print("  [升级 L1 亲修] L2 仍未解决，由 L1 亲自下场修改代码...", flush=True)
                l1_direct_fix(root, cfg, t, decision.get("plan", ""), feedback or "")
                record_flow_step(root, t["id"], t["title"], round_no, "l3_code", "L1 终极亲修", code_model, "ok", duration_s=time.monotonic() - t_code0, summary="L1 终极修复完成", detail=decision.get("plan", ""))
            else:
                use_parallel = (parallel_l3 if parallel_l3 is not None else bool(cfg.get("parallel_l3_split", True)))
                biz_files, test_files = split_task_files(t.get("files", []))
                if use_parallel and round_no == 1 and biz_files and test_files:
                    hit_max_steps, plan_notes = l3_parallel_code(root, cfg, t, round_no, biz_files, test_files, feedback)
                else:
                    code_model = Path(cfg["l3_cmd"][0]).name
                    record_flow_step(root, t["id"], t["title"], round_no, "l3_code", "L3 编码", code_model, "running", summary="正在编写与自测代码...")
                    hit_max_steps, plan_notes = l3_code(root, cfg, t, feedback)
                    record_flow_step(
                        root, t["id"], t["title"], round_no, "l3_code", "L3 编码", code_model,
                        "warn" if hit_max_steps else "ok",
                        duration_s=time.monotonic() - t_code0,
                        summary="达到步数上限提前中止" if hit_max_steps else "编码完成，进入门禁检查",
                    )

            # 0 & 1. 全量变更扫描（含 untracked 新文件）+ 零改动拦截 + 越界回滚
            update_live_state(root, stage="gates", detail="检查文件边界与静态门禁")
            print("  · [门禁 1/3] 检查文件变更与边界...", flush=True)
            changed = get_changed_files(root)
            illegal = [rel for _, rel in changed if not is_allowed_file(rel, t.get("files", []))]
            debug_log(
                root,
                f"GATE_BOUNDARY [{t['id']}] round={round_no}",
                f"hit_max_steps={hit_max_steps}\nchanged={changed}\nallowed={t.get('files', [])}\nillegal={illegal}",
                task_id=t["id"],
            )
            def _fail_round(stage_name: str, sig_val: str, short_summary: str, full_fb: str) -> None:
                nonlocal feedback, esc_stage
                feedback = full_fb
                t["retries"] = round_no
                t["last_feedback"] = full_fb[:4000]
                t["attempt_history"].append(
                    {
                        "round": round_no,
                        "stage": stage_name,
                        "sig": sig_val,
                        "summary": short_summary[:220],
                        "reason": full_fb[:600],
                    }
                )
                esc_stage = _next_escalation_stage(esc_stage, t, t["attempt_history"])
                t["esc_stage"] = esc_stage
                save_tasks(root, tasks)

            if not changed and not t.get("allow_empty_diff", False):
                if hit_max_steps:
                    msg = (
                        "上一轮耗尽全部步数只读代码，未修改任何文件（changed=[]）。"
                        "本轮严禁再大范围通读无关文件，请直接用 grep 定位目标函数并立刻开始编辑！"
                    )
                else:
                    msg = "上一轮未修改任何文件（changed=[]），已拦截空 Diff，请实际修改目标文件并满足验收标准后再结束。"
                if plan_notes:
                    msg += f"\n\n[上一轮已完成的分析结论，可直接复用无需重读]\n{plan_notes}"
                print(f"  [零改动拦截] 第 {round_no} 次打回（跳过测试与审查）...", flush=True)
                record_flow_step(
                    root, t["id"], t["title"], round_no, "boundary", "边界检查", "local", "reject",
                    summary="未修改任何文件（零改动拦截）", outcome="rejected", reject_by="零改动门禁", reject_reason=msg,
                )
                _fail_round("no_change", failure_signature("no_change", "empty"), msg, msg)
                continue

            if illegal:
                rollback_changes(root, changed)
                msg = f"越界修改/创建了未授权文件：{illegal}，已全部回滚，仅允许：{t['files']}"
                print(f"  [越界拦截] {msg}", flush=True)
                record_flow_step(
                    root, t["id"], t["title"], round_no, "boundary", "边界检查", "local", "reject",
                    summary=f"越界修改了 {len(illegal)} 个未授权文件（已回滚）", outcome="rejected", reject_by="文件边界门禁", reject_reason=msg,
                )
                _fail_round("boundary", failure_signature("boundary", msg), msg, msg)
                continue

            record_flow_step(
                root, t["id"], t["title"], round_no, "boundary", "边界检查", "local", "ok",
                summary=f"通过（共改动 {len(changed)} 个白名单文件）",
            )

            # 2. 可选静态检查（0 Token 门禁）
            lint_cmd = (t.get("lint_cmd") or cfg.get("lint_cmd") or "").strip()
            if lint_cmd:
                print(f"  · [门禁 2/3] 运行静态检查：{lint_cmd}", flush=True)
                t_l0 = time.monotonic()
                lcode, lout, lerr = sh(lint_cmd, cwd=root, shell=True)
                debug_log(
                    root,
                    f"GATE_LINT [{t['id']}] round={round_no} | code={lcode}",
                    f"cmd={lint_cmd}\n\n[STDOUT]\n{lout}\n\n[STDERR]\n{lerr}",
                    task_id=t["id"],
                )
                if lcode != 0:
                    trimmed = trim_failure_log(lout, lerr, 1600)
                    print(f"  [静态检查未通过] 第 {round_no} 次打回...", flush=True)
                    record_flow_step(
                        root, t["id"], t["title"], round_no, "lint", "静态检查", "local", "reject",
                        duration_s=time.monotonic() - t_l0, summary="静态检查未通过", detail=trimmed,
                        outcome="rejected", reject_by="静态检查", reject_reason=trimmed[-500:],
                    )
                    _fail_round("lint", failure_signature("lint", trimmed), trimmed[-200:].replace("\n", " "), f"静态检查 `{lint_cmd}` 失败：\n{trimmed}")
                    continue
                record_flow_step(root, t["id"], t["title"], round_no, "lint", "静态检查", "local", "ok", duration_s=time.monotonic() - t_l0, summary="通过")

            # 3. 确定性测试硬校验
            verify_cmd = (t.get("verify_cmd") or cfg.get("verify_cmd") or "").strip()
            if verify_cmd:
                print(f"  · [门禁 3/3] 运行验收命令：{verify_cmd}", flush=True)
                t_v0 = time.monotonic()
                vcode, vout, verr = sh(verify_cmd, cwd=root, shell=True)
                debug_log(
                    root,
                    f"GATE_VERIFY [{t['id']}] round={round_no} | code={vcode}",
                    f"cmd={verify_cmd}\n\n[STDOUT]\n{vout}\n\n[STDERR]\n{verr}",
                    task_id=t["id"],
                )
                if vcode != 0:
                    trimmed = trim_failure_log(vout, verr, 2200)
                    sig = failure_signature("verify", trimmed)
                    print(f"  [测试未通过] 第 {round_no} 次打回 (sig={sig})...", flush=True)
                    record_flow_step(
                        root, t["id"], t["title"], round_no, "verify", "单元测试", "local", "reject",
                        duration_s=time.monotonic() - t_v0, summary=f"测试失败 (sig={sig})", detail=trimmed,
                        outcome="rejected", reject_by="单元测试", reject_reason=trimmed[-600:],
                    )
                    fb = f"验证命令 `{verify_cmd}` 失败：\n{trimmed}"
                    if sig == last_sig:
                        fb = "注意：与上一轮报错完全相同，请换一种排查思路！\n" + fb
                    last_sig = sig
                    _fail_round("verify", sig, trimmed[-200:].replace("\n", " "), fb)
                    continue
                record_flow_step(root, t["id"], t["title"], round_no, "verify", "单元测试", "local", "ok", duration_s=time.monotonic() - t_v0, summary="全部测试通过")

            # 4. 代码检查员 R 初审 -> 上级审查（L3 改码由 L2 审；L2 亲自改码由 L1 独立审；L1 亲修过 R 与单测直接通过）
            handoff = ""
            lesson = ""
            if not no_review and not t.get("skip_review", False):
                diff_text = get_filtered_diff(root, changed, cfg)
                r_model = Path(cfg["r_cmd"][0]).name

                update_live_state(root, stage="r_review", detail="代码检查员 R 审查代码中")
                record_flow_step(root, t["id"], t["title"], round_no, "r_review", "R 代码检查", r_model, "running", summary="正在审查代码质量...")
                t_r0 = time.monotonic()
                r_ok, r_reason = r_code_review(root, cfg, t, diff_text)
                debug_log(
                    root,
                    f"GATE_R_REVIEW [{t['id']}] round={round_no} | approved={r_ok}",
                    r_reason,
                    task_id=t["id"],
                )
                if not r_ok:
                    print(f"  [R 代码检查打回] {r_reason}", flush=True)
                    record_flow_step(
                        root, t["id"], t["title"], round_no, "r_review", "R 代码检查", r_model, "reject",
                        duration_s=time.monotonic() - t_r0, summary=f"代码检查未通过，打回 {actor}", detail=r_reason,
                        outcome="rejected", reject_by="R 代码检查", reject_reason=r_reason,
                    )
                    _fail_round("r_review", failure_signature("r_review", r_reason), r_reason, f"代码检查员 R 未通过：{r_reason}")
                    continue
                record_flow_step(
                    root, t["id"], t["title"], round_no, "r_review", "R 代码检查", r_model, "ok",
                    duration_s=time.monotonic() - t_r0, summary=r_reason[:120] or "代码质量通过", detail=r_reason,
                )

                if actor == "L2":
                    # 职责分离：L2 亲自下场改的代码，必须由 L1 独立审查！
                    l1_model = Path(cfg["l1_cmd"][0]).name
                    print(f"  [R 代码检查通过] L2 亲自修改的代码 -> 转交 L1 ({l1_model}) 独立审查...", flush=True)
                    update_live_state(root, stage="l2_review", detail="L2 亲自改码，由 L1 独立审查中")
                    record_flow_step(root, t["id"], t["title"], round_no, "l2_review", "L1 独立审查", l1_model, "running", summary="正在由 L1 独立审查 L2 代码...")
                    t_rev0 = time.monotonic()
                    ok, reason, handoff, lesson = l1_review(root, cfg, t, diff_text)
                    debug_log(root, f"GATE_L1_REVIEW [{t['id']}] round={round_no} | approved={ok}", f"reason={reason}\nhandoff={handoff}\nlesson={lesson}", task_id=t["id"])
                    if not ok:
                        print(f"  [L1 审查打回] {reason}", flush=True)
                        if lesson:
                            append_memory(root, t["id"], t["title"], "", lesson)
                        record_flow_step(
                            root, t["id"], t["title"], round_no, "l2_review", "L1 独立审查", l1_model, "reject",
                            duration_s=time.monotonic() - t_rev0, summary="L1 审查未通过", detail=reason,
                            outcome="rejected", reject_by="L1 独立审查", reject_reason=reason,
                        )
                        _fail_round("l1_review", failure_signature("l1_review", reason), reason, f"L1 独立审查未通过：{reason}")
                        continue
                    record_flow_step(root, t["id"], t["title"], round_no, "l2_review", "L1 独立审查", l1_model, "ok", duration_s=time.monotonic() - t_rev0, summary=reason[:120] or "L1 审查通过", detail=reason)
                elif actor == "L3":
                    l2_model = Path(cfg["l2_cmd"][0]).name
                    print(f"  [R 代码检查通过] {r_reason[:120]} -> 转交 L2 ({l2_model}) 验收内容与效果...", flush=True)
                    update_live_state(root, stage="l2_review", detail="L2 验收功能内容与效果中")
                    record_flow_step(root, t["id"], t["title"], round_no, "l2_review", "L2 内容验收", l2_model, "running", summary="正在验收功能内容与效果...")
                    t_l20 = time.monotonic()
                    ok, reason, handoff, lesson, used_l1, infra_error = l2_review(root, cfg, t, diff_text)
                    rev_label = "L1 替补验收" if used_l1 else "L2 内容验收"
                    rev_model = Path(cfg["l1_cmd"][0]).name if used_l1 else l2_model
                    debug_log(
                        root,
                        f"GATE_L2_REVIEW [{t['id']}] round={round_no} | approved={ok} | used_l1={used_l1} | infra_error={infra_error}",
                        f"reason={reason}\nhandoff={handoff}\nlesson={lesson}",
                        task_id=t["id"],
                    )
                    if infra_error:
                        # L2 与 L1 均出现运行时调用异常：绝不误杀 L3，也不触发 L2 出方案，直接带警告放行（单测与 R 均已通过）
                        warn_txt = f"{rev_label} 服务异常（已跳过内容验收，避免误伤 L3）：{reason[:240]}"
                        print(f"  ⚠️ [验收服务异常放行] {warn_txt}", flush=True)
                        record_flow_step(
                            root, t["id"], t["title"], round_no, "l2_review", rev_label, rev_model, "warn",
                            duration_s=time.monotonic() - t_l20, summary="L2/L1 调用异常，已带警告放行（未惩罚 L3）", detail=reason,
                        )
                    elif not ok:
                        print(f"  [{rev_label}打回] {reason}", flush=True)
                        if lesson:
                            append_memory(root, t["id"], t["title"], "", lesson)
                            print(f"  [记忆沉淀] 已将 {rev_label} 指出的架构/产品教训写入 .ai/memory.md", flush=True)
                        record_flow_step(
                            root, t["id"], t["title"], round_no, "l2_review", rev_label, rev_model, "reject",
                            duration_s=time.monotonic() - t_l20, summary="内容/效果未通过，打回 L3", detail=reason,
                            outcome="rejected", reject_by=rev_label, reject_reason=reason,
                        )
                        _fail_round("l2_review", failure_signature("l2_review", reason), reason, f"{rev_label}未通过：{reason}")
                        continue
                    else:
                        record_flow_step(
                            root, t["id"], t["title"], round_no, "l2_review", rev_label, rev_model, "ok",
                            duration_s=time.monotonic() - t_l20, summary=reason[:120] or "内容与效果通过", detail=reason,
                        )
                else:
                    # actor == "L1"：L1 亲自修复且已过门禁与 R 审查
                    record_flow_step(root, t["id"], t["title"], round_no, "l2_review", "L1 终极签收", Path(cfg["l1_cmd"][0]).name, "ok", summary="L1 亲自修复并通过单测与 R 审查")

            # 5. 提交代码 + 写入共享记忆
            update_live_state(root, stage="commit", detail="正在提交代码并同步共享记忆")
            committed = stage_and_commit(root, changed, f"feat({t['id']}): {t['title']}")
            if not committed:
                print(f"  [提示] [{t['id']}] 没有需要提交的文件改动。")
            t["status"] = "done"
            t.pop("last_feedback", None)
            t.pop("esc_stage", None)
            save_tasks(root, tasks)
            append_memory(root, t["id"], t["title"], handoff or f"由 {actor} 完成并通过校验", lesson)
            record_flow_step(
                root, t["id"], t["title"], round_no, "commit", "提交入库", "git", "ok",
                summary=f"已提交 {len(changed)} 个文件并沉淀记忆（执行者：{actor}）", task_status="done", outcome="passed",
            )
            done_count += 1
            print(f"<<< [{t['id']}] 验收通过并已提交（最终完成者：{actor}）！")
            break

        if t.get("status") != "done":
            t["status"] = "blocked"
            blocked_ids.append(t["id"])
            save_tasks(root, tasks)
            advice = human_stop_reason or l1_escalate(root, cfg, t, feedback or "未知失败")
            log_file = debug_log(root, f"TASK_BLOCKED [{t['id']}]", advice, task_id=t["id"])
            record_flow_step(
                root, t["id"], t["title"], 0, task_status="blocked", escalation_advice=advice,
            )
            notify_macos(cfg, "AI Team 需要人工介入", f"[{t['id']}] {t['title']} 已达救援上限或需人类拍板")
            if continue_on_block:
                leftover = get_changed_files(root)
                if leftover:
                    patch_file = task_folder(root, t["id"]) / "blocked.patch"
                    patch_file.write_text(get_filtered_diff(root, leftover, cfg), encoding="utf-8")
                    rollback_changes(root, leftover)
                    print(f"  [工作区已清理] {t['id']} 未通过改动已备份至 {patch_file.relative_to(root)}", flush=True)
                print(f"!!! [{t['id']}] 已标记 blocked 并跳过，继续执行其他无冲突任务（日志：{log_file}）...", flush=True)
                continue
            print_report(root, since_iso=run_start_iso, header="本次执行简报（已停机待介入）")
            clear_live_state(root)
            sys.exit(f"!!! [{t['id']}] 经三级救援仍需人工介入，详细日志见 {log_file} !!!")

    if not dry_run:
        clear_live_state(root)
        print_report(root, since_iso=run_start_iso, header="本次执行简报")
        if active_branch and orig_branch and active_branch != orig_branch:
            print(f"[分支提示] 本次改动已隔离在 `{active_branch}`，体验满意后执行 `git checkout {orig_branch} && git merge {active_branch}`。")
        summary_msg = f"完成 {done_count} 个任务" + (f"，熔断 {len(blocked_ids)} 个({','.join(blocked_ids)})" if blocked_ids else "")
        notify_macos(cfg, "AI Team 执行完成", f"{root.name}：{summary_msg}")


def quick_fix(
    root: Path,
    goal: str,
    files: Optional[list[str]] = None,
    verify_cmd_override: Optional[str] = None,
    no_review: bool = False,
    no_commit: bool = False,
    allow_dirty: bool = False,
) -> None:
    """独立开发快修模式：跳过 SPEC/tasks.json，单次 L3 改完 + 测试 + R 代码检查"""
    cfg = ensure_initialized(root)
    if not allow_dirty:
        dirty = get_changed_files(root)
        if dirty:
            preview = ", ".join(rel for _, rel in dirty[:5])
            sys.exit(f"工作区存在未提交改动（{preview} 等 {len(dirty)} 个文件），请先 commit/stash 或传 `--allow-dirty`。")

    needed_roles = ["l3"] if no_review else ["l3", "r"]
    cfg = preflight_check_models(root, cfg, needed_roles)

    verify_cmd = (verify_cmd_override if verify_cmd_override is not None else cfg.get("verify_cmd", "")).strip()
    allowed_files = files or []
    task: dict[str, Any] = {
        "id": "quick",
        "title": goal[:60],
        "criteria": goal,
        "files": allowed_files if allowed_files else ["*"],
        "context_files": allowed_files,
        "spec_excerpt": "轻量快修任务：最小改动直击根因，严禁无关重构或修改 .ai/ 目录。",
        "verify_cmd": verify_cmd,
        "attempt_history": [],
    }

    print(f"\n>>> [Quick 快修] {goal}")
    feedback: Optional[str] = None
    max_retries = max(2, int(cfg.get("max_retries", 3)))
    run_start_iso = now_iso()

    for round_no in range(1, max_retries + 1):
        print(f"  ▶ 第 {round_no}/{max_retries} 轮", flush=True)
        hit_max_steps, plan_notes = l3_code(root, cfg, task, feedback)
        changed = get_changed_files(root)
        debug_log(root, f"QUICK_BOUNDARY round={round_no}", f"changed={changed}\nallowed={allowed_files}", task_id="quick")

        if not changed:
            msg = "未修改任何文件，请直接定位并修复问题。" + (f"\n{plan_notes}" if plan_notes else "")
            print(f"  [零改动拦截] 第 {round_no} 次打回...", flush=True)
            feedback = msg
            task["attempt_history"].append({"round": round_no, "stage": "no_change", "summary": msg[:200]})
            continue

        if allowed_files:
            illegal = [rel for _, rel in changed if not is_allowed_file(rel, allowed_files)]
            if illegal:
                rollback_changes(root, changed)
                msg = f"越界修改了 {illegal}，仅允许修改 {allowed_files}"
                print(f"  [越界拦截] {msg}", flush=True)
                feedback = msg
                task["attempt_history"].append({"round": round_no, "stage": "boundary", "summary": msg[:200]})
                continue

        if verify_cmd:
            print(f"  · 运行验证：{verify_cmd}", flush=True)
            vcode, vout, verr = sh(verify_cmd, cwd=root, shell=True)
            debug_log(root, f"QUICK_VERIFY round={round_no} | code={vcode}", f"{vout}\n{verr}", task_id="quick")
            if vcode != 0:
                trimmed = trim_failure_log(vout, verr, 2000)
                print(f"  [验证未通过] 第 {round_no} 次打回...", flush=True)
                feedback = f"验证命令 `{verify_cmd}` 失败：\n{trimmed}"
                task["attempt_history"].append({"round": round_no, "stage": "verify", "summary": trimmed[-180:].replace("\n", " ")})
                continue

        if not no_review:
            diff_text = get_filtered_diff(root, changed, cfg)
            r_ok, r_reason = r_code_review(root, cfg, task, diff_text)
            if not r_ok:
                print(f"  [R 代码检查打回] {r_reason}", flush=True)
                feedback = f"代码检查员 R 未通过：{r_reason}"
                task["attempt_history"].append({"round": round_no, "stage": "r_review", "summary": r_reason[:200]})
                continue
            print(f"  [R 代码检查通过] {r_reason[:120]}", flush=True)

        if not no_commit:
            stage_and_commit(root, changed, f"fix(quick): {goal[:60]}")
            print("<<< [Quick 快修] 验证通过并已提交！")
        else:
            print("<<< [Quick 快修] 验证通过（已按 --no-commit 保留在工作区未提交）。")
        print_report(root, since_iso=run_start_iso, header="Quick 快修简报")
        notify_macos(cfg, "AI Team 快修完成", f"{root.name}：{goal[:50]}")
        return

    print_report(root, since_iso=run_start_iso, header="Quick 快修简报（未通过）")
    notify_macos(cfg, "AI Team 快修失败", f"{root.name}：{goal[:50]}")
    sys.exit(f"!!! [Quick 快修] 连续 {max_retries} 轮未通过，详情见 {task_log_path(root, 'quick')} !!!")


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
    cfg = preflight_check_models(root, cfg, ["l2"])
    prompt = f"""请将以下项目共享记忆压缩到 800 字以内，严格保留两部分：
1. ## Project Lessons (环境与避坑)
2. ## Handoff Notes (已完成任务交接) — 把多条历史交接合并成当前有效接口/模块状态事实，删掉过时冗余。

原始内容：
{text}"""
    code, out, err, _ = run_l2_cli(cfg, prompt, cwd=root, role="L2-compact", detail="正在压缩共享记忆")
    if code != 0 or not out:
        sys.exit(f"压缩记忆失败：\n{err or out}")
    mem_file.write_text(out.strip() + "\n", encoding="utf-8")
    print(f"已压缩 {mem_file}（{len(text)} -> {len(out)} 字符）。")


def discover_task_logs(root: Path) -> list[tuple[str, Path]]:
    """统一发现 .ai/tasks/<id>/run.log 与旧版 .ai/logs/*.log，按最近修改倒序排列"""
    paths = ai_paths(root)
    by_name: dict[str, Path] = {}
    if paths["logs_dir"].exists():
        for p in paths["logs_dir"].glob("*.log"):
            by_name[p.stem] = p
    if paths["tasks_dir"].exists():
        for d in paths["tasks_dir"].iterdir():
            run_log = d / "run.log"
            if d.is_dir() and run_log.exists():
                by_name[d.name] = run_log
    items = list(by_name.items())
    items.sort(key=lambda kv: kv[1].stat().st_mtime, reverse=True)
    return items


def handle_logs(
    root: Path,
    task_id: Optional[str] = None,
    lines: int = 80,
    show_all: bool = False,
    list_only: bool = False,
    clear: bool = False,
) -> None:
    logs_dir = ai_paths(root)["logs_dir"]
    tasks_dir = ai_paths(root)["tasks_dir"]
    if clear:
        if task_id:
            target = task_log_path(root, task_id)
            target.unlink(missing_ok=True)
            print(f"已清空日志：{target}")
        else:
            if logs_dir.exists():
                for f in logs_dir.glob("*.log*"):
                    f.unlink(missing_ok=True)
            if tasks_dir.exists():
                for f in tasks_dir.glob("*/run.log*"):
                    f.unlink(missing_ok=True)
            print(f"已清空所有任务日志。")
        return

    log_items = discover_task_logs(root)
    if list_only:
        if not log_items:
            print("暂无任务日志。")
            return
        print("任务日志列表：")
        for name, p in log_items:
            flow_md = tasks_dir / name / "flow.md"
            extra = f" | 历史流程: {flow_md.relative_to(root)}" if flow_md.exists() else ""
            print(f"  - {name}: {p.relative_to(root)} ({p.stat().st_size} bytes){extra}")
        return

    if task_id:
        log_file = dict(log_items).get(task_id) or task_log_path(root, task_id)
    elif log_items:
        log_file = log_items[0][1]
    else:
        print("暂无任务日志。")
        return

    if not log_file.exists():
        print(f"未找到日志：{log_file}")
        return

    text = log_file.read_text(encoding="utf-8", errors="replace")
    if show_all:
        print(text)
    else:
        tail = text.splitlines()[-lines:]
        print("\n".join(tail))
    avail = ", ".join(name for name, _ in log_items) if log_items else log_file.stem
    print(f"\n[当前日志] {log_file} | 可选任务日志: {avail}")


def build_parser() -> argparse.ArgumentParser:
    root_common = argparse.ArgumentParser(add_help=False)
    root_common.add_argument("-C", "--dir", dest="dir", default=".", help="目标项目路径（默认当前目录）")

    sub_common = argparse.ArgumentParser(add_help=False)
    sub_common.add_argument("-C", "--dir", dest="sub_dir", default=None, help="目标项目路径（默认当前目录）")

    parser = argparse.ArgumentParser(
        prog="aiteam",
        parents=[root_common],
        description="AI Team 协作工作流（L1 产品蓝图 / L2 拆解与内容验收 / R 代码检查 / L3 执行 + 实时分任务日志）",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_init = sub.add_parser("init", parents=[sub_common], help="初始化当前项目 .ai/ 配置与 git exclude")
    p_init.add_argument("--force", action="store_true", help="重新探测并覆盖 .ai/config.json")

    p_spec = sub.add_parser("spec", parents=[sub_common], help="L1 交互式共创或修订项目蓝图 .ai/SPEC.md")
    p_spec.add_argument("goal", nargs="?", default="", help="项目初始想法或产品需求（使用 --refine 时可省略）")
    p_spec.add_argument("--one-shot", action="store_true", help="跳过多轮交互访谈，直接一步生成蓝图")
    p_spec.add_argument("--refine", default=None, help="基于现有 .ai/SPEC.md 提出增量修订意见")

    p_plan = sub.add_parser("plan", parents=[sub_common], help="L2 根据蓝图拆解任务 .ai/tasks.json")
    p_plan.add_argument("scope", help="本阶段需求范围")
    p_plan.add_argument("--append", action="store_true", help="在已有 tasks.json 末尾追加新任务，不覆盖历史任务")

    p_exec = sub.add_parser("exec", parents=[sub_common], help="执行 L3 -> R(代码检查) -> L2(内容效果验收) 闭环")
    p_exec.add_argument("--task", help="仅执行指定任务 ID")
    p_exec.add_argument("--allow-dirty", action="store_true", help="允许工作区存在未提交改动时执行")
    p_exec.add_argument("--no-review", action="store_true", help="跳过 R 与 L2 审查以进一步节省 Token")
    p_exec.add_argument("--dry-run", action="store_true", help="仅预览待执行任务，不实际调用 AI")
    p_exec.add_argument("--continue-on-block", action="store_true", help="某任务熔断后不中止，继续执行其他无依赖任务")
    p_exec.add_argument("--branch", nargs="?", const="", default=None, help="自动切到独立功能分支执行（可指定分支名，省略则自动生成）")
    p_exec.add_argument("--no-parallel-l3", action="store_true", help="关闭同任务内双 L3 并行（L3A 写业务 + L3B 写测试）")

    p_quick = sub.add_parser("quick", parents=[sub_common], help="轻量快修模式：跳过 SPEC/tasks.json，单次 L3 + 测试 + R 检查")
    p_quick.add_argument("goal", help="要快速修复的问题或微调需求")
    p_quick.add_argument("--files", nargs="*", help="可选：限制允许修改的文件路径/glob")
    p_quick.add_argument("--verify", dest="verify_cmd", default=None, help="可选：覆盖验证命令（传空字符串跳过测试）")
    p_quick.add_argument("--no-review", action="store_true", help="跳过 R 代码检查")
    p_quick.add_argument("--no-commit", action="store_true", help="改完保留在工作区，不自动 git commit")
    p_quick.add_argument("--allow-dirty", action="store_true", help="允许工作区有未提交改动时执行")

    sub.add_parser("status", parents=[sub_common], help="查看当前项目任务进度")
    sub.add_parser("report", parents=[sub_common], help="查看本项目累计运行耗时与估算消耗简报")

    p_mem = sub.add_parser("memory", parents=[sub_common], help="查看或压缩项目共享记忆 .ai/memory.md")
    p_mem.add_argument("--compact", action="store_true", help="调用 L2 压缩早期交接记录")

    p_logs = sub.add_parser("logs", parents=[sub_common], help="查看或清理按任务拆分的实时日志 .ai/logs/<task>.log")
    p_logs.add_argument("--task", help="指定任务 ID（如 T1、T2、system；默认显示最新修改的日志）")
    p_logs.add_argument("-n", "--lines", type=int, default=80, help="显示最后 N 行（默认 80）")
    p_logs.add_argument("--all", action="store_true", help="显示全部日志")
    p_logs.add_argument("--list", action="store_true", help="列出所有任务日志文件")
    p_logs.add_argument("--clear", action="store_true", help="清空指定任务或全部日志")

    p_ui = sub.add_parser("ui", parents=[sub_common], help="启动零依赖本地可视化控制台（不影响命令行使用）")
    p_ui.add_argument("--port", type=int, default=8765, help="监听端口（默认 8765）")
    p_ui.add_argument("--no-open", action="store_true", help="启动时不自动打开浏览器")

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
        if not args.refine and not args.goal:
            sys.exit('请提供项目想法，例如：aiteam spec "我想做一个..."，或使用 --refine "修改意见"。')
        l1_spec(root, args.goal, one_shot=args.one_shot, refine=args.refine)
    elif args.command == "plan":
        l2_plan(root, args.scope, append=args.append)
    elif args.command == "exec":
        execute_all(
            root,
            only_task=args.task,
            allow_dirty=args.allow_dirty,
            no_review=args.no_review,
            dry_run=args.dry_run,
            continue_on_block=args.continue_on_block,
            branch=args.branch,
            parallel_l3=False if args.no_parallel_l3 else None,
        )
    elif args.command == "quick":
        quick_fix(
            root,
            goal=args.goal,
            files=args.files,
            verify_cmd_override=args.verify_cmd,
            no_review=args.no_review,
            no_commit=args.no_commit,
            allow_dirty=args.allow_dirty,
        )
    elif args.command == "status":
        show_status(root)
    elif args.command == "report":
        print_report(root, header="项目累计运行简报")
    elif args.command == "memory":
        handle_memory(root, compact=args.compact)
    elif args.command == "logs":
        handle_logs(
            root,
            task_id=args.task,
            lines=args.lines,
            show_all=args.all,
            list_only=args.list,
            clear=args.clear,
        )
    elif args.command == "ui":
        sys.path.insert(0, str(AI_TEAM_HOME))
        import web as web_ui

        web_ui.serve(root, port=args.port, open_browser=not args.no_open)


if __name__ == "__main__":
    main()
