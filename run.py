#!/usr/bin/env python3
from __future__ import annotations

import argparse
import difflib
import fnmatch
import hashlib
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
import traceback
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional

AI_TEAM_HOME = Path(__file__).resolve().parent
PLAYBOOKS_DIR = AI_TEAM_HOME / "playbooks"
CENTRAL_ERRORS_DIR = AI_TEAM_HOME / ".ai" / "errors"

DEFAULT_CONFIG: dict[str, Any] = {
    "l1_cmd": ["agy", "-p", "{prompt}"],
    "l2_cmd": ["kimi", "-p", "{prompt}"],
    # 独立终审固定使用 Kimi 新会话，与 L2 编码会话隔离，且不消耗 L1 Token。
    "final_review_cmd": ["kimi", "-p", "{prompt}"],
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
        "--base-url",
        "http://127.0.0.1:11434/v1",
        "--api-key",
        "ollama",
        "--workspace",
        ".",
        "--no-global",
        "--quiet",
        "--max-steps",
        "{max_steps}",
        "--prompt",
        "{prompt}",
    ],
    "l3b_cmd": [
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
    "l3_retry_cmd": [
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
    "l3_kimi_cmd": ["kimi", "-p", "{prompt}"],
    "max_retries": 3,
    "max_total_attempts": 6,
    "l3_max_steps": 60,
    "l3_retry_max_steps": 25,
    "quick_max_steps": 25,
    "r_max_steps": 3,
    "cli_timeout_s": 600,
    "cli_idle_timeout_s": 90,
    "ollama_idle_timeout_s": 300,
    "ollama_total_timeout_s": 1800,
    "ollama_num_ctx": 8192,
    "ollama_num_predict": 2048,
    "ollama_keep_alive": "30m",
    "reconnect_retries": 1,
    "reconnect_backoff_s": [3, 8, 15],
    "notify_macos": True,
    "auto_escalate_to_l2": True,
    # 默认关闭 L1 (agy) 介入报错，以节省 L1 Token；在网页勾选开启后立即生效。
    "enable_l1_assist": False,
    # local=本地起步单 L3 串行；hybrid=A 本地+B 云端；cloud=A/B 全云端 DeepSeek。
    "l3_mode": "hybrid",
    "parallel_l3_split": False,
    "role_models": {
        "l1": "",
        "l2": "",
        "final_review": "",
        "r": "deepseek-chat",
        "l3": "qwen2.5-coder:14b",
        "l3a": "qwen2.5-coder:14b",
        "l3b": "deepseek-chat",
        "l3_retry": "deepseek-chat",
        "l3_kimi": "",
    },
    "github_auto_push": True,
    "github_auto_pr": False,
    "protected_branches": ["main", "master"],
    "memory_max_chars": 1200,
    "diff_max_chars": 12000,
    "spec_hard_rules_max_chars": 900,
    "lint_cmd": "",
    "verify_cmd": "",
    "browser_inspect": {
        "enabled": False,
        "only_frontend_tasks": True,
        "url": "",
        "routes": ["/"],
        "frontend_cmd": "",
        "backend_cmd": "",
        "backend_health_url": "",
        "startup_timeout_s": 25,
        "timeout_s": 30,
        "block_on_runtime_error": True,
    },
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


def full_failure_log(stdout: str, stderr: str) -> str:
    """传给下一轮执行层的完整错误；截断文本只能用于界面摘要。"""
    return "\n".join(part for part in [stdout, stderr] if part).strip()


def trim_failure_log(stdout: str, stderr: str, max_chars: int = 2200) -> str:
    combined = full_failure_log(stdout, stderr)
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
        lines.append(f"## 🚨 Kimi 熔断诊断（{esc.get('ts', '')}）")
        lines.append(esc.get("advice", ""))
        lines.append("")
    return "\n".join(lines).strip() + "\n"


_STATE_LOCK = threading.Lock()


def _safe_project_slug(project_root: Path) -> str:
    raw = project_root.name or "project"
    return re.sub(r"[^A-Za-z0-9_.-]+", "_", raw).strip("_") or "project"


def _render_central_errors_md(entries: list[dict[str, Any]], title: str) -> str:
    lines = [f"# {title}", "", f"- 共记录 {len(entries)} 条流程报错（仅保留失败/报错/打回/熔断，不含正常日志）", ""]
    for item in reversed(entries[-50:]):
        ts = item.get("ts", "")
        proj = item.get("project", "?")
        kind = item.get("kind", "error")
        task_id = item.get("task_id") or "-"
        rnd = item.get("round") or 0
        stage = item.get("stage") or item.get("command") or "-"
        model = item.get("model") or ""
        head_parts = [f"`{ts}`", f"**{proj}**", f"`{kind}`"]
        if task_id and task_id != "-":
            head_parts.append(f"`{task_id}`")
        if rnd:
            head_parts.append(f"R{rnd}")
        if stage and stage != "-":
            head_parts.append(f"`{stage}`")
        if model:
            head_parts.append(f"({model})")
        lines.append("## " + " · ".join(head_parts))
        if item.get("project_root"):
            lines.append(f"- 项目路径：`{item['project_root']}`")
        if item.get("summary"):
            lines.append(f"- 摘要：{item['summary']}")
        detail = str(item.get("detail") or "").strip()
        if detail and detail != str(item.get("summary") or "").strip():
            lines.append("```text")
            lines.append(detail[:3000])
            lines.append("```")
        lines.append("")
    return "\n".join(lines)


def record_central_error(
    project_root: Path,
    *,
    kind: str,
    summary: str,
    detail: str = "",
    task_id: str = "-",
    round_no: int = 0,
    stage: str = "",
    model: str = "",
    command: str = "",
    exit_code: Optional[int] = None,
) -> None:
    """将任意项目运行过程中产生的【流程报错】集中镜像到 AI_team/.ai/errors/，方便统一调试。
    严格只记录报错/打回/熔断/崩溃，不写任何正常进度或无关信息；任何 IO 异常均静默忽略，绝不影响主流程。
    """
    clean_summary = " ".join(str(summary or "").split())[:260]
    clean_detail = str(detail or "").strip()[:3000]
    if not clean_summary and not clean_detail:
        return
    if not clean_summary:
        clean_summary = " ".join(clean_detail.splitlines()[:2])[:260]
    try:
        resolved_root = Path(project_root).expanduser().resolve()
        proj_name = resolved_root.name or str(resolved_root)
        slug = _safe_project_slug(resolved_root)
        now_s = now_iso()
        entry: dict[str, Any] = {
            "ts": now_s,
            "project": proj_name,
            "project_root": str(resolved_root),
            "kind": kind,
            "task_id": str(task_id or "-"),
            "round": int(round_no or 0),
            "stage": str(stage or ""),
            "model": str(model or ""),
            "command": str(command or ""),
            "exit_code": exit_code,
            "summary": clean_summary,
            "detail": clean_detail,
        }
        with _STATE_LOCK:
            CENTRAL_ERRORS_DIR.mkdir(parents=True, exist_ok=True)
            jsonl_path = CENTRAL_ERRORS_DIR / "errors.jsonl"
            entries: list[dict[str, Any]] = []
            if jsonl_path.exists():
                for ln in jsonl_path.read_text(encoding="utf-8", errors="replace").splitlines():
                    ln = ln.strip()
                    if not ln:
                        continue
                    try:
                        obj = json.loads(ln)
                        if isinstance(obj, dict):
                            entries.append(obj)
                    except Exception:
                        continue

            # 相邻去重：仅合并 15 秒内同一轮触发的重复日志（如 flow_error + stage_failure）；
            # 不同次重跑（超过 15 秒）一律追加新记录，确保 latest.md 永远显示最新一次运行的真实报错！
            merged = False
            now_dt = datetime.fromisoformat(now_s)
            for prev in reversed(entries[-5:]):
                try:
                    prev_dt = datetime.fromisoformat(str(prev.get("ts") or ""))
                    if abs((now_dt - prev_dt).total_seconds()) > 15:
                        continue
                except Exception:
                    continue
                same_proj = prev.get("project_root") == entry["project_root"]
                same_task = prev.get("task_id") == entry["task_id"]
                same_round = int(prev.get("round") or 0) == entry["round"]
                same_stage = bool(entry["stage"]) and prev.get("stage") == entry["stage"]
                same_summary = prev.get("summary") == entry["summary"]
                if same_proj and same_task and ((same_round and same_stage) or same_summary):
                    if len(clean_detail) > len(str(prev.get("detail") or "")):
                        prev["detail"] = clean_detail
                    if not prev.get("model") and entry["model"]:
                        prev["model"] = entry["model"]
                    if prev.get("exit_code") is None and exit_code is not None:
                        prev["exit_code"] = exit_code
                    prev["ts"] = now_s
                    merged = True
                    break
            if not merged:
                entries.append(entry)
            if len(entries) > 300:
                entries = entries[-300:]

            jsonl_path.write_text(
                "\n".join(json.dumps(e, ensure_ascii=False) for e in entries) + "\n",
                encoding="utf-8",
            )
            (CENTRAL_ERRORS_DIR / "latest.md").write_text(
                _render_central_errors_md(entries, "AI Team 跨项目流程报错汇总（最新在前）"),
                encoding="utf-8",
            )
            proj_entries = [e for e in entries if e.get("project_root") == str(resolved_root)]
            (CENTRAL_ERRORS_DIR / f"{slug}.md").write_text(
                _render_central_errors_md(proj_entries, f"{proj_name} 流程报错日志（最新在前）"),
                encoding="utf-8",
            )
    except Exception:
        pass


def load_central_errors(project: str = "", limit: int = 80) -> dict[str, Any]:
    """读取 AI_team/.ai/errors/errors.jsonl（供 Web UI / 调试查询）。"""
    jsonl_path = CENTRAL_ERRORS_DIR / "errors.jsonl"
    entries: list[dict[str, Any]] = []
    if jsonl_path.exists():
        for ln in jsonl_path.read_text(encoding="utf-8", errors="replace").splitlines():
            ln = ln.strip()
            if not ln:
                continue
            try:
                obj = json.loads(ln)
                if isinstance(obj, dict):
                    entries.append(obj)
            except Exception:
                continue
    projects = sorted({str(e.get("project") or "") for e in entries if e.get("project")})
    filtered = [e for e in entries if (not project or e.get("project") == project or e.get("project_root") == project)]
    lim = max(1, min(int(limit or 80), 300))
    return {
        "total": len(entries),
        "filtered_total": len(filtered),
        "projects": projects,
        "errors_dir": str(CENTRAL_ERRORS_DIR),
        "items": list(reversed(filtered[-lim:])),
    }


def clear_central_errors(project: str = "") -> int:
    """清空集中报错日志（可按项目或全部清空）。返回被清空条数。"""
    with _STATE_LOCK:
        jsonl_path = CENTRAL_ERRORS_DIR / "errors.jsonl"
        if not jsonl_path.exists():
            return 0
        entries: list[dict[str, Any]] = []
        for ln in jsonl_path.read_text(encoding="utf-8", errors="replace").splitlines():
            ln = ln.strip()
            if not ln:
                continue
            try:
                obj = json.loads(ln)
                if isinstance(obj, dict):
                    entries.append(obj)
            except Exception:
                continue
        if not project:
            removed = len(entries)
            for f in CENTRAL_ERRORS_DIR.glob("*"):
                if f.is_file():
                    f.unlink(missing_ok=True)
            return removed
        kept = [e for e in entries if e.get("project") != project and e.get("project_root") != project]
        removed = len(entries) - len(kept)
        if kept:
            jsonl_path.write_text("\n".join(json.dumps(e, ensure_ascii=False) for e in kept) + "\n", encoding="utf-8")
            (CENTRAL_ERRORS_DIR / "latest.md").write_text(
                _render_central_errors_md(kept, "AI Team 跨项目流程报错汇总（最新在前）"),
                encoding="utf-8",
            )
        else:
            jsonl_path.unlink(missing_ok=True)
            (CENTRAL_ERRORS_DIR / "latest.md").unlink(missing_ok=True)
        for f in CENTRAL_ERRORS_DIR.glob("*.md"):
            if f.name != "latest.md" and f.stem == re.sub(r"[^A-Za-z0-9_.-]+", "_", project).strip("_"):
                f.unlink(missing_ok=True)
        return removed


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
                # 绝不允许历史前序轮次残留 "running" 状态
                for prev_rd in rounds:
                    if prev_rd.get("outcome") == "running":
                        prev_rd["outcome"] = "rejected" if prev_rd.get("reject_reason") else "stopped"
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

    # 仅将流程中的报错/打回/熔断同步到 AI_team/.ai/errors/，过滤所有正常进度信息
    is_flow_err = (
        status in ("reject", "error", "failed")
        or outcome in ("rejected", "failed")
        or task_status == "blocked"
        or bool(escalation_advice)
    )
    if is_flow_err:
        err_kind = "task_blocked" if (task_status == "blocked" or escalation_advice) else "flow_error"
        err_stage = stage or ("blocked" if task_status == "blocked" else "flow")
        err_summary = (
            f"[{label or err_stage}] {summary}" if (summary and label)
            else (summary or (f"任务熔断：{task_id}" if task_status == "blocked" else f"{reject_by or err_stage} 未通过"))
        )
        err_detail = escalation_advice or reject_reason or detail or summary
        record_central_error(
            root,
            kind=err_kind,
            task_id=task_id,
            round_no=round_no,
            stage=err_stage,
            model=model,
            summary=err_summary,
            detail=err_detail,
        )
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


L3_MODES = {"local", "hybrid", "cloud"}


def is_local_l3_cmd(cmd_template: list[str]) -> bool:
    joined = " ".join(str(x) for x in (cmd_template or [])).lower()
    return "11434" in joined or "--api-key ollama" in joined


def infer_l3_mode(cfg: dict[str, Any]) -> str:
    """迁移旧配置：按原 A/B 命令推断三种受支持模式。"""
    a_cmd = cfg.get("l3a_cmd") or cfg.get("l3_cmd") or []
    b_cmd = cfg.get("l3b_cmd") or cfg.get("l3_cmd") or []
    if not a_cmd and not b_cmd:
        return str(DEFAULT_CONFIG["l3_mode"])
    a_local = is_local_l3_cmd(a_cmd)
    b_local = is_local_l3_cmd(b_cmd)
    if a_local and b_local:
        return "local"
    if not a_local and not b_local:
        return "cloud"
    return "hybrid"


def normalize_l3_config(cfg: dict[str, Any]) -> dict[str, Any]:
    """把 L3 配置收敛为三模式，并同步单 L3、Quick、重试和并行共用的命令。
    若用户在模型管理中显式保存了自定义组合（l3_custom=True），严格保留用户选择，绝不静默覆盖回默认值。
    """
    if cfg.get("l3_custom"):
        role_models = dict(cfg.get("role_models") or {})
        if cfg.get("l3a_cmd"):
            cfg["l3_cmd"] = list(cfg["l3a_cmd"])
        elif cfg.get("l3_cmd"):
            cfg["l3a_cmd"] = list(cfg["l3_cmd"])
        if role_models.get("l3a"):
            role_models["l3"] = role_models["l3a"]
        cfg["role_models"] = role_models
        return cfg

    mode = str(cfg.get("l3_mode") or "").strip().lower()
    if mode not in L3_MODES:
        mode = infer_l3_mode(cfg)

    local_candidate = list(cfg.get("l3_local_cmd") or cfg.get("l3a_cmd") or cfg.get("l3_cmd") or [])
    cloud_candidate = list(cfg.get("l3_deepseek_cmd") or cfg.get("l3b_cmd") or cfg.get("l3_retry_cmd") or [])
    local_cmd = local_candidate if is_local_l3_cmd(local_candidate) else list(DEFAULT_CONFIG["l3_cmd"])
    cloud_cmd = cloud_candidate if cloud_candidate and not is_local_l3_cmd(cloud_candidate) else list(DEFAULT_CONFIG["l3b_cmd"])

    role_models = dict(cfg.get("role_models") or {})
    local_model = str(
        role_models.get("l3_local")
        or (role_models.get("l3a") if is_local_l3_cmd(local_candidate) else "")
        or DEFAULT_CONFIG["role_models"]["l3a"]
    )
    cloud_model = str(
        role_models.get("l3_deepseek")
        or (role_models.get("l3b") if cloud_candidate and not is_local_l3_cmd(cloud_candidate) else "")
        or DEFAULT_CONFIG["role_models"]["l3b"]
    )

    cfg["l3_mode"] = mode
    cfg["l3_local_cmd"] = local_cmd
    cfg["l3_deepseek_cmd"] = cloud_cmd
    role_models["l3_local"] = local_model
    role_models["l3_deepseek"] = cloud_model

    cfg["l3_retry_cmd"] = list(cloud_cmd)
    if mode == "local":
        # 前两轮单本地 L3 串行；之后由 select_l3_cmd 按失败次数升级 DeepSeek、Kimi。
        active_a = active_b = local_cmd
        role_models.update({"l3": local_model, "l3a": local_model, "l3b": local_model, "l3_retry": cloud_model})
    elif mode == "cloud":
        active_a = active_b = cloud_cmd
        role_models.update({"l3": cloud_model, "l3a": cloud_model, "l3b": cloud_model, "l3_retry": cloud_model})
    else:
        active_a, active_b = local_cmd, cloud_cmd
        role_models.update({"l3": local_model, "l3a": local_model, "l3b": cloud_model, "l3_retry": cloud_model})

    cfg["l3_cmd"] = list(active_a)
    cfg["l3a_cmd"] = list(active_a)
    cfg["l3b_cmd"] = list(active_b)
    cfg["role_models"] = role_models
    cfg.setdefault("parallel_l3_split", False)
    return cfg


def load_config(root: Path) -> dict[str, Any]:
    paths = ai_paths(root)
    cfg = json.loads(json.dumps(DEFAULT_CONFIG))
    if paths["config"].exists():
        user_cfg = json.loads(paths["config"].read_text(encoding="utf-8"))
        cfg.update(user_cfg)
        if "l3_mode" not in user_cfg:
            cfg["l3_mode"] = infer_l3_mode(user_cfg)
    return normalize_l3_config(cfg)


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
            "# 项目避坑铁律（最多自动保留 15 条去重规则，同步注入 L3 / R / L2 验收）\n\n"
            "## Project Lessons (项目避坑铁律)\n",
            encoding="utf-8",
        )
    return normalize_l3_config(cfg)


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


MAX_PROJECT_LESSONS = 15

# 参考计费单价表（人民币 元 / 百万 Token，供透明成本估算；本地 Ollama 恒为 0 元，订阅制 CLI 与按量 API 严格分开统计）
MODEL_PRICING_CNY: dict[str, dict[str, Any]] = {
    "ollama": {"engine": "Ollama (本地免费)", "billing": "free", "cache_hit": 0.0, "cache_miss": 0.0, "output": 0.0, "unit": "本地免费 ¥0"},
    "deepseek-reasoner": {"engine": "DeepSeek", "billing": "api", "cache_hit": 0.5, "cache_miss": 4.0, "output": 16.0, "unit": "¥4/¥16 每百万(缓存¥0.5)"},
    "deepseek-v4-pro": {"engine": "DeepSeek", "billing": "api", "cache_hit": 0.32, "cache_miss": 9.5, "output": 28.5, "unit": "¥9.5/¥28.5 每百万(缓存¥0.32)"},
    "deepseek-flash": {"engine": "DeepSeek", "billing": "api", "cache_hit": 0.05, "cache_miss": 2.2, "output": 8.6, "unit": "¥2.2/¥8.6 每百万(缓存¥0.05)"},
    "deepseek": {"engine": "DeepSeek", "billing": "api", "cache_hit": 0.2, "cache_miss": 2.0, "output": 3.0, "unit": "¥2/¥3 每百万(缓存¥0.2)"},
    "kimi": {"engine": "Kimi", "billing": "api", "cache_hit": 1.0, "cache_miss": 6.0, "output": 24.0, "unit": "¥6/¥24 每百万(缓存¥1)"},
    "agy": {"engine": "AGY (订阅额度)", "billing": "subscription", "cache_hit": 2.2, "cache_miss": 9.0, "output": 72.0, "unit": "订阅额度 (参考价 ¥9/¥72)"},
    "claude": {"engine": "Claude (订阅/API)", "billing": "subscription", "cache_hit": 2.2, "cache_miss": 22.0, "output": 110.0, "unit": "订阅/API (参考价 ¥22/¥110)"},
    "codex": {"engine": "Codex (订阅/API)", "billing": "subscription", "cache_hit": 1.8, "cache_miss": 14.5, "output": 58.0, "unit": "订阅/API (参考价 ¥14.5/¥58)"},
}


def estimate_text_tokens(text: str) -> int:
    """按中英文混合比例估算真实 Token 数（中文约 0.75 tok/字，英文/代码约 0.28 tok/字符）。"""
    if not text:
        return 0
    cjk = sum(1 for ch in text if "\u4e00" <= ch <= "\u9fff" or "\u3000" <= ch <= "\u303f" or "\uff00" <= ch <= "\uffef")
    other = len(text) - cjk
    return max(1, int(round(cjk * 0.75 + other * 0.28)))


def resolve_model_pricing(model: str = "", cmd: str = "") -> dict[str, Any]:
    """根据事件中的 model / cmd 识别真实 AI 引擎与单价档位。"""
    m_low = (model or "").strip().lower()
    c_low = (cmd or "").strip().lower()
    joined = f"{m_low} {c_low}"
    if "ollama" in joined or "11434" in joined or "qwen" in m_low or "llama" in m_low:
        return dict(MODEL_PRICING_CNY["ollama"])
    if "deepseek-reasoner" in m_low or "r1" in m_low:
        return dict(MODEL_PRICING_CNY["deepseek-reasoner"])
    if "deepseek-v4-pro" in m_low:
        return dict(MODEL_PRICING_CNY["deepseek-v4-pro"])
    if "deepseek-flash" in m_low:
        return dict(MODEL_PRICING_CNY["deepseek-flash"])
    if "deepseek" in joined:
        return dict(MODEL_PRICING_CNY["deepseek"])
    if "kimi" in joined or "moonshot" in joined:
        return dict(MODEL_PRICING_CNY["kimi"])
    if "agy" in joined or "gemini" in m_low:
        return dict(MODEL_PRICING_CNY["agy"])
    if "claude" in joined:
        return dict(MODEL_PRICING_CNY["claude"])
    if "codex" in joined or "gpt-" in m_low or "o3" in m_low:
        return dict(MODEL_PRICING_CNY["codex"])
    return {"engine": model or cmd or "Unknown", "billing": "api", "cache_hit": 0.5, "cache_miss": 3.0, "output": 10.0, "unit": "参考价 ¥3/¥10 每百万"}


def estimate_event_cost(ev: dict[str, Any]) -> dict[str, Any]:
    """统一计算单条调用事件的真实/估算输入输出 Token 与人民币预计花费。"""
    model = str(ev.get("model") or "").strip()
    cmd = str(ev.get("cmd") or "").strip()
    pricing = resolve_model_pricing(model, cmd)

    prompt_tokens = int(ev.get("prompt_tokens", 0) or 0)
    output_tokens = int(ev.get("output_tokens", 0) or 0)
    cache_hit = int(ev.get("cache_hit_tokens", 0) or 0)
    cache_miss = int(ev.get("cache_miss_tokens", 0) or 0)
    token_source = str(ev.get("token_source") or "").strip()

    if prompt_tokens > 0 or output_tokens > 0:
        if cache_hit + cache_miss == 0:
            cache_miss = prompt_tokens
        input_tokens = prompt_tokens or (cache_hit + cache_miss)
        src = token_source or "api"
    else:
        p_chars = int(ev.get("prompt_chars", 0) or 0)
        o_chars = int(ev.get("output_chars", 0) or 0)
        e_chars = int(ev.get("stderr_chars", 0) or 0)
        steps = max(1, int(ev.get("agent_steps", 0) or 0))
        is_kimi_agent = ("kimi" in f"{model} {cmd}".lower()) and (e_chars >= 400 or steps > 1)
        if is_kimi_agent:
            # Kimi CLI 将多轮思考与工具读取过程输出到 stderr；把 stderr 纳入多轮上下文累加估算，避免严重低估
            est_rounds = max(steps, 1 + e_chars // 4500)
            est_rounds = min(est_rounds, 35)
            base_in = max(600, int(p_chars * 0.45)) + 2500
            delta_per_round = max(800, int((e_chars * 0.65) / max(1, est_rounds)) + 900)
            ctx = base_in
            miss_acc = base_in
            hit_acc = 0
            for _ in range(1, est_rounds):
                hit_acc += ctx
                miss_acc += delta_per_round
                ctx += delta_per_round
            cache_hit = hit_acc
            cache_miss = miss_acc
            input_tokens = hit_acc + miss_acc
            # 输出 Token = 最终回答 + stderr 中模型思考与工具调用参数（按约 40% 估算）
            output_tokens = max(1, int(o_chars * 0.42 + e_chars * 0.25))
            src = token_source or "kimi_agent_est"
        elif steps > 1:
            # 多步 Agent 无 transcript 时的保守展开估算（每步历史递增 + 80% 缓存命中）
            base_in = max(500, int(p_chars * 0.45)) + 2000
            step_delta = max(250, int((o_chars * 0.45) / steps) + 600)
            ctx = base_in
            miss_acc = base_in
            hit_acc = 0
            for _ in range(1, steps):
                hit_acc += ctx
                miss_acc += step_delta
                ctx += step_delta
            cache_hit = hit_acc
            cache_miss = miss_acc
            input_tokens = hit_acc + miss_acc
            output_tokens = max(1, int(o_chars * 0.40))
            src = token_source or "step_est"
        else:
            input_tokens = max(0, int(round(p_chars * 0.42)))
            output_tokens = max(0, int(round(o_chars * 0.40)))
            cache_hit = 0
            cache_miss = input_tokens
            src = token_source or "chars_est"

    cost_cny = (
        (cache_hit / 1_000_000.0) * float(pricing["cache_hit"])
        + (cache_miss / 1_000_000.0) * float(pricing["cache_miss"])
        + (output_tokens / 1_000_000.0) * float(pricing["output"])
    )
    return {
        "engine": pricing["engine"],
        "billing": pricing["billing"],
        "unit": pricing["unit"],
        "input_tokens": input_tokens,
        "cache_hit_tokens": cache_hit,
        "cache_miss_tokens": cache_miss,
        "output_tokens": output_tokens,
        "total_tokens": input_tokens + output_tokens,
        "cost_cny": round(cost_cny, 5),
        "token_source": src,
    }


def _parse_deepseek_transcript(tx_path: Path) -> Optional[dict[str, int]]:
    """回放 deepseek --transcript JSONL，逐轮累加真实发送给 API 的上下文长度（精确区分缓存命中与未命中）。"""
    if not tx_path.exists():
        return None
    try:
        entries: list[dict[str, Any]] = []
        for ln in tx_path.read_text(encoding="utf-8", errors="replace").splitlines():
            ln = ln.strip()
            if not ln:
                continue
            entries.append(json.loads(ln))
    except Exception:
        return None
    if not entries:
        return None

    def _msg_tokens(msg: dict[str, Any]) -> int:
        parts = [str(msg.get("content") or "")]
        if msg.get("tool_calls"):
            parts.append(json.dumps(msg["tool_calls"], ensure_ascii=False))
        return estimate_text_tokens("\n".join(parts))

    seed_tokens = 2200  # deepseek-cli 内置工具 schema 定义开销
    by_step: dict[int, list[dict[str, Any]]] = {}
    for e in entries:
        st = int(e.get("step", 0) or 0)
        msg = e.get("message")
        if not isinstance(msg, dict):
            continue
        if st == 0:
            seed_tokens += _msg_tokens(msg)
        else:
            by_step.setdefault(st, []).append(msg)

    if not by_step:
        return None

    total_hit = 0
    total_miss = 0
    total_out = 0
    ctx_so_far = seed_tokens
    prev_delta = 0
    steps_sorted = sorted(by_step.keys())

    for idx, st in enumerate(steps_sorted):
        if idx == 0:
            total_miss += ctx_so_far
        else:
            total_hit += ctx_so_far
            total_miss += prev_delta
            ctx_so_far += prev_delta
        step_out = 0
        step_tool = 0
        for msg in by_step[st]:
            tok = _msg_tokens(msg)
            if msg.get("role") == "assistant":
                step_out += tok
            else:
                step_tool += tok
        total_out += step_out
        prev_delta = step_out + step_tool

    return {
        "agent_steps": len(steps_sorted),
        "prompt_tokens": total_hit + total_miss,
        "cache_hit_tokens": total_hit,
        "cache_miss_tokens": total_miss,
        "output_tokens": total_out,
    }


def _extract_cli_usage_from_text(out: str, err: str) -> Optional[dict[str, int]]:
    """尝试从 CLI 输出/stderr 中提取显式 Token 用量（兼容部分打印 usage 的 CLI）。"""
    blob = f"{out}\n{err}"[-4000:]
    m_in = re.search(r"(?:input[_\s-]?tokens|prompt[_\s-]?tokens)\s*[:=]\s*([\d,]+)", blob, re.I)
    m_out = re.search(r"(?:output[_\s-]?tokens|completion[_\s-]?tokens)\s*[:=]\s*([\d,]+)", blob, re.I)
    if m_in and m_out:
        pin = int(m_in.group(1).replace(",", ""))
        pout = int(m_out.group(1).replace(",", ""))
        if pin + pout > 0:
            m_hit = re.search(r"(?:cache[_\s-]?(?:hit|read)[_\s-]?tokens)\s*[:=]\s*([\d,]+)", blob, re.I)
            hit = int(m_hit.group(1).replace(",", "")) if m_hit else 0
            return {
                "prompt_tokens": pin,
                "cache_hit_tokens": min(hit, pin),
                "cache_miss_tokens": max(0, pin - min(hit, pin)),
                "output_tokens": pout,
            }
    return None


def _is_generic_fluff_lesson(text: str) -> bool:
    s = (text or "").strip()
    if len(s) < 8:
        return True
    low = s.lower()
    if low in ("（暂无）", "暂无", "无", "none", "n/a", "null", "无新增", "暂无避坑"):
        return True
    if re.fullmatch(r"(由\s*\S+\s*完成并通过校验|已通过|通过|验收通过|代码通过|无问题|暂无教训)[。!！.]*", s):
        return True
    return False


def parse_project_lessons(text: str) -> list[str]:
    """仅提取「项目避坑铁律」条目，自动丢弃旧版冗长的 Handoff Notes 流水账与空占位。"""
    if not (text or "").strip():
        return []
    lines = text.replace("\r\n", "\n").splitlines()
    lessons: list[str] = []
    in_lessons = False
    has_lesson_header = any(re.match(r"^##\s+Project Lessons", ln.strip(), re.I) for ln in lines)

    for raw in lines:
        s = raw.strip()
        if not s:
            continue
        if s.startswith("## "):
            if re.match(r"^##\s+Project Lessons", s, re.I):
                in_lessons = True
            else:
                in_lessons = False
            continue
        if s.startswith("# "):
            continue
        if has_lesson_header and not in_lessons:
            continue
        item = re.sub(r"^[-*•]\s+", "", s).strip()
        if _is_generic_fluff_lesson(item):
            continue
        # 避免把误写入的非铁律 Handoff 流水账混入
        if re.match(r"^\[T\d+[a-z0-9\-]*\]\s+.+：由\s*(L\d|Kimi|R)\s*完成", item):
            continue
        lessons.append(item)

    # 保持顺序去重并最多保留最新 MAX_PROJECT_LESSONS 条
    deduped: list[str] = []
    for item in lessons:
        norm = re.sub(r"[\s`*_，。；;：:！!]+", "", item.lower())
        replaced = False
        for i, prev in enumerate(deduped):
            pnorm = re.sub(r"[\s`*_，。；;：:！!]+", "", prev.lower())
            if norm == pnorm or difflib.SequenceMatcher(None, norm, pnorm).ratio() >= 0.72:
                deduped[i] = item
                replaced = True
                break
        if not replaced:
            deduped.append(item)
    return deduped[-MAX_PROJECT_LESSONS:]


def save_project_lessons(root: Path, lessons: list[str]) -> list[str]:
    """标准化落盘项目避坑铁律（最多 15 条去重规则，彻底告别废话流水账）。"""
    cleaned_raw = "\n".join(f"- {x.strip()}" for x in lessons if str(x or "").strip())
    final_list = parse_project_lessons("## Project Lessons (项目避坑铁律)\n" + cleaned_raw)
    body = (
        "# 项目避坑铁律（最多自动保留 15 条去重规则，同步注入 L3 / R / L2 验收）\n\n"
        "## Project Lessons (项目避坑铁律)\n"
        + ("\n".join(f"- {x}" for x in final_list) + "\n" if final_list else "")
    )
    ai_paths(root)["memory"].write_text(body, encoding="utf-8")
    return final_list


def _filter_lessons_by_domain(lessons: list[str], task: Optional[dict[str, Any]]) -> list[str]:
    """按当前任务前后端域过滤明显无关的跨栈铁律，保留同域与通用铁律。"""
    if not task or not lessons:
        return lessons
    files = [str(f).lower() for f in (task.get("files") or [])]
    has_py = any(f.endswith(".py") or "backend/" in f for f in files)
    has_fe = any(f.endswith((".vue", ".tsx", ".jsx", ".ts", ".js", ".mjs", ".html", ".css", ".scss")) or "frontend/" in f for f in files)
    if has_py == has_fe:
        return lessons
    fe_only_cues = (".vue", "前端", "抽屉", "按钮", "面板", "css", "样式", "骨架", "徽章", "voicemix", "disabled")
    be_only_cues = (".py", "后端", "pytest", "ffmpeg", "sqlalchemy", "alembic", "fastapi", "migrations", ".venv")
    kept: list[str] = []
    for item in lessons:
        low = item.lower()
        if has_py and not has_fe:
            if any(c in low for c in fe_only_cues) and not any(c in low for c in be_only_cues):
                continue
        elif has_fe and not has_py:
            if any(c in low for c in be_only_cues) and not any(c in low for c in fe_only_cues):
                continue
        kept.append(item)
    return kept


def load_memory(root: Path, max_chars: int = 900, task: Optional[dict[str, Any]] = None) -> str:
    """加载精简的「项目避坑铁律」（最多 15 条，自动屏蔽旧版 Handoff Notes 废话流水账），统一供给 L3 / R / L2 验收。"""
    mem_file = ai_paths(root)["memory"]
    if not mem_file.exists():
        return ""
    raw = mem_file.read_text(encoding="utf-8")
    lessons = _filter_lessons_by_domain(parse_project_lessons(raw), task)
    if not lessons:
        return ""
    max_chars = max(180, int(max_chars))
    selected: list[str] = []
    total = 0
    # 优先保留最新沉淀的铁律
    for item in reversed(lessons):
        line = f"- {item}"
        if total + len(line) + 1 > max_chars and selected:
            break
        selected.append(line)
        total += len(line) + 1
    selected.reverse()
    return "\n".join(selected).strip()


def append_memory(root: Path, task_id: str, title: str, handoff: str, lesson: str) -> None:
    """仅沉淀有实质价值的「项目避坑铁律」（自动去重、上限 15 条滚动淘汰；彻底停写无用 Handoff Notes 流水账）。"""
    clean_lesson = re.sub(r"\s+", " ", (lesson or "").strip())
    if _is_generic_fluff_lesson(clean_lesson):
        return
    mem_file = ai_paths(root)["memory"]
    existing = parse_project_lessons(mem_file.read_text(encoding="utf-8")) if mem_file.exists() else []
    existing.append(clean_lesson)
    save_project_lessons(root, existing)


def log_event(root: Path, event: dict[str, Any]) -> None:
    hist = ai_paths(root)["history"]
    event = {"ts": now_iso(), **event}
    if "prompt_chars" in event or "output_chars" in event or "prompt_tokens" in event:
        prompt_chars = int(event.get("prompt_chars", 0) or 0)
        output_chars = int(event.get("output_chars", 0) or 0)
        event["prompt_chars"] = prompt_chars
        event["output_chars"] = output_chars
        calc = estimate_event_cost(event)
        event["input_tokens"] = calc["input_tokens"]
        event["cache_hit_tokens"] = calc["cache_hit_tokens"]
        event["cache_miss_tokens"] = calc["cache_miss_tokens"]
        event["output_tokens"] = calc["output_tokens"]
        event["est_tokens"] = calc["total_tokens"]
        event["token_source"] = calc["token_source"]
        event["cost_cny"] = calc["cost_cny"]
        event["billing"] = calc["billing"]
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
    """只检测本次运行实际需要的模型 CLI；L1 不参与执行期替补、审查或编码。"""
    role_key_map = {
        "l1": "l1_cmd",
        "l2": "l2_cmd",
        "final_review": "final_review_cmd",
        "r": "r_cmd",
        "l3": "l3_cmd",
    }
    results: dict[str, tuple[bool, str]] = {}
    check_order = list(dict.fromkeys(roles))

    for role in check_order:
        key = role_key_map[role]
        results[role] = _check_cli_ready(cfg.get(key, []), root)

    summary_parts: list[str] = []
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
    "status code: 429",
    "http 429",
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


def _render_cmd(
    cmd_template: list[str],
    prompt: str,
    max_steps: Optional[int],
    default_max_steps: int = 15,
    cwd: Optional[Path] = None,
) -> list[str]:
    eff_steps = max_steps if max_steps is not None else default_max_steps
    cmd: list[str] = []
    abs_cwd = str(cwd.resolve()) if cwd is not None else None
    i = 0
    while i < len(cmd_template):
        part = cmd_template[i]
        if part == "--workspace" and i + 1 < len(cmd_template) and cmd_template[i + 1] == "." and abs_cwd:
            cmd.append("--workspace")
            cmd.append(abs_cwd)
            i += 2
            continue
        val = part.replace("{prompt}", prompt).replace("{max_steps}", str(eff_steps))
        cmd.append(val)
        i += 1
    return cmd


QUOTA_ERROR_PATTERNS = (
    "insufficient balance",
    "insufficient_quota",
    "insufficient credit",
    "out of credits",
    "balance is insufficient",
    "quota exceeded",
    "exceeded your current quota",
    "payment required",
    "status code: 402",
    "http 402",
    "error code: 402",
    "credit balance is too low",
    "account balance",
    "余额不足",
    "账户余额不足",
    "欠费",
    "额度已用完",
    "配额已用完",
    "token 已用完",
    "请充值",
)


def is_quota_error(out: str, err: str) -> bool:
    combined = (err + "\n" + out).lower()
    return any(pat in combined for pat in QUOTA_ERROR_PATTERNS)


NON_RETRYABLE_CLI_PATTERNS = (
    "prompt turn ended with reason: failed",
    "invalid_request_error",
    "invalid int value",
    "authentication",
    "unauthorized",
    "status code: 401",
    "status code: 403",
    "model not found",
)


def _is_disconnect_error(code: int, out: str, err: str, timed_out: bool) -> bool:
    # 退出码为 0 且未超时说明 CLI 已正常完成，绝不能因正常输出里含 "timeout"/"429" 等字样误判成断链重连！
    if code == 0 and not timed_out:
        return False
    if is_quota_error(out, err):
        return False
    combined = (err + "\n" + out).lower()
    if any(pat in combined for pat in NON_RETRYABLE_CLI_PATTERNS):
        return False
    if timed_out:
        return True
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
    stall_timed_out: bool = False,
) -> tuple[list[str], str, str]:
    """针对不同 CLI 构造断点续接命令：kimi 用 -r session，agy 用 -c，deepseek/通用用工作区+步骤快照续接"""
    bin_name = Path(cmd_template[0]).name.lower()
    stall_hint = (
        "（警告：上一轮因单条命令连续无输出卡死被中止——常见于后台启动/重启服务如 ComfyUI/uvicorn/vite 未重定向 "
        "`</dev/null >/tmp/svc.log 2>&1 &` 导致管道永不关闭！请务必重定向全部 I/O 句柄，严禁原样重跑卡死命令！）"
        if stall_timed_out
        else ""
    )
    resume_short = f"刚才连接意外中断了。{stall_hint}请直接接着中断前的上下文和进度继续完成剩余工作，严禁从头重新开始！"

    # 1. Kimi CLI 原生 session 续接
    if "kimi" in bin_name:
        m = re.search(r"session_[A-Za-z0-9_-]+", prev_err + "\n" + prev_out)
        if m:
            sid = m.group(0)
            patched = [cmd_template[0], "-r", sid, *cmd_template[1:]]
            return _render_cmd(patched, resume_short, max_steps, cwd=cwd), resume_short, f"kimi -r {sid}"

    # 2. Antigravity CLI 原生 -c 续接（若上一轮被强杀 interrupted 且 0 输出，则不走残缺会话 -c，改用完整 prompt 干净重试）
    if bin_name == "agy":
        if "interrupted" in prev_err.lower() and not prev_out.strip():
            return _render_cmd(cmd_template, original_prompt, max_steps, cwd=cwd), original_prompt, "agy fresh-retry"
        patched = [cmd_template[0], "-c", *cmd_template[1:]]
        return _render_cmd(patched, resume_short, max_steps, cwd=cwd), resume_short, "agy -c"

    # 3. DeepSeek 及其他 CLI：保留工作区已有改动 + 注入中断前最后进度，直接接着做
    checkpoint = _workspace_checkpoint(cwd)
    recent_lines = [ln for ln in prev_out.splitlines() if ln.strip()][-15:]
    recent_progress = "\n".join(recent_lines) if recent_lines else "（无前置输出）"
    continuation_prompt = (
        f"{original_prompt}\n\n"
        f"[断链续接指令——极其重要]\n"
        f"上一轮执行因网络/超时意外中断，工作区里你已经写好的代码都已原封不动保留！\n"
        + (f"{stall_hint}\n" if stall_hint else "")
        + f"请**直接接着下面已完成的进度继续做完剩余部分**，严禁从头重新调研或重写已完成的代码：\n\n"
        f"{checkpoint}\n\n"
        f"[中断前最后执行轨迹]\n{recent_progress}\n"
    )
    return _render_cmd(cmd_template, continuation_prompt, max_steps, cwd=cwd), continuation_prompt, "checkpoint-resume"


def _role_key_from_label(role: str) -> str:
    r = (role or "").upper()
    if r.startswith("L1"):
        return "l1"
    if r.startswith("L2"):
        return "l2"
    if r.startswith(("KIMI", "COORDINATOR")):
        return "final_review"
    if r.startswith("R"):
        return "r"
    if r.startswith("L3-KIMI"):
        return "l3_kimi"
    if r.startswith("L3-FIX"):
        return "l3_retry"
    if r.startswith("L3A"):
        return "l3a"
    if r.startswith("L3B"):
        return "l3b"
    if r.startswith("L3"):
        return "l3"
    return ""


def _apply_role_model(cmd_template: list[str], role: str, cfg: dict[str, Any]) -> tuple[list[str], str]:
    """根据 .ai/config.json 的 role_models 为对应角色动态注入 --model 参数。返回 (cmd_template, active_model)。"""
    if not cmd_template:
        return cmd_template, ""
    rk = _role_key_from_label(role)
    role_models = cfg.get("role_models") or {}
    model = str(role_models.get(rk, "") or "").strip() if rk else ""
    if not model and rk == "l3a":
        model = str(role_models.get("l3", "") or "").strip()
    elif not model and rk == "l3":
        model = str(role_models.get("l3a", "") or "").strip()
    if not model:
        return cmd_template, ""
    bin_name = Path(cmd_template[0]).name.lower()
    if bin_name not in ("agy", "deepseek", "kimi", "claude", "codex", "gemini"):
        return cmd_template, ""
    joined_tpl = " ".join(str(x) for x in cmd_template).lower()
    is_ollama = ("11434" in joined_tpl or "--api-key ollama" in joined_tpl)
    if bin_name == "deepseek" and not is_ollama:
        # 严防把 Ollama 模型名（如 qwen2.5-coder:14b）传给云端 DeepSeek API 导致 400 invalid_request_error
        if ":" in model or model.lower().startswith(("qwen", "llama", "mistral", "gemma", "phi", "codellama")):
            print(f"  ⚠️ [模型兼容修正] 云端 deepseek 不能使用本地模型 `{model}`，已自动切换为 `deepseek-chat`", flush=True)
            model = "deepseek-chat"
    elif is_ollama and model.lower() in ("deepseek-chat", "deepseek-reasoner"):
        print(f"  ⚠️ [模型兼容修正] 本地 Ollama 不能使用云端模型 `{model}`，已自动切换为 `qwen2.5-coder:14b`", flush=True)
        model = "qwen2.5-coder:14b"
    if any(tok in ("--model", "-m") or tok.startswith("--model=") for tok in cmd_template):
        return cmd_template, model
    return [cmd_template[0], "--model", model, *cmd_template[1:]], model


def command_display_name(cmd_template: list[str], cfg: dict[str, Any], role: str) -> str:
    """显示真实推理引擎与模型，不能根据 DeepSeek CLI 包装器误报为云端 DeepSeek。"""
    if not cmd_template:
        return "未配置"
    role_key = _role_key_from_label(role)
    role_models = cfg.get("role_models") or {}
    model = str(role_models.get(role_key, "") or "").strip()
    if not model and role_key == "l3a":
        model = str(role_models.get("l3", "") or "").strip()
    elif not model and role_key == "l3":
        model = str(role_models.get("l3a", "") or "").strip()
    for idx, token in enumerate(cmd_template):
        if token in ("--model", "-m") and idx + 1 < len(cmd_template):
            model = str(cmd_template[idx + 1]).strip()
            break
        if str(token).startswith("--model="):
            model = str(token).split("=", 1)[1].strip()
            break
    engine = "ollama" if is_local_l3_cmd(cmd_template) else Path(cmd_template[0]).name.lower()
    return f"{engine} · {model}" if model else engine


def _extract_ollama_tool_calls(msg: dict[str, Any]) -> list[tuple[str, str, dict[str, Any]]]:
    """同时兼容 OpenAI 原生 tool_calls 与本地模型（如 qwen2.5-coder）常泄漏的文本 JSON 工具调用块。"""
    calls: list[tuple[str, str, dict[str, Any]]] = []
    for idx, tc in enumerate(msg.get("tool_calls") or []):
        fn = tc.get("function") or {}
        name = str(fn.get("name") or "").strip()
        raw_args = fn.get("arguments") or "{}"
        try:
            args = json.loads(raw_args) if isinstance(raw_args, str) else dict(raw_args)
        except Exception:
            args = {}
        if name:
            calls.append((str(tc.get("id") or f"call_{idx}"), name, args))
    if calls:
        return calls
    content = str(msg.get("content") or "").strip()
    if content:
        dec = json.JSONDecoder()
        i = 0
        idx = 0
        while i < len(content):
            pos = content.find("{", i)
            if pos == -1:
                break
            try:
                obj, end = dec.raw_decode(content, pos)
                if isinstance(obj, dict) and isinstance(obj.get("name"), str) and isinstance(obj.get("arguments"), dict):
                    calls.append((f"txt_{idx}", obj["name"].strip(), obj["arguments"]))
                    idx += 1
                i = end
            except Exception:
                i = pos + 1
    return calls


def _ollama_stream_chat(
    endpoint: str,
    payload: dict[str, Any],
    idle_timeout_s: float,
    total_timeout_s: float,
    on_activity: Optional[Any] = None,
) -> dict[str, Any]:
    """逐块读取 Ollama 原生响应，避免长生成在非流式 HTTP 中等满超时后变成 0 字符。"""
    import urllib.request

    req = urllib.request.Request(
        endpoint,
        data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    content_parts: list[str] = []
    tool_calls: list[dict[str, Any]] = []
    prompt_tokens = 0
    output_tokens = 0
    done = False
    done_reason = ""
    started = time.monotonic()
    with urllib.request.urlopen(req, timeout=max(1.0, float(idle_timeout_s))) as resp:
        for raw_line in resp:
            if total_timeout_s > 0 and time.monotonic() - started > total_timeout_s:
                raise TimeoutError(f"本地模型总生成时间超过 {total_timeout_s:.0f}s")
            line = raw_line.decode("utf-8", errors="replace").strip()
            if not line:
                continue
            chunk = json.loads(line)
            if chunk.get("error"):
                raise RuntimeError(str(chunk["error"]))
            part = chunk.get("message") or {}
            content = str(part.get("content") or "")
            if content:
                content_parts.append(content)
            for tool_call in part.get("tool_calls") or []:
                idx = int(tool_call.get("index", len(tool_calls)))
                while len(tool_calls) <= idx:
                    tool_calls.append({"id": f"call_{len(tool_calls)}", "type": "function", "function": {"name": "", "arguments": ""}})
                target = tool_calls[idx]
                if tool_call.get("id"):
                    target["id"] = tool_call["id"]
                fn = tool_call.get("function") or {}
                target_fn = target.setdefault("function", {})
                if fn.get("name"):
                    target_fn["name"] = fn["name"]
                if isinstance(fn.get("arguments"), str):
                    target_fn["arguments"] = str(target_fn.get("arguments") or "") + fn["arguments"]
                elif fn.get("arguments") is not None:
                    target_fn["arguments"] = fn["arguments"]
            if on_activity and (content or part.get("tool_calls")):
                on_activity(sum(len(x) for x in content_parts))
            if chunk.get("done"):
                done = True
                done_reason = str(chunk.get("done_reason") or "")
                prompt_tokens = int(chunk.get("prompt_eval_count", 0) or 0)
                output_tokens = int(chunk.get("eval_count", 0) or 0)
                break
    if not done:
        raise RuntimeError("本地模型响应提前结束，未收到 done 标记")
    if done_reason == "length":
        raise RuntimeError("本地模型输出达到 num_predict 上限；请调高 ollama_num_predict 或缩小单次修改范围")
    message: dict[str, Any] = {"role": "assistant", "content": "".join(content_parts)}
    if tool_calls:
        message["tool_calls"] = tool_calls
    if not message["content"].strip() and not tool_calls:
        raise ValueError("本地模型返回空响应")
    return {
        "choices": [{"message": message}],
        "usage": {"prompt_tokens": prompt_tokens, "completion_tokens": output_tokens},
    }


def _ollama_coding_agent(
    cmd_template: list[str],
    prompt: str,
    cwd: Path,
    role: str,
    task_id: str,
    max_steps: int,
    state_root: Path,
    active_model: str,
) -> tuple[int, str, str]:
    """内置轻量本地 Ollama 工具调用引擎：兼容原生 tool_calls 与文本 JSON 工具块，彻底解决 deepseek-cli 驱动 qwen2.5-coder 4.5秒空退问题。"""
    import urllib.request

    base_url = "http://127.0.0.1:11434/v1"
    model = active_model
    for i, tok in enumerate(cmd_template):
        if tok == "--base-url" and i + 1 < len(cmd_template):
            base_url = cmd_template[i + 1].rstrip("/")
        elif tok == "--model" and i + 1 < len(cmd_template) and not model:
            model = cmd_template[i + 1]
    model = model or "qwen2.5-coder:14b"
    native_root = base_url[:-3] if base_url.endswith("/v1") else base_url
    endpoint = f"{native_root}/api/chat"
    local_cfg = load_config(state_root)
    idle_timeout_s = float(local_cfg.get("ollama_idle_timeout_s", 300))
    total_timeout_s = float(local_cfg.get("ollama_total_timeout_s", 1800))
    num_ctx = max(4096, int(local_cfg.get("ollama_num_ctx", 8192)))
    num_predict = max(128, int(local_cfg.get("ollama_num_predict", 2048)))
    keep_alive = str(local_cfg.get("ollama_keep_alive", "30m") or "30m")

    tools = [
        {"type": "function", "function": {"name": "grep_search", "description": "Search text/regex in repo using grep -rn", "parameters": {"type": "object", "properties": {"pattern": {"type": "string"}, "path": {"type": "string"}}, "required": ["pattern"]}}},
        {"type": "function", "function": {"name": "read_file", "description": "Read a file slice by 1-based line numbers", "parameters": {"type": "object", "properties": {"path": {"type": "string"}, "start_line": {"type": "integer"}, "end_line": {"type": "integer"}}, "required": ["path"]}}},
        {"type": "function", "function": {"name": "write_file", "description": "Create or overwrite a file with full content", "parameters": {"type": "object", "properties": {"path": {"type": "string"}, "content": {"type": "string"}}, "required": ["path", "content"]}}},
        {"type": "function", "function": {"name": "edit_file", "description": "Replace exact target text in an existing file", "parameters": {"type": "object", "properties": {"path": {"type": "string"}, "target": {"type": "string"}, "replacement": {"type": "string"}}, "required": ["path", "target", "replacement"]}}},
        {"type": "function", "function": {"name": "run_shell", "description": "Run a shell command in the project workspace", "parameters": {"type": "object", "properties": {"command": {"type": "string"}}, "required": ["command"]}}},
    ]

    def _safe_path(rel: str, allow_failure_log: bool = False) -> Path:
        p = (cwd / rel).resolve()
        if cwd.resolve() not in p.parents and p != cwd.resolve():
            raise ValueError(f"禁止越出工作区：{rel}")
        parts = Path(rel).parts
        if ".ai" in parts:
            is_task_failure = (
                allow_failure_log
                and len(parts) == 5
                and parts[0] == ".ai"
                and parts[1] == "tasks"
                and parts[2] == _safe_task_id(task_id)
                and parts[3] == "failures"
                and p.suffix == ".log"
            )
            if not is_task_failure:
                raise ValueError("禁止读写 .ai/ 目录（仅允许读取本轮明确提供的失败日志）")
        return p

    def _exec_tool(name: str, args: dict[str, Any]) -> str:
        try:
            if name == "grep_search":
                pat = str(args.get("pattern") or "")
                sub = str(args.get("path") or ".")
                r = subprocess.run(["grep", "-rn", "--exclude-dir=.git", "--exclude-dir=node_modules", "--exclude-dir=.venv", "--exclude-dir=.ai", pat, sub], cwd=cwd, capture_output=True, text=True, timeout=20)
                lines = (r.stdout or "").splitlines()[:60]
                return "\n".join(lines) or "(no matches)"
            if name == "read_file":
                fp = _safe_path(str(args.get("path") or ""), allow_failure_log=True)
                if not fp.is_file():
                    return f"ERROR: file not found: {args.get('path')}"
                all_lines = fp.read_text(encoding="utf-8", errors="replace").splitlines()
                s = max(1, int(args.get("start_line") or 1))
                e = min(len(all_lines), int(args.get("end_line") or (s + 120)))
                return "\n".join(f"{i}: {all_lines[i-1]}" for i in range(s, e + 1))[:8000]
            if name == "write_file":
                fp = _safe_path(str(args.get("path") or ""))
                fp.parent.mkdir(parents=True, exist_ok=True)
                fp.write_text(str(args.get("content") or ""), encoding="utf-8")
                return f"OK: wrote {args.get('path')} ({fp.stat().st_size} bytes)"
            if name == "edit_file":
                fp = _safe_path(str(args.get("path") or ""))
                if not fp.is_file():
                    return f"ERROR: file not found: {args.get('path')}"
                txt = fp.read_text(encoding="utf-8", errors="replace")
                tgt = str(args.get("target") or "")
                rep = str(args.get("replacement") or "")
                if not tgt or tgt not in txt:
                    return "ERROR: target text not found in file; use read_file first"
                fp.write_text(txt.replace(tgt, rep, 1), encoding="utf-8")
                return f"OK: edited {args.get('path')}"
            if name == "run_shell":
                cmd_s = str(args.get("command") or "")
                r = subprocess.run(cmd_s, cwd=cwd, shell=True, capture_output=True, text=True, timeout=120)
                return f"exit={r.returncode}\n{(r.stdout + r.stderr)[-4000:]}"
            return f"ERROR: unknown tool {name}"
        except Exception as exc:
            return f"ERROR: {exc}"

    messages: list[dict[str, Any]] = [
        {"role": "system", "content": "你是高效严谨的软件工程师。必须通过调用工具来查看和修改文件、运行测试；未完成实际文件修改前绝不结束。"},
        {"role": "user", "content": prompt},
    ]
    log_file = task_log_path(state_root, task_id)
    t0 = time.monotonic()
    print(f"  ⏳ [{role} | ollama:{model}] ({task_id}) 本地 Agent 工具循环执行中...", flush=True)
    steps_limit = max(8, min(int(max_steps or 60), 60))
    last_text = ""
    nudge_used = False
    verify_nudge_used = False
    ran_shell = False
    task_verify_cmd = ""
    try:
        t_path = ai_paths(state_root)["tasks"]
        if task_id and t_path.exists():
            for _t in json.loads(t_path.read_text(encoding="utf-8")):
                if _t.get("id") == task_id:
                    task_verify_cmd = str(_t.get("verify_cmd") or "").strip()
                    break
    except Exception:
        task_verify_cmd = ""
    total_prompt_chars = 0
    total_output_chars = 0
    prompt_tokens = 0
    output_tokens = 0

    for step in range(1, steps_limit + 1):
        update_live_state(state_root, role=role, binary=f"ollama · {model}", detail=f"step {step}/{steps_limit} · 等待本地模型响应")
        total_prompt_chars += sum(len(str(m.get("content") or "")) for m in messages) + len(json.dumps(tools, ensure_ascii=False))
        payload = {
            "model": model,
            "messages": messages,
            "tools": tools,
            "options": {
                "num_ctx": num_ctx,
                "num_predict": num_predict,
                "temperature": 0.1,
            },
            "keep_alive": keep_alive,
            "stream": True,
        }
        data: dict[str, Any] = {}
        for attempt in range(2):
            last_live_flush = [0.0]

            def on_activity(received_chars: int) -> None:
                now = time.monotonic()
                if now - last_live_flush[0] < 1.0:
                    return
                last_live_flush[0] = now
                retry_text = f" · 重试 {attempt}" if attempt else ""
                update_live_state(
                    state_root,
                    role=role,
                    binary=f"ollama · {model}",
                    detail=f"step {step}/{steps_limit}{retry_text} · 已接收 {received_chars} 字符",
                    last_activity_at=time.time(),
                )

            try:
                data = _ollama_stream_chat(endpoint, payload, idle_timeout_s, total_timeout_s, on_activity)
                break
            except Exception as exc:
                error_text = str(exc).lower()
                non_retryable = any(marker in error_text for marker in (
                    "context length", "context window", "model not found", "does not exist", "num_predict",
                ))
                retryable = not non_retryable and (
                    isinstance(exc, (TimeoutError, ConnectionError, OSError, ValueError))
                    or "响应提前结束" in str(exc)
                )
                if attempt == 0 and retryable:
                    print(f"  ⚠ [{role} | ollama:{model}] ({task_id}) 本地请求异常，将重试一次：{exc}", flush=True)
                    update_live_state(
                        state_root,
                        role=role,
                        binary=f"ollama · {model}",
                        detail=f"step {step}/{steps_limit} · 请求异常，准备重试：{str(exc)[:100]}",
                    )
                    time.sleep(1)
                    continue
                dur = round(time.monotonic() - t0, 2)
                err_msg = f"Ollama 调用失败 ({dur}s): {exc}"
                print(f"  ✗ [{role} | ollama:{model}] ({task_id}) {err_msg}", flush=True)
                log_event(state_root, {"role": role, "task_id": task_id, "model": f"ollama · {model}", "code": 1, "duration_s": dur, "prompt_chars": total_prompt_chars, "output_chars": total_output_chars, "prompt_tokens": prompt_tokens, "output_tokens": output_tokens})
                record_central_error(
                    state_root,
                    kind="cli_error",
                    task_id=task_id,
                    stage=role,
                    model=f"ollama · {model}",
                    exit_code=1,
                    summary=err_msg,
                    detail=f"{err_msg}\n{last_text[-1200:]}" if last_text else err_msg,
                )
                return 1, last_text, err_msg

        usage = data.get("usage") or {}
        prompt_tokens += int(usage.get("prompt_tokens", 0) or 0)
        output_tokens += int(usage.get("completion_tokens", 0) or 0)
        msg = ((data.get("choices") or [{}])[0]).get("message") or {}
        last_text = str(msg.get("content") or "").strip()
        total_output_chars += len(last_text) + len(json.dumps(msg.get("tool_calls") or [], ensure_ascii=False))
        tool_calls = _extract_ollama_tool_calls(msg)
        with _STATE_LOCK:
            with log_file.open("a", encoding="utf-8") as lf:
                lf.write(f"[{role}:STEP {step}] tools={[c[1] for c in tool_calls]} | text={last_text[:200]}\n")

        if not tool_calls:
            # 若模型第一轮只说话没调用任何编辑/写入工具，强制追问一次让它调用 write_file/edit_file
            if not nudge_used and not get_changed_files(cwd):
                nudge_used = True
                messages.append({"role": "assistant", "content": last_text})
                messages.append({"role": "user", "content": "你还没有调用 write_file 或 edit_file 修改任何文件！请立刻调用工具修改目标文件并运行测试。"})
                continue
            # 结束前自动自检一次（0 额外 Token 通过；失败则把真实报错回喂模型原地修好，杜绝带着语法错误重复提交）
            if not verify_nudge_used and not ran_shell and task_verify_cmd and get_changed_files(cwd):
                verify_nudge_used = True
                vr = subprocess.run(task_verify_cmd, cwd=cwd, shell=True, capture_output=True, text=True, timeout=120)
                if vr.returncode != 0:
                    err_tail = trim_failure_log(vr.stdout, vr.stderr, 1600)
                    messages.append({"role": "assistant", "content": last_text})
                    messages.append({"role": "user", "content": f"【结束前自动验证失败】`{task_verify_cmd}` 未通过：\n{err_tail}\n请立刻定位报错行号修复，修完再运行验证确保全绿！"})
                    continue
            break

        messages.append({"role": "assistant", "content": msg.get("content") or "", **({"tool_calls": msg["tool_calls"]} if msg.get("tool_calls") else {})})
        for call_id, tname, targs in tool_calls:
            if tname == "run_shell":
                ran_shell = True
            obs = _exec_tool(tname, targs)
            with _STATE_LOCK:
                with log_file.open("a", encoding="utf-8") as lf:
                    lf.write(f"[{role}:OBS {tname}] {obs[:300]}\n")
            if msg.get("tool_calls"):
                messages.append({"role": "tool", "tool_call_id": call_id, "content": obs})
            else:
                messages.append({"role": "user", "content": f"[工具 {tname} 返回结果]\n{obs}"})

    dur = round(time.monotonic() - t0, 2)
    print(f"  ✓ [{role} | ollama:{model}] ({task_id}) 结束 ({dur}s)", flush=True)
    log_event(state_root, {"role": role, "task_id": task_id, "model": f"ollama · {model}", "code": 0, "duration_s": dur, "prompt_chars": total_prompt_chars, "output_chars": total_output_chars, "prompt_tokens": prompt_tokens, "output_tokens": output_tokens})
    return 0, last_text, ""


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
    cmd_template, active_model = _apply_role_model(cmd_template, role, cfg)
    display_name = command_display_name(cmd_template, cfg, role)
    timeout_s = int(cfg.get("cli_timeout_s", 600))
    if role in ("L2-review", "L2-plan-fix", "Kimi-review", "Kimi-escalate", "L1-assist", "L1-escalate", "R-review", "R-review-retry", "R-judge"):
        # 非编码审查/诊断角色启用宽松防失控超时兜底（默认 180s），不中断正常核实，仅防 10 分钟死循环烧爆额度
        timeout_s = min(timeout_s, int(cfg.get("review_timeout_s", 180)))
    idle_timeout_s = float(cfg.get("cli_idle_timeout_s", 90))
    bin_lower = Path(cmd_template[0]).name.lower() if cmd_template else ""
    cmd_joined = " ".join(cmd_template).lower()
    # 本地 Ollama 写代码直接走内置兼容工具循环（同时解析原生 tool_calls 与文本 JSON 工具块），避免 deepseek-cli 4.5s 空退
    if ("11434" in cmd_joined or "--api-key ollama" in cmd_joined) and "--read-only" not in cmd_template and role.upper().startswith(("L3", "L2-FIX")):
        return _ollama_coding_agent(cmd_template, prompt, cwd, role, task_id, int(max_steps or 60), state_root, active_model)
    # agy 等非流式深度思考型 CLI 在长 prompt 思考期间可能 90s~240s 无 stdout 刷盘，单独放宽无输出心跳阈值
    if bin_lower in ("agy", "claude"):
        l1_idle = float(cfg.get("l1_idle_timeout_s", 300))
        idle_timeout_s = min(float(timeout_s), max(idle_timeout_s, l1_idle))
    elif "11434" in cmd_joined or "ollama" in cmd_joined:
        # 本地 Ollama 首次加载 18GB 模型与长上下文推理可能需要 120s+，适当放宽心跳阈值
        idle_timeout_s = min(float(timeout_s), max(idle_timeout_s, 240.0))
    reconnect_retries = int(cfg.get("reconnect_retries", 1))
    if bin_lower == "deepseek" and "11434" not in cmd_joined and "ollama" not in cmd_joined:
        # 云端 DeepSeek 按步计费，最多重连 1 次避免网络抖动烧 4 倍账单
        reconnect_retries = min(reconnect_retries, 1)
    backoffs = cfg.get("reconnect_backoff_s", [3, 8, 15])

    cmd = _render_cmd(cmd_template, prompt, max_steps, cwd=cwd)
    binary = cmd[0]
    if not shutil.which(binary):
        msg = (
            f"[{role}] 未找到命令 `{binary}`。\n"
            f"请安装 `{binary}`，或在 {state_root / '.ai/config.json'} 中修改对应命令配置。"
        )
        debug_log(state_root, f"CLI_MISSING {role} ({task_id})", msg, task_id=task_id)
        sys.exit(msg)

    log_file = task_log_path(state_root, task_id)
    tag = f"[{role} | {display_name}]"
    task_part = f" ({task_id})" if task_id != "-" else ""
    desc = f" {detail}" if detail else " 执行中"

    cur_cmd = cmd
    cur_prompt = prompt
    total_duration = 0.0
    code = 1
    out = ""
    err = ""
    acc_prompt_tokens = 0
    acc_cache_hit = 0
    acc_cache_miss = 0
    acc_output_tokens = 0
    acc_agent_steps = 0
    acc_stderr_chars = 0
    acc_token_source = ""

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
            binary=display_name,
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
        read_loop_aborted = False
        # 实时只读死循环熔断器：防止 DeepSeek 把 60 步全部耗在 grep/sed 只读搜索上，提前截停转交写代码接力
        enable_read_guard = (
            role in ("L3-code", "L3-fix", "L3A-biz", "L3B-test")
            and bin_lower == "deepseek"
            and (max_steps or 0) >= 25
            and not get_changed_files(cwd)
        )
        read_guard_limit = max(18, min(25, (max_steps or 60) // 2 - 5))
        max_seen_step = [0]
        saw_write_tool = [False]
        last_git_check = [t0]

        with log_file.open("a", encoding="utf-8") as lf:
            with _STATE_LOCK:
                lf.write(
                    f"\n{'=' * 72}\n"
                    f"[{now_iso()}] CLI_START {role} ({task_id}) | bin={binary} | display={display_name} | attempt={attempt + 1}\n"
                    f"{'-' * 72}\n"
                    f"[PROMPT ({len(cur_prompt)} chars)]\n{cur_prompt}\n"
                    f"{'-' * 72}\n"
                )
                lf.flush()

            tx_path: Optional[Path] = None
            launch_cmd = list(cur_cmd)
            if bin_lower == "deepseek" and "--transcript" not in launch_cmd:
                tx_path = Path(tempfile.gettempdir()) / f"aiteam_ds_tx_{os.getpid()}_{int(time.time() * 1000)}_{attempt}.jsonl"
                launch_cmd = [launch_cmd[0], "--transcript", str(tx_path), *launch_cmd[1:]]

            proc = subprocess.Popen(
                launch_cmd,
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
                        if enable_read_guard and label == "STDOUT":
                            m_st = re.search(r"\[Worker step (\d+)\]", line)
                            if m_st:
                                sn = int(m_st.group(1))
                                if sn > max_seen_step[0]:
                                    max_seen_step[0] = sn
                            if any(wt in line for wt in ("apply_patch", "write_file", "edit_file", "create_file")):
                                saw_write_tool[0] = True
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
                    cur_step_n = max_seen_step[0]
                    has_written = saw_write_tool[0]
                if enable_read_guard and cur_step_n >= read_guard_limit and not has_written and (now_m - last_git_check[0]) >= 2.0:
                    last_git_check[0] = now_m
                    if not get_changed_files(cwd):
                        read_loop_aborted = True
                        break
                if idle_timeout_s > 0 and idle_s >= idle_timeout_s:
                    timed_out = True
                    stall_timed_out = True
                    break
                if timeout_s > 0 and (now_m - t0) >= timeout_s:
                    timed_out = True
                    break
                time.sleep(0.5)

            if timed_out or read_loop_aborted:
                proc.terminate()
                try:
                    proc.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait()
                code = 125 if read_loop_aborted else 124
                with _STATE_LOCK:
                    if read_loop_aborted:
                        lf.write(f"[READ_LOOP_GUARD] {role} 已连续只读 {max_seen_step[0]} 步未修改任何文件，提前截停省 Token 并转入强制写代码接力\n")
                    elif stall_timed_out:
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
        acc_stderr_chars += len(err)

        # 精确采集本次调用的真实/回放 Token 消耗（DeepSeek --transcript 逐轮上下文展开 / CLI usage / Kimi stderr 轮次统计）
        attempt_steps = max(max_seen_step[0], len(re.findall(r"\[Worker step \d+\]", out)))
        if attempt_steps == 0 and bin_lower == "kimi" and err:
            kimi_bullets = len(re.findall(r"(?m)^\s*•\s+", err))
            kimi_tools = len(re.findall(r"(?:---exit \d+|Let me read|Let me check|Let me search|Now check|Confirmed:)", err))
            attempt_steps = max(kimi_bullets, 1 + kimi_tools // 2) if (kimi_bullets or kimi_tools) else 0
        tx_stats = _parse_deepseek_transcript(tx_path) if tx_path else None
        if tx_path:
            try:
                tx_path.unlink(missing_ok=True)
            except OSError:
                pass
        if tx_stats:
            acc_prompt_tokens += tx_stats["prompt_tokens"]
            acc_cache_hit += tx_stats["cache_hit_tokens"]
            acc_cache_miss += tx_stats["cache_miss_tokens"]
            acc_output_tokens += tx_stats["output_tokens"]
            acc_agent_steps += tx_stats["agent_steps"]
            acc_token_source = "transcript"
        else:
            cli_u = _extract_cli_usage_from_text(out, err)
            if cli_u:
                acc_prompt_tokens += cli_u["prompt_tokens"]
                acc_cache_hit += cli_u["cache_hit_tokens"]
                acc_cache_miss += cli_u["cache_miss_tokens"]
                acc_output_tokens += cli_u["output_tokens"]
                acc_token_source = "cli_usage"
            if attempt_steps > 0:
                acc_agent_steps += attempt_steps

        if not read_loop_aborted and _is_disconnect_error(code, out, err, timed_out) and attempt < reconnect_retries:
            wait_s = backoffs[min(attempt, len(backoffs) - 1)] if backoffs else 3
            reason_hint = (
                f"静默断联({idle_timeout_s:.0f}s无输出)" if stall_timed_out
                else f"超时({timeout_s}s)" if timed_out
                else f"退出码={code}/连接异常"
            )
            cur_cmd, cur_prompt, mode = _build_resume_cmd_and_prompt(
                cmd_template, prompt, cwd, max_steps, out, err, stall_timed_out=stall_timed_out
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

    ev_payload: dict[str, Any] = {
        "role": role,
        "task_id": task_id,
        "cmd": binary,
        "model": display_name,
        "exit_code": code,
        "duration_s": total_duration,
        "prompt_chars": len(prompt),
        "output_chars": len(out),
        "stderr_chars": acc_stderr_chars,
        "agent_steps": acc_agent_steps,
    }
    if acc_prompt_tokens + acc_output_tokens > 0:
        ev_payload.update({
            "prompt_tokens": acc_prompt_tokens,
            "cache_hit_tokens": acc_cache_hit,
            "cache_miss_tokens": acc_cache_miss,
            "output_tokens": acc_output_tokens,
            "token_source": acc_token_source or "transcript",
        })
    log_event(state_root, ev_payload)
    if (code != 0 or timed_out or stall_timed_out) and not read_loop_aborted and not (not timed_out and code in (-15, -2, 130, 143)):
        err_reason = (
            f"静默超时 ({idle_timeout_s:.0f}s 无输出)" if stall_timed_out
            else f"执行超时 ({timeout_s}s)" if timed_out
            else f"退出码={code}"
        )
        record_central_error(
            state_root,
            kind="cli_error",
            task_id=task_id or "-",
            stage=role,
            model=display_name,
            exit_code=code,
            summary=f"[{role} | {display_name}] CLI 失败：{err_reason} ({total_duration}s)",
            detail=trim_failure_log(out, err, 2600),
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


def get_filtered_diff(root: Path, changed: list[tuple[str, str]], cfg: dict[str, Any], truncate: bool = True) -> str:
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
    if truncate and len(diff_out) > max_chars:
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


def write_failure_artifact(root: Path, task_id: str, round_no: int, stage_name: str, full_fb: str) -> str:
    """完整错误落盘，模型默认只接收定位摘要，需要时再读取原文。"""
    safe_stage = re.sub(r"[^A-Za-z0-9_-]+", "-", stage_name).strip("-") or "failure"
    folder = task_folder(root, task_id) / "failures"
    folder.mkdir(parents=True, exist_ok=True)
    artifact = folder / f"round-{max(1, int(round_no)):02d}-{safe_stage}.log"
    artifact.write_text(full_fb, encoding="utf-8")
    tail_lines = [ln.strip() for ln in full_fb.splitlines() if ln.strip()]
    short_sum = (tail_lines[-1] if tail_lines else f"{stage_name} 失败")[:220]
    record_central_error(
        root,
        kind="stage_failure",
        task_id=task_id,
        round_no=round_no,
        stage=stage_name,
        summary=f"[{stage_name}] {short_sum}",
        detail=full_fb[:3000],
    )
    return artifact.relative_to(root).as_posix()


def apply_round_failure(
    task: dict[str, Any], round_no: int, stage_name: str, sig_val: str, short_summary: str, full_fb: str,
    feedback_file: str = "",
) -> None:
    """完整保存当前反馈与历史原因，确保进程重启后 L3 仍能取得原始错误。"""
    task["retries"] = round_no
    task["last_feedback"] = full_fb
    if feedback_file:
        task["last_feedback_file"] = feedback_file
    task.setdefault("attempt_history", []).append(
        {
            "round": round_no,
            "stage": stage_name,
            "sig": sig_val,
            "summary": short_summary[:220],
            "reason": full_fb,
            "feedback_file": feedback_file,
        }
    )


def record_env_orchestration_failure(
    task: dict[str, Any], round_no: int, stage_name: str, sig_val: str, short_summary: str,
    full_fb: str, feedback_file: str = "", category: str = "environment",
) -> None:
    """环境/编排/基础设施问题：完整保存历史与日志（供断点恢复与排错），但绝不增加 L3 失败次数、不推进模型升级。"""
    task["last_feedback"] = full_fb
    if feedback_file:
        task["last_feedback_file"] = feedback_file
    task.setdefault("attempt_history", []).append(
        {
            "round": round_no,
            "stage": stage_name,
            "sig": sig_val,
            "summary": short_summary[:220],
            "reason": full_fb,
            "feedback_file": feedback_file,
            "category": category,
        }
    )


def format_attempt_ledger(history: list[dict[str, Any]], exclude_latest: bool = False) -> str:
    """历史仅注入去重摘要；完整原因仍保存在任务存档和 failures/*.log。"""
    entries = list(history[:-1] if exclude_latest else history)
    if not entries:
        return ""
    lines: list[str] = []
    for item in entries[-4:]:
        detail = str(item.get("summary") or item.get("reason") or "").strip()
        if len(detail) > 220:
            detail = detail[:217] + "..."
        artifact = str(item.get("feedback_file") or "").strip()
        suffix = f"；完整日志：{artifact}" if artifact else ""
        lines.append(f"- 第{item['round']}轮 [{item['stage']}]：{detail}{suffix}")
    return "历史失败摘要（当前错误不在这里重复；严禁重复相同方案）：\n" + "\n".join(lines)


def feedback_for_model(root: Path, task: dict[str, Any], feedback: str, max_chars: int = 1800) -> str:
    """报错原文未超长时直接全文内联（避免诱导 AI 白花步数去读 failures/*.log）；仅超长时才截断并附日志路径。"""
    if len(feedback or "") <= max_chars:
        return feedback
    artifact = str(task.get("last_feedback_file") or "").strip()
    if artifact:
        candidate = (root / artifact).resolve()
        expected_parent = (task_folder(root, str(task.get("id") or "-")) / "failures").resolve()
        if candidate.parent == expected_parent and candidate.is_file():
            excerpt = trim_failure_log(feedback, "", max_chars)
            return (
                f"报错过长已截断（完整原文共 {len(feedback)} 字符，保存在 `{artifact}`，仅当下方摘要不足以定位时再读该文件；"
                "不得读取或修改 `.ai/` 中的其他文件）。\n"
                f"以下是首尾定位摘要：\n{excerpt}"
            )
    return trim_failure_log(feedback, "", max_chars)


def append_north_star(root: Path, notes: list[str]) -> None:
    """兼容保留：产品共识已沉淀在 .ai/SPEC.md 顶部，不再重复写入避坑铁律文件以减少冗余。"""
    return None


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


def _spec_history_dir(root: Path) -> Path:
    d = ai_paths(root)["dir"] / "spec_history"
    d.mkdir(parents=True, exist_ok=True)
    return d


def compute_spec_diff(old_text: str, new_text: str) -> dict[str, Any]:
    """计算两版项目蓝图之间的结构化行级 Diff 与受影响章节，供前端红绿可视化对比与 L2 增量同步使用。"""
    old_lines = (old_text or "").replace("\r\n", "\n").splitlines()
    new_lines = (new_text or "").replace("\r\n", "\n").splitlines()

    # 预先映射每一行所属的 ## 章节标题
    def _line_sections(lines: list[str]) -> list[str]:
        sec = "项目概览"
        out: list[str] = []
        for ln in lines:
            if ln.startswith("## "):
                sec = ln[3:].strip()
            out.append(sec)
        return out

    old_secs = _line_sections(old_lines)
    new_secs = _line_sections(new_lines)

    sm = difflib.SequenceMatcher(None, old_lines, new_lines)
    added = 0
    removed = 0
    changed_sections: list[str] = []
    sec_stats: dict[str, dict[str, int]] = {}
    hunks: list[dict[str, Any]] = []

    def _touch_sec(sec_name: str, add_n: int = 0, del_n: int = 0) -> None:
        if sec_name not in sec_stats:
            sec_stats[sec_name] = {"added": 0, "removed": 0}
            changed_sections.append(sec_name)
        sec_stats[sec_name]["added"] += add_n
        sec_stats[sec_name]["removed"] += del_n

    for group in sm.get_grouped_opcodes(n=2):
        i1, i2 = group[0][1], group[-1][2]
        j1, j2 = group[0][3], group[-1][4]
        hunk_sec = new_secs[j1] if j1 < len(new_secs) else (old_secs[i1] if i1 < len(old_secs) else "项目概览")
        hunk_lines: list[dict[str, Any]] = []
        for tag, a1, a2, b1, b2 in group:
            if tag == "equal":
                for k in range(a2 - a1):
                    hunk_lines.append({"type": "ctx", "old_ln": a1 + k + 1, "new_ln": b1 + k + 1, "text": old_lines[a1 + k]})
            if tag in ("replace", "delete"):
                for k in range(a1, a2):
                    removed += 1
                    _touch_sec(old_secs[k], del_n=1)
                    hunk_lines.append({"type": "del", "old_ln": k + 1, "new_ln": None, "text": old_lines[k]})
            if tag in ("replace", "insert"):
                for k in range(b1, b2):
                    added += 1
                    _touch_sec(new_secs[k], add_n=1)
                    hunk_lines.append({"type": "add", "old_ln": None, "new_ln": k + 1, "text": new_lines[k]})
        hunks.append({
            "header": f"@@ -{i1 + 1},{i2 - i1} +{j1 + 1},{j2 - j1} @@ {hunk_sec}",
            "section": hunk_sec,
            "lines": hunk_lines,
        })

    return {
        "has_changes": bool(added or removed),
        "added": added,
        "removed": removed,
        "changed_sections": changed_sections,
        "section_stats": sec_stats,
        "hunks": hunks[:80],
    }


def save_spec_snapshot(root: Path, old_spec: str, new_spec: str, note: str = "") -> dict[str, Any]:
    """在蓝图发生修订/保存时记录版本快照到 .ai/spec_history/（最多保留 25 版），返回本次变更摘要。"""
    hist_dir = _spec_history_dir(root)
    idx_file = hist_dir / "index.json"
    versions: list[dict[str, Any]] = []
    if idx_file.exists():
        try:
            versions = json.loads(idx_file.read_text(encoding="utf-8"))
        except Exception:
            versions = []

    # 首次有旧版蓝图但还没有历史基线时，先落盘 v1 基线，确保第一次修订就能看到清晰 Diff！
    if not versions and (old_spec or "").strip() and old_spec.strip() != (new_spec or "").strip():
        v1_id = "v001"
        (hist_dir / f"{v1_id}.md").write_text(old_spec, encoding="utf-8")
        versions.append({
            "id": v1_id,
            "ts": now_iso(),
            "note": "初始蓝图基线",
            "added": len(old_spec.splitlines()),
            "removed": 0,
            "changed_sections": [],
        })

    diff_info = compute_spec_diff(old_spec, new_spec)
    if not diff_info["has_changes"] and versions:
        return diff_info

    next_num = len(versions) + 1
    if versions:
        m = re.search(r"(\d+)$", str(versions[-1].get("id") or ""))
        if m:
            next_num = max(next_num, int(m.group(1)) + 1)
    vid = f"v{next_num:03d}"
    (hist_dir / f"{vid}.md").write_text(new_spec, encoding="utf-8")
    versions.append({
        "id": vid,
        "ts": now_iso(),
        "note": (note or "蓝图更新").strip()[:140],
        "added": diff_info["added"],
        "removed": diff_info["removed"],
        "changed_sections": diff_info["changed_sections"][:10],
    })
    if len(versions) > 25:
        for dropped in versions[:-25]:
            (hist_dir / f"{dropped.get('id')}.md").unlink(missing_ok=True)
        versions = versions[-25:]
    idx_file.write_text(json.dumps(versions, ensure_ascii=False, indent=2), encoding="utf-8")
    return diff_info


def get_spec_history_and_diff(root: Path, base_ver: Optional[str] = None) -> dict[str, Any]:
    """读取蓝图版本列表及「当前蓝图 vs 指定历史版本（默认上一版）」的可视化 Diff。"""
    spec_path = ai_paths(root)["spec"]
    cur_spec = spec_path.read_text(encoding="utf-8") if spec_path.exists() else ""
    hist_dir = ai_paths(root)["dir"] / "spec_history"
    idx_file = hist_dir / "index.json"
    versions: list[dict[str, Any]] = []
    if idx_file.exists():
        try:
            versions = json.loads(idx_file.read_text(encoding="utf-8"))
        except Exception:
            versions = []

    if not versions:
        return {
            "version_count": 1 if cur_spec.strip() else 0,
            "current_version": "v001" if cur_spec.strip() else "",
            "base_version": "",
            "base_note": "",
            "latest_note": "",
            "versions": [],
            "diff": {"has_changes": False, "added": 0, "removed": 0, "changed_sections": [], "section_stats": {}, "hunks": []},
        }

    latest = versions[-1]
    chosen_base: Optional[dict[str, Any]] = None
    if base_ver:
        chosen_base = next((v for v in versions if v.get("id") == base_ver), None)
    if chosen_base is None and len(versions) >= 2:
        chosen_base = versions[-2]

    if chosen_base:
        bf = hist_dir / f"{chosen_base['id']}.md"
        base_text = bf.read_text(encoding="utf-8") if bf.exists() else ""
        diff_info = compute_spec_diff(base_text, cur_spec)
    else:
        diff_info = {"has_changes": False, "added": 0, "removed": 0, "changed_sections": [], "section_stats": {}, "hunks": []}

    return {
        "version_count": len(versions),
        "current_version": str(latest.get("id") or ""),
        "latest_ts": str(latest.get("ts") or ""),
        "latest_note": str(latest.get("note") or ""),
        "base_version": str(chosen_base.get("id") or "") if chosen_base else "",
        "base_note": str(chosen_base.get("note") or "") if chosen_base else "",
        "versions": list(reversed(versions)),
        "diff": diff_info,
    }


def build_blueprint_sync_scope(root: Path) -> str:
    """根据最新蓝图 Diff 自动拼装给 L2 的同步需求，让「修订蓝图 -> 同步任务看板」一键无缝打通。"""
    info = get_spec_history_and_diff(root)
    d = info.get("diff") or {}
    if d.get("has_changes"):
        sec_str = "、".join(d.get("changed_sections") or []) or "多处章节"
        diff_lines: list[str] = []
        for h in (d.get("hunks") or [])[:12]:
            diff_lines.append(h.get("header", ""))
            for ln in (h.get("lines") or []):
                if ln["type"] == "add":
                    diff_lines.append(f"+ {ln['text']}")
                elif ln["type"] == "del":
                    diff_lines.append(f"- {ln['text']}")
        snippet = "\n".join(diff_lines)[:2600]
        note = info.get("latest_note") or "最新蓝图修订"
        return (
            f"请对照项目蓝图（SPEC.md）的最新修订（说明：{note}；涉及章节：{sec_str}；+{d.get('added', 0)}/-{d.get('removed', 0)} 行），"
            "仅在必要时同步任务看板：只为蓝图真正新加入、且尚未被任何已有任务覆盖的功能新增任务；修改受蓝图改动直接影响的未完成任务；删除蓝图已移除的未完成任务；"
            "已完成（done）任务保持锁定，已被现有任务覆盖的内容绝不重复新增，如无需变动请全部返回空数组。\n\n"
            f"【蓝图最新变更 Diff】\n{snippet}"
        )
    return (
        "请对照当前完整项目蓝图（SPEC.md）与现有任务清单做必要性对齐："
        "仅当蓝图中存在明确功能缺口且尚未被任何已完成/未完成任务覆盖时，才补充必要的新任务；"
        "如现有任务已覆盖蓝图核心功能，严禁重复新增或凑无用任务（直接返回空数组即可）；已完成（done）任务保持锁定。"
    )


def l1_refine_spec(root: Path, cfg: dict[str, Any], revision_note: str) -> str:
    """基于现有 .ai/SPEC.md 增量修订蓝图（可供 CLI 和 Web UI 复用），自动保存版本快照用于可视化 Diff。"""
    paths = ai_paths(root)
    if not paths["spec"].exists():
        sys.exit(f"缺少 {paths['spec']}，请先运行 `spec` 生成蓝图。")
    cur_spec = paths["spec"].read_text(encoding="utf-8")
    prompt = f"""你是项目总管兼产品总设计师（L1 决策层）。
以下是当前项目设计蓝图（.ai/SPEC.md）：
{cur_spec}

用户提出的修订意见：
{revision_note}

请直接输出修订后的完整项目蓝图（保留清晰的分章节结构，精准落实用户的调整，不要丢失未要求改动的重要约束）。"""
    code, out, err = run_cli(cfg["l1_cmd"], prompt, cwd=root, role="L1-refine", detail="正在按你的意见修订蓝图")
    if code != 0 or not out:
        sys.exit(f"[L1] 修订蓝图失败：\n{err or out}")
    updated = out.strip() + "\n"
    paths["spec"].write_text(updated, encoding="utf-8")
    save_spec_snapshot(root, cur_spec, updated, note=revision_note)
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


def _ensure_read_only_cmd(cmd_template: list[str]) -> list[str]:
    """为 deepseek 等支持 --read-only 的 CLI 自动加上只读标记，防止 L2 验收/规划时跑写操作。"""
    cmd = list(cmd_template or [])
    if not cmd:
        return cmd
    bin_lower = Path(cmd[0]).name.lower()
    if bin_lower == "deepseek" and "--read-only" not in cmd:
        idx = cmd.index("--prompt") if "--prompt" in cmd else len(cmd)
        cmd.insert(idx, "--read-only")
    return cmd


def _validate_l2_json(role: str, out: str, expect_json: str) -> None:
    if role == "L2-review":
        _parse_review_verdict(out)
    else:
        extract_json(out, expect=expect_json)


def run_l2_cli(
    cfg: dict[str, Any],
    prompt: str,
    cwd: Path,
    role: str,
    task_id: Optional[str] = None,
    detail: str = "",
    expect_json: Optional[str] = None,
) -> tuple[int, str, str, bool]:
    """统一调用 L2；失败时如实返回，由上层停机，绝不自动切换 L1。
    当 expect_json 指定时，无论 L2 使用哪家引擎（deepseek/ollama/kimi/agy/claude/codex），
    都强制注入严格 JSON 协议、对 deepseek 启用 --read-only 与低步数限制、对 Ollama 走零工具 JSON-Mode，
    并在首次输出非合法 JSON 时自动无工具重试 1 次。
    返回 (code, out, err, used_l1_fallback)；第四项保留兼容且恒为 False。
    """
    eff_cmd = _ensure_read_only_cmd(cfg["l2_cmd"]) if expect_json else list(cfg["l2_cmd"])
    eff_prompt = prompt
    eff_max_steps: Optional[int] = None
    if expect_json:
        shape_desc = "JSON 数组 `[...]`" if expect_json == "list" else "JSON 对象 `{...}`"
        header = (
            f"【严格 JSON 输出协议】你现在处于 L2 决策/验收角色（{role}）。\n"
            f"1. **严禁调用任何工具、Shell、读文件或搜索命令**（所有必需上下文已提供）。\n"
            f"2. **严禁输出任何思考过程、`[Plan step ...]`、Markdown 说明或寒暄**。\n"
            f"3. 直接且仅输出一个合法的 {shape_desc}。\n\n"
        )
        eff_prompt = header + prompt
        eff_max_steps = 8 if expect_json == "list" else 2

    def _call_once(call_prompt: str, call_role: str, call_steps: Optional[int]) -> tuple[int, str, str]:
        if expect_json:
            direct = _ollama_direct_json_chat(cwd, cfg, eff_cmd, call_prompt, call_role, task_id or "-", detail)
            if direct is not None:
                return direct
        return run_cli(
            eff_cmd, call_prompt, cwd=cwd, role=call_role, task_id=task_id,
            max_steps=call_steps, detail=detail,
        )

    code, out, err = _call_once(eff_prompt, role, eff_max_steps)
    if not expect_json:
        return code, out, err, False

    last_exc: Optional[Exception] = None
    if code == 0 and out.strip():
        try:
            _validate_l2_json(role, out, expect_json)
            return code, out, err, False
        except ValueError as exc:
            last_exc = exc
    elif code != 0 and ("max steps reached" in (out + "\n" + err).lower() or "[plan step" in out.lower()):
        last_exc = ValueError("模型未直接输出 JSON 而是尝试调工具/规划步骤")

    # 任意引擎首次未能输出合法 JSON 时，自动无工具强制重格式化重试 1 次
    if last_exc is not None:
        shape_desc = "JSON 数组 `[...]`" if expect_json == "list" else "JSON 对象 `{...}`"
        raw_tail = (out or "")[-1800:]
        is_tool_noise = ("[plan step" in raw_tail.lower()) or ("[worker step" in raw_tail.lower()) or ("deepseek-agent v" in raw_tail.lower())
        retry_hint = (
            "上一轮你违规打印了工具执行日志，没有输出合法 JSON。**本轮严禁任何工具调用与过程说明**，请直接依据下方任务与内容，立即只输出所需的合法 "
            if is_tool_noise
            else f"上一轮输出未能解析为合法 {shape_desc}（原因：{last_exc}）。请直接且仅输出一个合法的 "
        )
        retry_body = prompt if is_tool_noise else f"[上一轮输出摘要]\n{raw_tail}\n\n[原始要求]\n{prompt}"
        retry_prompt = f"【最终 JSON 强制输出重试】{retry_hint}{shape_desc}，不要任何其他字符！\n\n{retry_body}"
        print(f"  🔁 [{role}] 输出非合法 JSON，已自动切换严格无工具 JSON 模式重试 1 次...", flush=True)
        r_code, r_out, r_err = _call_once(retry_prompt, f"{role}-json-retry", 1)
        if r_code == 0 and r_out.strip():
            try:
                _validate_l2_json(role, r_out, expect_json)
                return r_code, r_out, r_err, False
            except ValueError as exc2:
                last_exc = exc2
                out, err, code = r_out, r_err, r_code
        else:
            out, err, code = r_out, r_err, r_code
        fail_note = f"返回非合法 JSON：{last_exc}"
        err = f"{err}\n{fail_note}".strip() if err else fail_note
    return code, out, err, False


def _find_oversized_tasks(root: Path, tasks: list[dict[str, Any]], max_biz_files: int = 2, max_total_lines: int = 1500) -> list[str]:
    """硬性检测不符合 60 步预算的超大任务（多业务文件 / 多个独立 Vue 面板 / 前后端混写 / 总行数超标 / 验收面过多）。"""
    reasons: list[str] = []
    for t in tasks:
        tid = str(t.get("id") or "?")
        biz_files, _ = split_task_files(t.get("files") or [])
        vue_files = [f for f in biz_files if str(f).lower().endswith(".vue")]
        has_py = any(str(f).lower().endswith(".py") for f in biz_files)
        has_fe = any(str(f).lower().endswith((".vue", ".js", ".mjs", ".ts", ".tsx", ".jsx", ".css")) for f in biz_files)
        total_lines = 0
        big_single: list[str] = []
        for f in biz_files:
            p = root / _norm_rel(str(f))
            if p.is_file():
                try:
                    n = sum(1 for _ in p.open("r", encoding="utf-8", errors="replace"))
                    total_lines += n
                    if n >= 1000:
                        big_single.append(f"{Path(f).name}({n}行)")
                except Exception:
                    pass
        probs: list[str] = []
        if len(biz_files) > max_biz_files:
            probs.append(f"业务文件 {len(biz_files)} 个>{max_biz_files}")
        if len(vue_files) > 1:
            probs.append(f"同时改 {len(vue_files)} 个独立 Vue 面板({', '.join(Path(x).name for x in vue_files)})")
        if has_py and has_fe:
            probs.append("前后端混写(.py 与前端文件须拆成两个有 depends_on 的任务)")
        if total_lines > max_total_lines:
            probs.append(f"目标总行数约 {total_lines}>{max_total_lines}")
        if big_single and len(biz_files) > 1:
            probs.append(f"含超大单文件 {'、'.join(big_single)} 须单独成任务")
        clauses = [c.strip() for c in re.split(r"[；;。\n]+", str(t.get("criteria") or "")) if len(c.strip()) >= 6]
        if len(clauses) > 4:
            probs.append(f"验收条款 {len(clauses)} 条>4（疑似多个功能面）")
        if probs:
            reasons.append(f"- [{tid}] {t.get('title', '')}：{'；'.join(probs)}")
    return reasons


def _normalize_planned_task(t: dict[str, Any], tid: str, cfg: dict[str, Any], reset_state: bool = True) -> dict[str, Any]:
    return {
        "id": tid,
        "title": str(t.get("title") or tid),
        "criteria": str(t.get("criteria") or ""),
        "files": t.get("files", []) if isinstance(t.get("files"), list) else [],
        "context_files": t.get("context_files", []) if isinstance(t.get("context_files"), list) else [],
        "spec_excerpt": str(t.get("spec_excerpt") or ""),
        "implementation_steps": t.get("implementation_steps", []) if isinstance(t.get("implementation_steps"), list) else [],
        "verify_cmd": str(t.get("verify_cmd") or cfg.get("verify_cmd", "")),
        "depends_on": t.get("depends_on", []) if isinstance(t.get("depends_on"), list) else [],
        "skip_review": bool(t.get("skip_review", False)),
        "status": "todo" if reset_state else str(t.get("status") or "todo"),
        "retries": 0 if reset_state else int(t.get("retries", 0)),
        "attempt_history": [] if reset_state else (t.get("attempt_history") or []),
    }


def _norm_task_title_for_dedup(title: str) -> str:
    s = (title or "").strip().lower()
    s = re.sub(r"^(前端|后端|全栈|测试|重构|优化|修复|新增|实现|feat|fix|chore|test)\s*[:：\-—/]\s*", "", s)
    s = re.sub(r"[\s\-_—:：,，.。/()（）\[\]【】'\"`]+", "", s)
    return s


def _filter_redundant_added_tasks(
    candidates: list[dict[str, Any]],
    existing_pool: list[dict[str, Any]],
    scope_goal: str = "",
) -> tuple[list[dict[str, Any]], list[str]]:
    """【L2 任务新增硬边界门禁（0 Token 确定性去重 & 反无用任务过滤）】
    拦截三类多余任务：
    1. 与已完成/现有未完成任务（或本批已保留的新任务）高度重复的任务；
    2. 未修改任何文件的空壳任务（files 为空）；
    3. 非用户明确要求文档时的纯 Markdown / 人工验收报告 / 凑数审查类无用任务。
    """
    scope_low = (scope_goal or "").lower()
    scope_wants_docs = any(k in scope_low for k in ("readme", "文档", "markdown", ".md", "说明文档", "changelog", "docs"))
    filler_title_re = re.compile(
        r"(人工验收|肉眼|端到端验收记录|全量回归检查|代码复审|文档整理|补充注释|例行检查|二次确认|smoke\s*report)",
        re.I,
    )

    def _file_set(task_obj: dict[str, Any]) -> set[str]:
        return {str(f).strip().lstrip("./").lower() for f in (task_obj.get("files") or []) if str(f).strip()}

    pool_entries: list[tuple[str, str, set[str]]] = []
    for t in existing_pool:
        tid = str(t.get("id") or "已有任务")
        nt = _norm_task_title_for_dedup(str(t.get("title") or ""))
        pool_entries.append((tid, nt, _file_set(t)))

    kept: list[dict[str, Any]] = []
    dropped_reasons: list[str] = []

    for item in candidates:
        title = str(item.get("title") or "").strip()
        nt = _norm_task_title_for_dedup(title)
        fset = _file_set(item)

        if not title:
            dropped_reasons.append("丢弃无标题空任务")
            continue

        # 边界 1：空壳任务（未声明任何需要改动/新建的文件）
        if not fset:
            dropped_reasons.append(f"拦截空壳无用任务「{title}」（files 为空，不产生实际代码交付）")
            continue

        # 边界 2：纯文档 / 人工验收报告 / 凑数检查任务（除非用户明确要求写文档）
        all_doc_only = all(f.endswith((".md", ".txt")) or f.startswith("deliverables/") for f in fset)
        if not scope_wants_docs and all_doc_only:
            dropped_reasons.append(f"拦截纯文档/人工报告类无用任务「{title}」（仅涉及 {sorted(fset)}）")
            continue
        if filler_title_re.search(title) and all_doc_only:
            dropped_reasons.append(f"拦截非代码凑数任务「{title}」")
            continue

        # 边界 3：与现有任务或本批前面已保留任务的重复拦截
        dup_hit: Optional[str] = None
        for ref_id, ref_nt, ref_files in pool_entries:
            if not nt or not ref_nt:
                continue
            title_sim = difflib.SequenceMatcher(None, nt, ref_nt).ratio()
            inter = len(fset & ref_files)
            union = len(fset | ref_files)
            file_jaccard = (inter / union) if union else 0.0
            if title_sim >= 0.82:
                dup_hit = f"与 [{ref_id}] 标题高度重复（相似度 {title_sim:.0%}）"
                break
            if fset and ref_files and file_jaccard >= 0.85 and title_sim >= 0.55:
                dup_hit = f"与 [{ref_id}] 修改文件高度重叠（{file_jaccard:.0%}）且目标相似（{title_sim:.0%}）"
                break

        if dup_hit:
            dropped_reasons.append(f"拦截重复任务「{title}」（{dup_hit}）")
            continue

        kept.append(item)
        pool_entries.append((str(item.get("id") or f"NEW-{len(kept)}"), nt, fset))

    return kept, dropped_reasons


def _l2_smart_patch_plan(
    root: Path,
    cfg: dict[str, Any],
    scope_goal: str,
    existing_tasks: list[dict[str, Any]],
    spec: str,
    repo_map: str,
    memory: str,
) -> None:
    """【L2 智能增量规划（统一增/删/改补丁模式）】
    根据用户自然语言需求自主判断删除、修改/拆分、或新增任务：
    - 代码层面 100% 锁定所有 done 任务，绝不允许改动或删除；
    - 未被点名修改/删除的未完成任务自动原样保留；
    - 通过结构化 Patch JSON + 代码级去重/反无用门禁，从根源杜绝「重复造任务 / 凑无用任务」。
    """
    paths = ai_paths(root)
    done_tasks = [t for t in existing_tasks if t.get("status") == "done"]
    pending_tasks = [t for t in existing_tasks if t.get("status") != "done"]
    done_ids = {str(t.get("id") or "") for t in done_tasks}
    nums = [int(m.group(1)) for t in existing_tasks for m in [re.search(r"(\d+)$", str(t.get("id", "")))] if m]
    next_index = (max(nums) + 1) if nums else (len(existing_tasks) + 1)

    done_lines = []
    for t in done_tasks:
        fs = ", ".join((t.get("files") or [])[:4])
        f_hint = f" [files: {fs}]" if fs else ""
        done_lines.append(f"- [{t['id']}] (done · 已锁定严禁修改/删除) {t['title']}{f_hint}")
    pending_json = json.dumps(pending_tasks, ensure_ascii=False, indent=2) if pending_tasks else "[]"
    spec_ref = spec[:16000] + ("\n... (蓝图过长已截断)" if len(spec) > 16000 else "")
    repo_ref = repo_map[:3000] + ("\n... (目录树已截断)" if len(repo_map) > 3000 else "")

    prompt = f"""你是项目交付负责人（L2 智能任务规划器）。
请**严格根据用户的自然语言需求**，自主判断应该对现有未完成任务列表执行哪些操作：**删除 (`delete_ids`)、修改 (`update_tasks`)、新增 (`add_tasks`)**（可以单做一种，也可以同时组合；**如果现有任务已经足够覆盖需求，三者都可以为空 `[]`**）。

【已完成任务（代码级锁定，严禁放进 delete_ids 或 update_tasks，且严禁在 add_tasks 里重复造同类任务）】
{chr(10).join(done_lines) if done_lines else "（暂无已完成任务）"}

【当前未完成任务列表（未被你列入 delete_ids 或 update_tasks 的任务会自动原样保留）】
{pending_json}

【参考：项目蓝图摘要（仅当用户要求新增功能或同步蓝图时参考）】
{spec_ref}

【参考：仓库文件树摘要】
{repo_ref}
{f"{chr(10)}【项目共享记忆】{chr(10)}{memory}{chr(10)}" if memory else ""}
【用户的最新需求指令（唯一决策依据）】
{scope_goal}

【严格执行铁律与新增任务边界】
1. **只输出一个合法 JSON 对象**（不要 Markdown 说明或多余文字），结构固定如下：
{{
  "summary": "一句中文概括做了哪些增/删/改（如无需变动写明原因）",
  "delete_ids": ["仅填需要删除的未完成任务 ID；不删就填 []"],
  "update_tasks": [{{ "id": "要修改的未完成任务 ID", "title": "...", "criteria": "...", "files": [...], "context_files": [...], "spec_excerpt": "...", "implementation_steps": [...], "verify_cmd": "...", "depends_on": [...] }}],
  "add_tasks": [{{ "id": "T{next_index}", "title": "...", "criteria": "...", "files": [...], "context_files": [...], "spec_excerpt": "...", "implementation_steps": [...], "verify_cmd": "...", "depends_on": [] }}]
}}
2. **「最小必要新增」硬边界 — 宁缺毋滥，严禁重复或无用任务！**
   - **能不加就不加**：新增每一条 `add_tasks` 前，必须先核对【已完成任务】与【当前未完成任务列表】；凡是已有任务已经覆盖（或只需微调现有未完成任务即可覆盖）的功能，**严禁新增**（宁可用 `update_tasks` 微调现有未完成任务，也不要新建一条重复任务）。
   - **零变动是合法且推荐的答案**：如果对照蓝图/需求后发现所有功能均已落地或已在待办列表中，必须输出 `"delete_ids": [], "update_tasks": [], "add_tasks": []`，**绝对不要为了显得“干了活”而编造凑数任务**！
   - **严禁生成无用/伪需求任务**：禁止擅自添加“代码重构/优化注释/补全文档/人工验收报告/二次全量回归检查/顺手美化样式”等用户与蓝图未明确要求的新任务。
   - 用户只要求删除任务 → 只填 `delete_ids`，`update_tasks` 和 `add_tasks` 必须为空数组 `[]`！
   - 用户只要求修改某些任务 → 只把被改任务放进 `update_tasks`，`delete_ids` 和 `add_tasks` 为 `[]`！
   - 用户要求拆分某大任务（如把 T17 拆小）→ 把原 ID 放进 `delete_ids`，拆出的小任务放进 `add_tasks`！
   - 用户要求新增某功能 → 只为该明确新功能填最小必要的 `add_tasks`，不影响现有未完成任务！
   - 用户要求「对照项目蓝图同步任务看板」→ 仅针对蓝图里**真正新增且尚未被任何已有任务覆盖的实质功能**新增任务；修改受蓝图改动直接影响的未完成任务；删除蓝图已移除的未完成任务；未受影响的保持不动！
3. 凡新增或修改的任务，必须满足：
   - 体量适中（1~2 个业务文件 + 对应测试，最多 1 个独立 `.vue` 面板，60 步内可闭环），且 `files` 必须是非空真实代码/测试文件路径；
   - `spec_excerpt` 写明真实文件路径与函数/组件名，严禁只写“复用 Txx”编号代指；
   - **严禁**拆入长时间真机 GPU 跑图/跑视频（>2 分钟）或纯人工看页面写 `端到端验收记录.md` 这类非代码自动化任务。"""

    code, out, err, _ = run_l2_cli(
        cfg, prompt, cwd=root, role="L2-plan", detail="L2 正在按需求智能判断增/删/改任务", expect_json="dict"
    )
    if code != 0 or not out:
        sys.exit(f"[L2] 智能规划任务失败：\n{err or out}")

    patch = extract_json(out, expect="dict")
    raw_del = patch.get("delete_ids") or []
    raw_upd = patch.get("update_tasks") or []
    raw_add = patch.get("add_tasks") or []
    summary = str(patch.get("summary") or "").strip()

    if not isinstance(raw_del, list):
        raw_del = []
    if not isinstance(raw_upd, list):
        raw_upd = []
    if not isinstance(raw_add, list):
        raw_add = []

    # 1. 代码级锁死 done 任务，绝不允许删改
    del_set: set[str] = set()
    for x in raw_del:
        tid = str(x or "").strip()
        if tid and tid not in done_ids:
            del_set.add(tid)

    upd_map: dict[str, dict[str, Any]] = {}
    for item in raw_upd:
        if not isinstance(item, dict):
            continue
        tid = str(item.get("id") or "").strip()
        if tid and tid not in done_ids and tid not in del_set:
            upd_map[tid] = item

    # 2. 代码级去重 & 反无用任务边界拦截（对比全部 done + 保留下来的 pending）
    surviving_pending = [t for t in pending_tasks if str(t.get("id") or "") not in del_set]
    raw_add_dicts = [x for x in raw_add if isinstance(x, dict) and x.get("title")]
    add_list, dropped_reasons = _filter_redundant_added_tasks(
        raw_add_dicts, done_tasks + surviving_pending, scope_goal=scope_goal
    )
    if dropped_reasons:
        print("  🛡️ [任务新增边界门禁] 已自动拦截以下重复/无用任务：", flush=True)
        for r in dropped_reasons:
            print(f"    - {r}", flush=True)

    # 3. 仅对通过边界过滤后的真正新增任务做体量硬门禁检测
    if add_list:
        oversized = _find_oversized_tasks(root, add_list)
        if oversized:
            print(
                "  ⚠️ [新增任务体量硬门禁] 检测到新增任务体量偏大，自动请 L2 拆细：\n" + "\n".join(oversized),
                flush=True,
            )
            split_prompt = (
                "以下仅是你刚**新增**的任务（不包含已有任务），其中部分体量过大，请只把超大任务拆细为 1~2 个业务文件+测试的小任务，严禁夹带重复或无用任务，输出修正后的新增任务 JSON 数组：\n"
                + "\n".join(oversized)
                + "\n\n"
                + json.dumps(add_list, ensure_ascii=False, indent=2)
            )
            scode, sout, _, _ = run_l2_cli(
                cfg, split_prompt, cwd=root, role="L2-plan-split", detail="新增任务体量偏大，自动二次拆分", expect_json="list"
            )
            if scode == 0 and sout:
                try:
                    add2 = extract_json(sout, expect="list")
                    if isinstance(add2, list) and len(add2) >= len(add_list):
                        add_list, dropped2 = _filter_redundant_added_tasks(
                            [x for x in add2 if isinstance(x, dict) and x.get("title")],
                            done_tasks + surviving_pending,
                            scope_goal=scope_goal,
                        )
                        for r in dropped2:
                            print(f"    - [二次拆分过滤] {r}", flush=True)
                except ValueError:
                    pass

    # 若没有任何实质增删改，直接跳过归档与重写，避免产生空快照
    actual_del_hits = [t for t in pending_tasks if str(t.get("id") or "") in del_set]
    actual_upd_hits = [t for t in pending_tasks if str(t.get("id") or "") in upd_map]
    if not actual_del_hits and not actual_upd_hits and not add_list:
        print(
            f"[L2 智能规划完成] 现有任务已覆盖需求与蓝图，无需增删改任务（0 变动 | 已完成 {len(done_tasks)} / 待办 {len(pending_tasks)}）",
            flush=True,
        )
        if summary:
            print(f"  说明：{summary}", flush=True)
        return

    # 4. 自动归档备份原 tasks.json
    arch_dir = paths["dir"] / "archive" / datetime.now().strftime("%Y%m%d-%H%M%S")
    arch_dir.mkdir(parents=True, exist_ok=True)
    shutil.copy2(paths["tasks"], arch_dir / "tasks.json")
    print(f"[归档备份] 智能规划前已自动备份原 tasks.json 至 {arch_dir.relative_to(root)}/", flush=True)

    # 4. 确定性应用补丁
    deleted_actual: list[str] = []
    updated_actual: list[str] = []
    kept_pending: list[dict[str, Any]] = []
    used_ids: set[str] = set(done_ids)

    for t in pending_tasks:
        tid = str(t.get("id") or "")
        if tid in del_set:
            deleted_actual.append(tid)
            clear_checkpoint(root, only_task=tid)
            continue
        if tid in upd_map:
            merged_t = dict(t)
            for k, v in upd_map[tid].items():
                if k != "id" and v is not None:
                    merged_t[k] = v
            kept_pending.append(_normalize_planned_task(merged_t, tid, cfg, reset_state=True))
            updated_actual.append(tid)
        else:
            kept_pending.append(t)
        used_ids.add(tid)

    added_actual: list[str] = []
    cur_idx = next_index
    for item in add_list:
        tid = str(item.get("id") or f"T{cur_idx}").strip()
        while not tid or tid in used_ids:
            cur_idx += 1
            tid = f"T{cur_idx}"
        used_ids.add(tid)
        cur_idx += 1
        kept_pending.append(_normalize_planned_task(item, tid, cfg, reset_state=True))
        added_actual.append(tid)

    # 清理所有指向已删任务的 depends_on
    valid_ids = used_ids
    for t in kept_pending:
        if isinstance(t.get("depends_on"), list):
            t["depends_on"] = [d for d in t["depends_on"] if str(d) in valid_ids and str(d) not in del_set]

    final_tasks = done_tasks + kept_pending
    paths["tasks"].write_text(json.dumps(final_tasks, ensure_ascii=False, indent=2), encoding="utf-8")
    print(
        f"[L2 智能规划完成] 删除 {len(deleted_actual)} 个{f'({deleted_actual})' if deleted_actual else ''}"
        f" | 修改 {len(updated_actual)} 个{f'({updated_actual})' if updated_actual else ''}"
        f" | 新增 {len(added_actual)} 个{f'({added_actual})' if added_actual else ''}"
        f" | 已完成锁定 {len(done_tasks)} 个（总计 {len(final_tasks)} 个）"
    )
    if summary:
        print(f"  说明：{summary}")


def l2_plan(root: Path, scope_goal: str, append: bool = False, replan: bool = False, fresh: bool = False) -> None:
    cfg = preflight_check_models(root, ensure_initialized(root), ["l2"])
    paths = ai_paths(root)
    if not paths["spec"].exists():
        sys.exit(f"缺少 {paths['spec']}，请先运行 `spec \"项目目标\"`。")

    print("\n>>> [L2 智能规划] 正在启动 L2 规划智能体，读取项目蓝图与现有任务...", flush=True)
    update_live_state(
        root,
        status="running",
        task_id="L2-plan",
        task_title="L2 按蓝图智能规划任务",
        stage="l2_review",
        role="L2-plan",
        detail="正在对照蓝图分析并同步任务看板...",
        parallel_workers=[],
        started_at=time.time(),
        last_activity_at=time.time(),
    )
    try:
        _l2_plan_impl(root, cfg, scope_goal, append=append, replan=replan, fresh=fresh)
    finally:
        clear_live_state(root)


def _l2_plan_impl(
    root: Path,
    cfg: dict[str, Any],
    scope_goal: str,
    append: bool = False,
    replan: bool = False,
    fresh: bool = False,
) -> None:
    paths = ai_paths(root)
    spec = paths["spec"].read_text(encoding="utf-8")
    repo_map = build_repo_map(root, cfg.get("ignore_dirs", []))
    memory = load_memory(root, max_chars=1500)

    existing_tasks: list[dict[str, Any]] = []
    if paths["tasks"].exists():
        try:
            existing_tasks = json.loads(paths["tasks"].read_text(encoding="utf-8"))
        except Exception:
            existing_tasks = []

    # 只要项目已有任务且非显式 --fresh 清空重拆，统一走「L2 智能增量规划（自主判断增/删/改）」
    if existing_tasks and not fresh:
        _l2_smart_patch_plan(root, cfg, scope_goal, existing_tasks, spec, repo_map, memory)
        return

    done_tasks: list[dict[str, Any]] = []
    pending_tasks: list[dict[str, Any]] = []
    next_index = 1
    existing_block = ""
    if False:  # 保留变量兼容下方全新拆解流程
        pass

    if replan:
        prompt = f"""你是项目任务列表编辑管理员（L2 重组模式，**严禁擅自扩写或捏造新任务**）。
你的唯一职责是严格按照用户的修改指令，对「待处理的未完成任务列表」执行最小必要编辑（删除、改写、拆分指定任务或修复依赖）。

{existing_block}
用户的明确修改指令：{scope_goal}

必须严格遵守以下铁律：
1. **只输出修改后的未完成任务合法 JSON 数组**（不要额外解释、不要输出已完成的锁定任务）；如果所有未完成任务都被删除，直接输出 `[]`。
2. **严禁擅自新增用户未要求的新任务！**
   - 如果用户只要求删除某些任务：仅从数组中移除这些任务，并同步把其他任务 `depends_on` 中对被删 ID 的引用清理掉，其余未被点名的未完成任务必须原样保留（ID、标题、内容不变）。
   - 如果用户要求修改或拆分某些任务：仅修改/拆分对应任务，严禁凭空从蓝图里再造一批额外的新任务。
   - 只有当用户指令中明确要求“新增/补充某功能任务”时，才允许新增任务（编号从 `T{next_index}` 起）。
3. 若修改或新建了任务，确保 `spec_excerpt` 写明真实文件路径与函数/组件名（严禁只写“复用 Txx”编号代指），且严禁把长时间真机 GPU 跑图或纯人工看页面写验收文档塞进自动任务表。

字段格式参考（保留现有任务字段结构即可）：
[{{"id":"T{next_index}","title":"任务标题","criteria":"验收标准","files":["允许修改的文件"],"context_files":["只读参考文件"],"spec_excerpt":"接口契约与设计","implementation_steps":["1. ..."],"verify_cmd":"测试命令","depends_on":[],"skip_review":false,"status":"todo","retries":0}}]"""
    else:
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
2. **不设固定任务数量限制，严格遵守「最小必要」与「反重复/反凑数」边界**：
   - 蓝图有多大、真正需要落地的功能模块有多少，就自然拆出多少个合适粒度的任务（**不再受 2~4 / 5~10 / 10~18 等人为区间限制**）；
   - **宁缺毋滥，严禁重复或无用任务**：每个任务都必须对应蓝图中明确要求、且尚未在仓库实现的新功能或实质改造；严禁为同一功能拆出重叠任务，严禁添加“例行重构/整理文档/补充注释/二次检查/人工验收报告”等凑数任务；
   - **禁止拆得过碎**（不要把“改一行文案/加一个字段”拆成独立微任务），也禁止把多个互不相关的巨型模块硬塞进一个任务。
   - **禁止把多个独立交互面/面板塞进同一个任务**（例如禁止同时修改 `voiceMix.js` + `ShotReworkDrawer.vue` + `EpisodeDeliveryPanel.vue`）；如果多个组件都要用到同一校验/归一化逻辑，必须先拆成一个独立纯函数任务，再由各自组件任务复用。
   - 每个任务应是一个完整可验收的功能切片，`files` 通常控制在 **1~2 个紧密关联业务文件 + 1 个对应测试文件**（最多不超过 3 个业务文件），方便引擎自动开启双 L3 并行并一次性通过审查。
3. **每个任务必须提供详尽的开发说明书，让 L3 拿到就能直接写对**：
   - `criteria`：明确写出**最终交付效果、正常路径、边界/异常情况表现与用户体验预期**，方便后续验收；
   - `spec_excerpt`：**详细写清本任务的技术设计与契约**（建议 300~800 字，不再限制 250 字）：包含涉及的模块/类名/函数名/组件名、API 路径与请求/响应字段名、关键状态流转与异常处理规则；**严禁只写“复用 Txx 已实现的 xxx”这类任务编号代指**，必须直接写明实际文件路径、函数名/事件名或组件名，避免 L3 跑去 `git log` 考古耗尽步数；
   - `implementation_steps`：按顺序列出 **3~6 条具体可执行的开发步骤**（精确到哪个文件做什么改动、补什么测试），让 L3 无需反复猜测或盲翻仓库。
4. 每个任务必须指定精确的 `files`（允许修改或新建的文件/glob），以及 `context_files`（只需阅读的参考文件）。
5. 若任务有先后依赖，填 `depends_on`（如 `["T1"]`）。
6. **严禁把「长时间真机重服务跑图/跑视频」或「纯人工肉眼看页面写验收文档」拆进自动编码任务清单**：
   - 严禁拆出依赖真实 GPU/ComfyUI 长时间推理（>2 分钟）、真实外部付费 API 生成、或要求无浏览器 CLI 人工查看网页效果并撰写 `端到端验收记录.md` 这类**不改业务代码只写人工验收报告**的任务；
   - 所有自动闭环任务都必须是**确定性可自动验证的代码/测试交付**（使用本地快速单测、Stub/Fake Provider 集成测试、或 Playwright 自动化巡检），真实 GPU 出片和主观视觉/听感体验留给人类最后验收。

字段格式严格如下：
[{{"id":"T{next_index}","title":"任务标题","criteria":"明确交付效果、正常/异常表现与验收标准","files":["允许修改的文件"],"context_files":["只读参考文件"],"spec_excerpt":"详尽的接口契约、函数/组件名、数据结构与边界约束","implementation_steps":["1. 在某文件实现某函数/接口...","2. 在某组件联动状态与异常提示...","3. 在某测试文件补充正常与异常单测..."],"verify_cmd":"测试命令","depends_on":[],"skip_review":false,"status":"todo","retries":0}}]"""

    code, out, err, _ = run_l2_cli(
        cfg, prompt, cwd=root, role="L2-plan", detail="正在重组未完成任务清单" if replan else "正在拆解可执行任务清单", expect_json="list"
    )
    if code != 0 or not out:
        sys.exit(f"[L2/L1] 拆解任务失败：\n{err or out}")

    tasks = extract_json(out, expect="list")
    # 无论首次拆解还是重拆，均过一遍代码级去重 & 反无用任务边界门禁
    tasks, dropped_fresh = _filter_redundant_added_tasks(
        [x for x in (tasks or []) if isinstance(x, dict)],
        done_tasks if replan else [],
        scope_goal=scope_goal,
    )
    if dropped_fresh:
        print("  🛡️ [任务新增边界门禁] 已自动拦截以下重复/无用任务：", flush=True)
        for r in dropped_fresh:
            print(f"    - {r}", flush=True)
    # 仅删除/精简任务的 replan 不触发自动二次拆分，防止被拆出一堆多余任务
    is_pure_delete_replan = bool(
        replan
        and any(k in (scope_goal or "") for k in ("删除", "移除", "去掉", "删掉", "delete", "remove"))
        and not any(k in (scope_goal or "") for k in ("拆分", "拆细", "新增", "补充", "split", "add"))
    )
    oversized = [] if (not tasks or is_pure_delete_replan) else _find_oversized_tasks(root, tasks)
    if oversized:
        print(
            "  ⚠️ [拆任务体量硬门禁] 检测到超大任务，正在自动要求 L2 二次拆分：\n" + "\n".join(oversized),
            flush=True,
        )
        split_prompt = (
            "以下是你刚拆解的任务清单，但其中部分任务体量过大（多个独立面板或业务文件/行数超标），极易导致多轮返工与熔断：\n"
            + "\n".join(oversized)
            + "\n\n请保留合理的小任务，只把上述超大任务**拆成粒度更小的独立子任务**（每个任务 1~2 个业务文件、最多 1 个独立 `.vue` 面板，对应测试文件同任务配对；共用校验/纯函数先独立成前置任务并用 `depends_on` 串联）。\n"
            "只输出修正后的完整合法 JSON 数组，不要额外解释：\n"
            + json.dumps(tasks, ensure_ascii=False, indent=2)
        )
        scode, sout, _, _ = run_l2_cli(
            cfg, split_prompt, cwd=root, role="L2-plan-split", detail="检测到超大任务，自动二次拆分", expect_json="list"
        )
        if scode == 0 and sout:
            try:
                tasks2 = extract_json(sout, expect="list")
                if isinstance(tasks2, list) and len(tasks2) >= len(tasks):
                    tasks = tasks2
                    still_big = _find_oversized_tasks(root, tasks)
                    if still_big:
                        print("  ⚠️ [体量提醒] 二次拆分后仍有较大任务，建议人工微调：\n" + "\n".join(still_big), flush=True)
                    else:
                        print(f"  ✓ [二次拆分完成] 全部 {len(tasks)} 个任务体量均已达标！", flush=True)
            except ValueError:
                pass
    used_ids = {t["id"] for t in (done_tasks if replan else existing_tasks)}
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
                "status": "todo" if replan else t.get("status", "todo"),
                "retries": 0 if replan else int(t.get("retries", 0)),
                "attempt_history": [] if replan else t.get("attempt_history", []),
            }
        )
    if replan and paths["tasks"].exists():
        arch_dir = paths["dir"] / "archive" / datetime.now().strftime("%Y%m%d-%H%M%S")
        arch_dir.mkdir(parents=True, exist_ok=True)
        shutil.copy2(paths["tasks"], arch_dir / "tasks.json")
        print(f"[归档备份] 重组未完成任务前，已备份原 tasks.json 至 {arch_dir.relative_to(root)}/", flush=True)
        merged = done_tasks + normalized
        paths["tasks"].write_text(json.dumps(merged, ensure_ascii=False, indent=2), encoding="utf-8")
        print(f"[L2] 已锁定 {len(done_tasks)} 个已完成任务不动，并重写/拆细为 {len(normalized)} 个未完成任务（总计 {len(merged)} 个）到 {paths['tasks']}。")
        return
    if not append and paths["tasks"].exists():
        try:
            old_tasks = json.loads(paths["tasks"].read_text(encoding="utf-8"))
        except Exception:
            old_tasks = []
        if old_tasks:
            arch_dir = paths["dir"] / "archive" / datetime.now().strftime("%Y%m%d-%H%M%S")
            arch_dir.mkdir(parents=True, exist_ok=True)
            shutil.copy2(paths["tasks"], arch_dir / "tasks.json")
            if paths["tasks_dir"].exists():
                arch_tasks_dir = arch_dir / "tasks"
                arch_tasks_dir.mkdir(parents=True, exist_ok=True)
                for sub in list(paths["tasks_dir"].iterdir()):
                    if sub.is_dir():
                        shutil.move(str(sub), str(arch_tasks_dir / sub.name))
            print(f"[归档] 非追加重拆：已将旧任务清单与日志自动归档至 {arch_dir.relative_to(root)}/", flush=True)

    merged = existing_tasks + normalized if append else normalized
    paths["tasks"].write_text(json.dumps(merged, ensure_ascii=False, indent=2), encoding="utf-8")
    action_label = f"已追加 {len(normalized)} 个任务（总计 {len(merged)} 个）" if append else f"已生成 {len(normalized)} 个任务"
    print(f"[L2] {action_label}到 {paths['tasks']}，请核对后执行 `exec`。")

    # 非追加（全新拆解任务）时，自动创建并切换到独立功能分支，绝不污染 main/master！
    if not append:
        new_br = make_feature_branch_name(scope_goal)
        ok_br, br_name, br_msg = github_create_branch(root, new_br, cfg)
        if ok_br:
            print(f"[Git 分支] 新任务拆解已自动创建并切换到功能分支：`{br_name}`（保护 main/master）", flush=True)
        else:
            print(f"[Git 分支提示] 未能自动切换新分支（{br_msg}），执行 `exec` 时将再次自动隔离分支。", flush=True)


def _extract_plan_notes(stdout: str, max_chars: int = 500) -> str:
    """从 L3 输出中提取最后几条 Plan 摘要，避免步数耗尽后下一轮从零重新调研"""
    matches = re.findall(r"\[Plan step \d+\][^\n]*\n[^\n]+", stdout)
    if not matches:
        return ""
    notes = "\n".join(matches[-3:]).strip()
    return notes[-max_chars:]


_L3_LAST_RUN: dict[str, list[dict[str, Any]]] = {}
_L3_LAST_RUN_LOCK = threading.Lock()

_CTX_OVERFLOW_PATTERNS = (
    "context length", "context_length_exceeded", "maximum context", "too many tokens",
    "prompt is too long", "exceeds the context", "input is too long", "上下文超长", "超出上下文",
)
_CLI_ERROR_PATTERNS = (
    "traceback", "unauthorized", "401", "403", "429", "rate limit", "api error", "apierror",
    "connection", "timed out", "model not found", "not found", "invalid api key", "failed to",
)


def _record_l3_run(task_id: str, tag: str, code: int, out: str, err: str, dur: float) -> None:
    """记录最近一次 L3 调用的退出码/耗时/输出尾部，供「零改动」门禁诊断真实原因（不再把 CLI 故障当成“模型没改代码”重复空转）。"""
    with _L3_LAST_RUN_LOCK:
        bucket = _L3_LAST_RUN.setdefault(task_id, [])
        bucket.append({
            "tag": tag, "code": code, "dur": round(dur, 1),
            "out_chars": len(out or ""), "tail": trim_failure_log(out or "", err or "", 700),
            "raw": ((err or "") + "\n" + (out or "")).lower(),
        })
        del bucket[:-4]


def reset_l3_runs(task_id: str) -> None:
    with _L3_LAST_RUN_LOCK:
        _L3_LAST_RUN[task_id] = []


def last_l3_run_tag(task_id: str) -> str:
    with _L3_LAST_RUN_LOCK:
        runs = _L3_LAST_RUN.get(task_id) or []
        return str(runs[-1].get("tag") or "") if runs else ""


def diagnose_l3_silence(task_id: str) -> tuple[str, str]:
    """L3 跑完却零改动时诊断根因。返回 (kind, detail)：
    ctx_overflow=上下文超限（任务太大，必须拆分）；cli_error=CLI/API 异常退出；silent_exit=几秒内无输出即退出；no_edit=正常运行但没动手（只读/只聊天）。"""
    with _L3_LAST_RUN_LOCK:
        runs = list(_L3_LAST_RUN.get(task_id, []))
    if not runs:
        return "no_edit", "（未捕获到 L3 运行记录）"
    lines = [f"- [{r['tag']}] 退出码={r['code']} | 耗时={r['dur']}s | 输出={r['out_chars']} 字符\n  {r['tail'][-500:]}" for r in runs]
    detail = "L3 运行诊断：\n" + "\n".join(lines)
    raw_all = "\n".join(r["raw"] for r in runs)
    if any(p in raw_all for p in _CTX_OVERFLOW_PATTERNS):
        return "ctx_overflow", detail
    if any(r["code"] == 125 for r in runs) or any("max steps reached" in (r["tail"] or "").lower() for r in runs):
        return "max_steps_read_loop", "L3 将全部步数耗在只读搜索/排查（未动刀改代码）后触发截停或撞上步数上限。\n" + detail
    if any(r["code"] not in (0, 125) for r in runs) or (any(p in raw_all for p in _CLI_ERROR_PATTERNS) and all(r["out_chars"] < 400 for r in runs)):
        return "cli_error", detail
    if all(r["dur"] < 20 and r["out_chars"] < 200 for r in runs):
        return "silent_exit", detail
    return "no_edit", detail


def big_file_hint(root: Path, task: dict[str, Any], threshold: int = 1500) -> str:
    total = 0
    big: list[str] = []
    for f in task.get("files", []):
        p = root / _norm_rel(str(f))
        if p.is_file():
            try:
                n = sum(1 for _ in p.open("r", encoding="utf-8", errors="replace"))
            except Exception:
                continue
            total += n
            if n >= 800:
                big.append(f"{f}({n} 行)")
    if total < threshold and not big:
        return ""
    return (
        "\n[巨型文件提示] 涉及大文件：" + "、".join(big or [f"合计 {total} 行"]) + "。"
        "用 1~2 条合并的 `grep -n` / `sed -n`（单次可读 300~400 行）定位目标区域后立刻动手修改，严禁几十步碎片化小切片反复读取；改完先单跑相关测试文件，最后只跑 1 次完整验收命令。\n"
    )


def l3_parallel_enabled(cfg: dict[str, Any], override: Optional[bool] = None) -> bool:
    """本地起步永远串行；混合/全云端默认并行，可用旧 CLI 参数临时关闭。"""
    if cfg.get("l3_mode") == "local":
        return False
    return bool(cfg.get("parallel_l3_split", False)) if override is None else bool(override)


def _project_declares_dependency(root: Path, name: str) -> bool:
    """检查项目声明/测试配置是否声明了给定依赖；没有任何声明文件时保守视为未缺失（不臆断）。"""
    declared_files: list[Path] = []
    for pattern in ("requirements*.txt", "pyproject.toml", "setup.py", "setup.cfg", "tox.ini", "Pipfile"):
        declared_files.extend(root.glob(pattern))
    if not declared_files:
        return True
    for f in declared_files:
        try:
            if name in f.read_text(encoding="utf-8", errors="replace"):
                return True
        except Exception:
            continue
    return False


def preflight_task_feasibility(root: Path, task: dict[str, Any], cfg: Optional[dict[str, Any]] = None) -> list[dict[str, str]]:
    """L3 编码前的低成本确定性可执行性检查（0 Token，不用 AI 通读仓库）。
    只有发现潜在问题才交给协调员；正常任务不得增加任何 Kimi 调用。"""
    findings: list[dict[str, str]] = []
    criteria = str(task.get("criteria") or "")
    verify_cmd = str(task.get("verify_cmd") or (cfg or {}).get("verify_cmd") or "").strip()
    files = [str(f) for f in (task.get("files") or [])]

    # 1. verify_cmd 为空或明显引用了不存在的测试文件
    if not verify_cmd:
        findings.append({"code": "missing_verify_cmd", "detail": "任务未配置 verify_cmd，L3 无法自测闭环"})
    else:
        cur_cwd = root
        allowed_norm = {_norm_rel(f) for f in files}
        for seg in re.split(r"(?:&&|\|\||;)", verify_cmd):
            seg_s = seg.strip().lstrip("(").rstrip(")").strip()
            cd_m = re.match(r"^cd\s+([^\s]+)$", seg_s)
            if cd_m:
                cd_target = cd_m.group(1).strip("\"'")
                cand_dir = (cur_cwd / cd_target).resolve()
                if cand_dir.is_dir():
                    cur_cwd = cand_dir
                continue
            for token in re.split(r"\s+", seg_s):
                tok = token.strip().strip("\"'()")
                if not tok or tok.startswith("-") or "*" in tok:
                    continue
                if re.search(r"\.(py|js|mjs|cjs|ts|tsx|jsx|vue)$", tok):
                    p_cwd = cur_cwd / tok
                    p_root = root / tok
                    if p_cwd.is_file() or p_root.is_file():
                        continue
                    # 若该测试文件已在白名单 files 中，说明它本就是待新建的目标测试文件，不应误报
                    try:
                        rel_from_root = _norm_rel(str(p_cwd.resolve().relative_to(root.resolve())))
                    except Exception:
                        rel_from_root = _norm_rel(tok)
                    if rel_from_root in allowed_norm or _norm_rel(tok) in allowed_norm:
                        continue
                    findings.append({"code": "missing_test_file", "detail": f"verify_cmd 引用的测试文件 `{tok}` 在仓库中不存在"})

    # 2. 验收口径要求 Vue 真渲染/DOM 挂载，但命令只有 node --test（无 jsdom/@vue/test-utils）
    vue_render_required = any(k in criteria for k in ("@vue/test-utils", "真渲染", "挂载", "mount", "DOM", "dom"))
    if vue_render_required and re.search(r"(?:^|[;&|]\s*)node\s+--test(?:\s|$)", verify_cmd):
        findings.append({
            "code": "test_caliber_conflict",
            "detail": "验收要求 Vue 真渲染/DOM 挂载（@vue/test-utils），但 verify_cmd 只有 node --test，测试口径冲突",
        })

    # 3. 验收涉及父组件接线/跳转/事件监听，但任务 files 只允许子组件级文件
    wiring_keywords = ("父组件", "路由跳转", "跳转", "事件监听")
    if any(k in criteria for k in wiring_keywords) and files:
        concrete = [f for f in files if "*" not in f and "?" not in f]
        if concrete and all(re.search(r"(child|item|panel|row|list)", Path(f).name, re.I) and "parent" not in Path(f).name.lower() for f in concrete):
            findings.append({
                "code": "potential_scope_conflict",
                "detail": "验收涉及父组件接线/跳转/事件监听，但任务 files 只允许子组件级文件，存在潜在范围冲突",
            })

    # 4. 任务引用的文件路径明显错误（非法路径，或路径不存在且全仓库无同名文件——疑似笔误）
    for f in files:
        if "*" in f or "?" in f:
            continue
        p = Path(f)
        if p.is_absolute() or ".." in p.parts or not f.strip():
            findings.append({"code": "illegal_task_path", "detail": f"任务 files 含非法路径 `{f}`"})
        elif not (root / f).is_file():
            # 允许新建文件；仅当同名文件已存在于其他路径时，才疑似路径笔误。
            try:
                same_name = next(root.glob(f"**/{p.name}"), None)
            except Exception:
                same_name = None
            if same_name is not None:
                findings.append({
                    "code": "missing_task_file",
                    "detail": f"任务文件 `{f}` 不存在，但仓库中存在同名文件 `{same_name.relative_to(root).as_posix()}`（疑似路径笔误）",
                })

    # 5. 一个任务包含过多互不相关的验收面（仅在条款非常多时出现明确证据才建议拆分，不凭文件数量机械拦截）
    clauses = [s.strip() for s in re.split(r"[；;。\n]", criteria) if s.strip()]
    if len(clauses) >= 10:
        findings.append({
            "code": "too_many_acceptance_faces",
            "detail": f"验收条款多达 {len(clauses)} 条，疑似包含多个互不相关的验收面，建议确认是否需要拆分任务",
        })

    # 6. 明确缺失的测试依赖（先检查项目声明和测试配置，再下结论；不把普通导入错误当环境问题）
    if "pytest" in verify_cmd and not _project_declares_dependency(root, "pytest"):
        findings.append({
            "code": "missing_test_dependency",
            "detail": "verify_cmd 使用 pytest，但项目依赖声明/测试配置（requirements*.txt、pyproject.toml 等）中未找到 pytest",
        })

    return findings


def classify_failure(feedback: str) -> str:
    """区分环境/编排阻塞、确定性报错和跨文件设计问题，避免只按次数浪费模型调用。"""
    text = (feedback or "").lower()
    if any(p in text for p in (
        "econnrefused", "eaddrinuse", "invalid api key", "unauthorized",
        "rate limit", "connection timed out", "network unreachable",
    )) or ("enotfound" in text and "modulenotfound" not in text):
        return "infrastructure"
    if any(p in text for p in (
        "modulenotfounderror", "no module named", "cannot find package",
        "command not found", "missing script:",
    )) or ("cannot find module" in text and not re.search(r"cannot find module ['\"]\.?\.?/", text)):
        return "environment"
    scope_conflict = (
        ("白名单" in text and any(p in text for p in ("不允许", "越界", "无法修改", "需要修改", "父组件", "父级", "范围外", "作用域外")))
        or ("node --test" in text and any(p in text for p in ("@vue/test-utils", "真渲染", "dom")))
        or ("验收" in text and any(p in text for p in ("矛盾", "互斥", "工具链不支持", "环境不支持")))
    )
    if scope_conflict:
        return "orchestration"
    if any(p in text for p in (
        "父组件", "父级", "跨文件", "接口契约", "契约不一致", "事件未接线", "未接线",
        "架构", "调用方", "vnode", "emit", "依赖方向",
    )):
        return "architecture"
    if any(p in text for p in (
        "静态检查 `", "验证命令 `", "assertionerror", "assert expected", "syntaxerror",
        "typeerror", "referenceerror", "expected:", "received:", "test failed",
    )):
        return "deterministic"
    return "general"


# 审查阶段输出的是自然语言结论（可能含「白名单」「契约」「父组件」等普通措辞），
# 绝不因关键词触发环境/编排停机，一律作为普通代码缺陷交回 L3 修复。
_NO_STOP_REVIEW_STAGES = ("r_review", "l2_review", "kimi_review")
# 只有 lint/verify 的原始命令输出才允许识别高置信度环境/编排/基础设施错误。
_RAW_CMD_OUTPUT_STAGES = ("lint", "verify")


def workflow_stop_reason(stage_name: str, full_fb: str) -> Optional[str]:
    """审查（r_review/l2_review/kimi_review）的自然语言结果默认返回 None，让错误继续进入 L3 修复流程；
    仅 lint/verify 的原始命令输出可识别高置信度环境错误并返回可执行的人工处理原因。"""
    if stage_name in _NO_STOP_REVIEW_STAGES:
        return None
    if stage_name not in _RAW_CMD_OUTPUT_STAGES:
        return None
    category = classify_failure(full_fb)
    if category == "infrastructure":
        return f"【基础设施错误，停止无效重试】{stage_name} 检测到网络、端口或认证问题。请先恢复环境，再从断点继续：\n{full_fb}"
    if category == "environment":
        return f"【测试/依赖环境不完整，停止无效重试】请先安装缺失依赖或修正验收命令，不应让 L3 反复改写业务代码：\n{full_fb}"
    if category == "orchestration":
        return f"【任务编排冲突，停止无效重试】验收要求、文件白名单或测试环境互相矛盾。请先扩大白名单、调整验收口径或拆分任务：\n{full_fb}"
    return None


# ━━━ 环境／编排协调员（Coordinator）━━━
# 复用独立 Kimi 会话（final_review_cmd），不调用 L1；只诊断与调整任务编排，绝不修改业务代码。
COORDINATOR_KINDS = ("code", "environment", "task_conflict", "test_conflict", "too_large", "uncertain")
COORDINATOR_ACTIONS = ("retry_l3", "update_task", "retry_gate", "human_needed")
COORDINATOR_RESUME_STAGES = ("gates", "r_review", "l2_review")
# 协调员补丁只允许调整任务编排字段，绝不能包含业务源码、状态字段或审查开关。
COORDINATOR_PATCH_KEYS = ("criteria", "verify_cmd", "files")
COORDINATOR_FORBIDDEN_PATCH_KEYS = (
    "status", "retries", "skip_review", "done", "id", "title", "esc_stage",
    "last_feedback", "last_feedback_file", "attempt_history", "spec_excerpt",
    "implementation_steps", "context_files", "lint_cmd", "allow_empty_diff",
)


def validate_coordinator_patch(patch: Any, root: Path, task: dict[str, Any]) -> list[str]:
    """协调员 task_patch 白名单校验：只允许任务编排字段；拒绝源码、状态、审查开关与越界/非法路径。"""
    if patch in (None, {}):
        return []
    if not isinstance(patch, dict):
        return ["task_patch 必须是对象"]
    errors: list[str] = []
    for key in patch:
        if key in COORDINATOR_FORBIDDEN_PATCH_KEYS or key not in COORDINATOR_PATCH_KEYS:
            errors.append(f"task_patch 含非法字段 `{key}`（只能修改任务编排字段 {list(COORDINATOR_PATCH_KEYS)}）")
    if errors:
        return errors
    files_val = patch.get("files")
    if files_val is not None:
        if not isinstance(files_val, list) or not files_val or any(not isinstance(f, str) or not f.strip() for f in files_val):
            errors.append("task_patch.files 必须是非空字符串数组")
        else:
            for f in files_val:
                p = Path(f)
                if f.strip() in ("*", "") or p.is_absolute() or ".." in p.parts or f.startswith(("~", "/")):
                    errors.append(f"task_patch.files 含非法路径 `{f}`（禁止绝对路径与越界路径）")
                elif not (root / f).is_file():
                    errors.append(f"task_patch.files 引用不存在的文件 `{f}`")
    verify_val = patch.get("verify_cmd")
    if verify_val is not None and (
        not isinstance(verify_val, str) or not verify_val.strip() or len(verify_val) > 500 or "\n" in verify_val
    ):
        errors.append("task_patch.verify_cmd 必须是单行非空字符串（≤500 字符）")
    criteria_val = patch.get("criteria")
    if criteria_val is not None and (
        not isinstance(criteria_val, str) or not criteria_val.strip() or len(criteria_val) > 4000
    ):
        errors.append("task_patch.criteria 必须是非空字符串（≤4000 字符）")
    return errors


def parse_coordinator_output(raw_out: str, root: Path, task: dict[str, Any]) -> tuple[Optional[dict[str, Any]], str]:
    """严格校验协调员输出：非法 JSON、未知 kind/action、非法 task_patch 一律拒绝。返回 (decision, error)。"""
    try:
        res = extract_json(raw_out, expect="dict")
    except ValueError as exc:
        return None, f"协调员输出非法 JSON：{exc}"
    if not isinstance(res, dict):
        return None, "协调员输出不是 JSON 对象"
    kind = res.get("kind")
    if kind not in COORDINATOR_KINDS:
        return None, f"非法 kind：{kind!r}（只允许 {list(COORDINATOR_KINDS)}）"
    action = res.get("action")
    if action not in COORDINATOR_ACTIONS:
        return None, f"非法 action：{action!r}（只允许 {list(COORDINATOR_ACTIONS)}）"
    evidence = res.get("evidence") or []
    if not isinstance(evidence, list) or any(not isinstance(e, str) for e in evidence):
        return None, "evidence 必须是字符串数组"
    resume_stage = str(res.get("resume_stage") or "gates")
    if resume_stage not in COORDINATOR_RESUME_STAGES:
        return None, f"非法 resume_stage：{resume_stage!r}（只允许 {list(COORDINATOR_RESUME_STAGES)}）"
    patch_errors = validate_coordinator_patch(res.get("task_patch"), root, task)
    if patch_errors:
        return None, "；".join(patch_errors)
    decision: dict[str, Any] = {
        "kind": kind,
        "action": action,
        "summary": str(res.get("summary") or "").strip(),
        "evidence": [str(e)[:300] for e in evidence][:8],
        "task_patch": res.get("task_patch") or {},
        "resume_stage": resume_stage,
    }
    return decision, ""


def run_coordinator(root: Path, cfg: dict[str, Any], task: dict[str, Any], issue_text: str, detail: str = "") -> dict[str, Any]:
    """【环境／编排协调员】只在确定性检查发现异常时调用；复用独立 Kimi 会话（final_review_cmd），不调用 L1。
    只诊断与调整任务编排，绝不修改业务代码；调用失败/超时/非法 JSON 一律返回 human_needed，绝不擅自放行。"""
    model_feedback = feedback_for_model(root, task, issue_text)
    task_brief = {
        "id": task.get("id"),
        "title": task.get("title"),
        "criteria": task.get("criteria"),
        "files": task.get("files"),
        "verify_cmd": task.get("verify_cmd"),
        "lint_cmd": task.get("lint_cmd"),
    }
    prompt = f"""你是环境／编排协调员（Coordinator）。执行层在任务推进中遇到疑似环境/编排问题，请你只做**诊断和任务编排调整**，严禁编写或修改任何业务代码，严禁调用 L1。

[当前任务编排]
{json.dumps(task_brief, ensure_ascii=False, indent=1)}

[待诊断问题（完整日志已落盘，这里默认只有摘要与文件路径）]
{model_feedback}

[铁律]
1. 只允许调整任务编排字段：criteria（验收口径）、verify_cmd（验收命令）、files（允许修改的文件清单）；task_patch 中绝不允许出现任何业务源码。
2. 新增依赖、修改产品需求、删除验收要求、扩大大量业务文件权限时，必须 action="human_needed"。
3. 绝不允许为了让任务通过而删除断言、降低验收标准或跳过 R/Kimi 审查；绝不允许修改 status/retries/skip_review，也不允许把任务标记为 done。
4. 只有静态检查能证明某个已存在文件是任务必需的直接接线点时，才在 task_patch.files 中建议加入该文件。
5. 若判断其实是普通代码缺陷，kind="code" 且 action="retry_l3"、task_patch 为空。

只输出一个合法 JSON 对象（不要输出任何其他文字）：
{{"kind": "code|environment|task_conflict|test_conflict|too_large|uncertain",
  "action": "retry_l3|update_task|retry_gate|human_needed",
  "summary": "简短根因",
  "evidence": ["实际检查证据"],
  "task_patch": {{}},
  "resume_stage": "gates|r_review|l2_review"}}"""
    code, out, err = run_cli(
        cfg["final_review_cmd"], prompt, cwd=root, role="Coordinator",
        task_id=str(task.get("id") or "-"), detail=detail or "协调员诊断环境/编排问题",
    )
    if code != 0 or not out:
        return {
            "kind": "uncertain", "action": "human_needed", "task_patch": {},
            "summary": f"协调员调用失败（退出码 {code}）：{trim_failure_log(out, err, 300)}",
            "_error": "coordinator_call_failed",
        }
    decision, error = parse_coordinator_output(out, root, task)
    if decision is None:
        return {
            "kind": "uncertain", "action": "human_needed", "task_patch": {},
            "summary": f"协调员输出非法：{error}", "_error": "coordinator_invalid_output",
        }
    return decision


def apply_coordinator_decision(decision: dict[str, Any], task: dict[str, Any], root: Path) -> tuple[str, str]:
    """应用协调员决定，返回 (outcome, message)；outcome ∈ updated|retry_gate|retry_l3|code_defect|human_needed。"""
    action = decision.get("action")
    kind = decision.get("kind")
    summary = str(decision.get("summary") or "").strip()
    if decision.get("_error"):
        return "human_needed", f"【需人工介入】{summary}"
    if kind == "code":
        # 协调员判定为普通代码缺陷：回到正常 L3 修复流程（计入失败次数）。
        return "code_defect", summary or "协调员判定为普通代码缺陷"
    if action == "human_needed":
        return "human_needed", f"【需人工介入】{summary or '协调员无法自动安全修复，需要人工处理'}"
    if action == "retry_l3":
        return "retry_l3", summary or "协调员建议交回 L3 处理"
    if action == "retry_gate":
        return "retry_gate", str(decision.get("resume_stage") or "gates")
    if action == "update_task":
        patch = decision.get("task_patch") or {}
        if not isinstance(patch, dict) or not patch:
            return "human_needed", "【需人工介入】协调员要求 update_task 但未给出合法 task_patch"
        errors = validate_coordinator_patch(patch, root, task)
        if errors:
            return "human_needed", f"【需人工介入】协调员 task_patch 被拒绝：{'；'.join(errors)}"
        changed_keys = [key for key in COORDINATOR_PATCH_KEYS if key in patch]
        for key in changed_keys:
            task[key] = patch[key]
        return "updated", f"已按协调员安全修正任务编排字段 {changed_keys}：{summary}"
    return "human_needed", f"【需人工介入】未知协调员 action：{action!r}"


def is_syntax_or_export_error(feedback: str) -> bool:
    """识别低级语法/重复声明/缺少导出错误：这类错误本地小模型极易连续卡壳，首轮失败后应直接升云端一次修完。"""
    text = (feedback or "").lower()
    return any(p in text for p in (
        "syntaxerror",
        "indentationerror",
        "has already been declared",
        "duplicate declaration",
        "does not provide an export",
        "is not exported",
        "missing initializer",
        "unexpected token",
        "cannot redeclare",
    ))


def select_l3_cmd(
    cfg: dict[str, Any],
    task: dict[str, Any],
    feedback: Optional[str] = None,
    prefer_standard_l3: bool = False,
) -> tuple[list[str], str, bool]:
    """失败次数兜底，失败类型优先：语法/导出错与跨文件问题直升云端，普通测试断言先本地。
    当 prefer_standard_l3=True（如第 4~5 轮已有 L2 给出精准修复方案）时，直接使用常规云端 L3 执行方案，
    不再叠加升级到 L3-kimi，避免同一轮消耗双份昂贵模型费用。
    """
    mode = str(cfg.get("l3_mode") or "hybrid")
    failures = max(0, int(task.get("retries", 0)))
    if prefer_standard_l3:
        std_cmd = list(cfg.get("l3_deepseek_cmd") or cfg.get("l3_retry_cmd") or cfg.get("l3b_cmd") or cfg["l3_cmd"])
        return std_cmd, "L3-fix", True
    deepseek_threshold = {"local": 2, "hybrid": 1, "cloud": 0}.get(mode, 1)
    kimi_threshold = {"local": 4, "hybrid": 3, "cloud": 3}.get(mode, 3)
    category = classify_failure(feedback or "")
    if failures >= kimi_threshold:
        return list(cfg.get("l3_kimi_cmd") or DEFAULT_CONFIG["l3_kimi_cmd"]), "L3-kimi", True
    if mode == "cloud" and failures == 0:
        return list(cfg.get("l3_deepseek_cmd") or cfg["l3_cmd"]), "L3-code", False
    if category == "architecture" or (failures >= 1 and is_syntax_or_export_error(feedback or "")):
        selected = (list(cfg.get("l3_deepseek_cmd") or cfg.get("l3_retry_cmd") or DEFAULT_CONFIG["l3b_cmd"]), "L3-fix", True)
    elif category == "deterministic" and mode in ("local", "hybrid") and failures < 2:
        selected = (list(cfg.get("l3_local_cmd") or cfg.get("l3a_cmd") or cfg["l3_cmd"]), "L3-code", False)
    elif failures >= deepseek_threshold:
        selected = (list(cfg.get("l3_deepseek_cmd") or cfg.get("l3_retry_cmd") or DEFAULT_CONFIG["l3b_cmd"]), "L3-fix", True)
    else:
        selected = (list(cfg.get("l3_local_cmd") or cfg.get("l3a_cmd") or cfg["l3_cmd"]), "L3-code", False)

    history = task.get("attempt_history") or []
    repeated_same = len(history) >= 2 and history[-1].get("sig") and history[-1].get("sig") == history[-2].get("sig")
    if repeated_same and failures >= 3 and selected[1] == "L3-fix":
        return list(cfg.get("l3_kimi_cmd") or DEFAULT_CONFIG["l3_kimi_cmd"]), "L3-kimi", True
    return selected


def local_thinking_protocol(cmd_template: list[str]) -> str:
    """仅为本地小模型（Ollama）注入结构化五步思考协议；云端高阶模型（DeepSeek/Kimi）已有步数预算说明，不再重复灌水浪费 Token。"""
    joined = " ".join(str(x) for x in (cmd_template or [])).lower()
    if "11434" not in joined and "ollama" not in joined:
        return ""
    return (
        "\n[本地模型强制思考协议（严格按顺序执行，严禁跳步）]\n"
        "1. 精准定位：先用 `grep -n` 查目标函数/组件所在行号，只读前后 60 行，严禁通读整文件。\n"
        "2. 思考规划：动手前先梳理「根因/改动点 → 接口字段名/返回值 → 空值与异常分支 → 测试覆盖」。\n"
        "3. 最小精确改动：按白名单逐文件修改，严禁留死按钮、占位 TODO 或 `*.tmp.*` 临时脚本。\n"
        "4. 本地自测闭环：改完运行目标单测，报错直接定位修复，全绿后再结束。\n"
        "5. 规范输出：不要把工具调用 JSON（如 `{\"name\":...}`）当文本输出。\n"
    )


def _build_l3_self_test_instruction(task: dict[str, Any]) -> str:
    """区分目标单测与全量回归：全量 pytest 交由退出后 0 Token 的本地 verify 门禁执行，避免 L3 重复空等 ~55s。"""
    vcmd = str(task.get("verify_cmd") or "").strip()
    test_files = [str(f) for f in (task.get("files") or []) if is_test_file(str(f))]
    py_tests = [f for f in test_files if f.endswith(".py")]
    is_full_pytest = bool(
        "pytest" in vcmd
        and py_tests
        and not any(Path(f).name in vcmd for f in py_tests)
    )
    if is_full_pytest:
        short_paths = [re.sub(r"^backend/", "", f) for f in py_tests[:3]]
        return (
            f"自测只跑本任务目标单测（`{' '.join(short_paths)}` 加 `-vv --tb=short`）；"
            "**严禁在对话内跑全量 `pytest -q`**（你退出后本地门禁会自动跑全量回归，无需重复等 55 秒），目标单测全绿后立刻结束，无需再跑 `git status` / `py_compile`。"
        )
    return f"自测聚焦本任务目标用例，通过后跑 1 次 `{vcmd}` 全绿立刻结束，无需再跑 `git status` 或多余审查。"


def l3_code(
    root: Path,
    cfg: dict[str, Any],
    task: dict[str, Any],
    feedback: Optional[str],
    l2_plan: Optional[str] = None,
    prefer_standard_l3: bool = False,
) -> tuple[bool, str, str]:
    paths = ai_paths(root)
    existing_changed = get_changed_files(root)
    is_incremental_fix = bool((feedback or l2_plan) and existing_changed)
    spec_text = paths["spec"].read_text(encoding="utf-8") if paths["spec"].exists() else ""
    hard_rules = extract_hard_rules(
        spec_text,
        min(900, int(cfg.get("spec_hard_rules_max_chars", 900))) // (3 if is_incremental_fix else 1),
    )
    memory = load_memory(root, max_chars=min(900, int(cfg.get("memory_max_chars", 900))) // (2 if is_incremental_fix else 1), task=task)
    memory_block = f"[项目避坑铁律]\n{memory}\n" if memory else ""
    skill_rules = load_role_playbooks("l3", task=task, stacks=cfg.get("stacks", []), is_retry=bool(feedback), max_chars=350 if is_incremental_fix else 800)
    skill_block = f"[本任务专项技能规范]\n{skill_rules}\n" if skill_rules else ""
    ledger = format_attempt_ledger(task.get("attempt_history", []), exclude_latest=bool(feedback))
    model_feedback = feedback_for_model(root, task, feedback) if feedback else ""
    base_max_steps = int(cfg.get("l3_max_steps", 60))
    if is_incremental_fix:
        max_steps = min(base_max_steps, max(12, int(cfg.get("l3_retry_max_steps", 25))))
        edit_deadline = min(8, max(4, max_steps // 4))
        read_budget = max(3, edit_deadline - 1)
    else:
        max_steps = base_max_steps
        edit_deadline = min(20, max(8, max_steps // 4))
        read_budget = max(5, edit_deadline - 2)

    impl_steps = [] if is_incremental_fix else (task.get("implementation_steps") or [])
    impl_steps_block = ""
    if impl_steps:
        impl_steps_block = "- 推荐实现步骤：\n" + "\n".join(f"  {s}" for s in impl_steps) + "\n"

    self_test_rule = _build_l3_self_test_instruction(task)
    big_files_note = big_file_hint(root, task, int(cfg.get("big_file_lines", 1500)))
    big_inline = ""
    if big_files_note:
        big_m = re.search(r"涉及大文件：([^。]+)", big_files_note)
        if big_m:
            big_inline = f"（含大文件：{big_m.group(1)}）"

    l3_exec_cmd, l3_role_label, is_cloud_retry = select_l3_cmd(
        cfg, task, feedback, prefer_standard_l3=prefer_standard_l3
    )

    if is_incremental_fix:
        _, diff_stat, _ = sh(["git", "diff", "--stat"], cwd=root)
        changed_preview = ", ".join(rel for _, rel in existing_changed[:8])
        # 返工轮核心原则：「报错与上级方案置顶」，删去冗长重复规格，确保模型 100% 聚焦修复根因！
        top_fix_parts: list[str] = []
        if l2_plan and l2_plan.strip():
            top_fix_parts.append(f"[📋 上级指定的精准修复方案（请严格按此执行）]\n{l2_plan.strip()}")
        if model_feedback:
            hist = task.get("attempt_history") or []
            repeat_verify = len(hist) >= 2 and hist[-1].get("stage") == "verify" and hist[-1].get("sig") and hist[-1].get("sig") == hist[-2].get("sig")
            if repeat_verify:
                top_fix_parts.append("[🚨 强制止损：连续倒在相同验证错误，严禁原样重提！第一步直接定位报错行号修根因并亲跑验收确认全绿]")
            top_fix_parts.append(f"[🚨 本轮首要任务：必须修复以下打回 / 报错]\n{model_feedback}")
        top_fix_block = "\n\n".join(top_fix_parts)
        prompt = f"""你是执行开发工程师（L3 增量修错模式）。工作区已保留上一轮合法代码，**请直接针对下方报错做最小精确补丁修复，严禁推倒重写**！

{top_fix_block}

[⚡ 步数预算与纪律：{max_steps} 步]
- 仓库绝对根目录（严禁 `cd /app` 或 `cd ~`）：{root}
- 已改文件：{changed_preview}
{f"- 改动统计：{chr(10)}{diff_stat.strip()[:400]}{chr(10)}" if diff_stat.strip() else ""}- 允许修改的文件（严禁改其他文件）：{task['files']}
- 验收命令：{task['verify_cmd']}
- 第 1~{read_budget} 步按报错行号精准定位，第 {edit_deadline} 步前直接 `apply_patch` 修复；除报错指定的 `failures/*.log` 外严禁翻 `.ai/`；严禁用 `python - <<'PY'` 反复改文件或插 `print()`；后台服务须重定向全部句柄（`nohup <cmd> </dev/null >/tmp/svc.log 2>&1 &`）。
- {self_test_rule}

[任务目标参考]
- [{task['id']}] {task['title']}
- 验收标准：{str(task.get('criteria') or '')[:600]}
{f"{chr(10)}{memory_block}" if memory_block else ""}{f"{chr(10)}{ledger}" if ledger else ""}"""
    else:
        budget_block = (
            f"[🚨 硬性步数预算：共 {max_steps} 步{big_inline}，到点强杀]\n"
            "- **第 1~8 步（合并读取）**：把 `grep -n`/`sed -n` 合并到 1~2 条命令或 `read_file`（大文件单次可读 300~400 行），严禁碎片化几十次小切片、严禁 `git log`/`git show` 考古；除报错指定的 `failures/*.log` 外严禁翻 `.ai/`。\n"
            "- **第 10 步前必须动刀**：看清核心签名后立刻用 `apply_patch`/`write_file` 落盘初版并补测试；**严禁用 `python - <<'PY'` 脚本反复零敲碎打改文件或插入临时 `print()` 调试**，严禁在仓库内建 `*.tmp.*` 或在 `/tmp` 做变异测试。\n"
            "- **防后台服务卡死管道**：若需在 shell 启动/重启后台服务（如 ComfyUI/uvicorn/vite），**必须重定向全部句柄**（`nohup <cmd> </dev/null >/tmp/svc.log 2>&1 &`），否则会占住管道导致 90s 超时强杀。\n"
            f"- **高效自测**：{self_test_rule}"
        )
        lead_fix = ""
        if l2_plan and l2_plan.strip():
            lead_fix += f"\n[📋 上级指定的精准修复方案（请严格按此执行）]\n{l2_plan.strip()}\n"
        if model_feedback:
            lead_fix += f"\n[🚨 本轮必须修复的打回 / 报错]\n{model_feedback}\n"

        prompt = f"""你是执行开发工程师（L3 执行层）。请直接修改代码并补齐测试完成以下任务。
{lead_fix}
{budget_block}

[全局硬规范]
{hard_rules}

{skill_block}{memory_block}
[当前任务]
- 仓库绝对根目录（严禁 `cd /app`、严禁 `cd ~`、严禁跑到其他同名旧目录！所有命令都在本目录下执行）：{root}
- 编号：{task['id']}
- 标题：{task['title']}
- 验收标准：{task['criteria']}
- 详细设计与接口契约：{task.get('spec_excerpt') or '见全局硬规范'}
{impl_steps_block}- 允许修改/新建的文件（严禁改动其他文件）：{task['files']}
- 建议先阅读的参考文件：{task.get('context_files', [])}
- 最终门禁验收命令（全量回归由门禁自动跑）：{task['verify_cmd']}
"""
        if ledger:
            prompt += f"\n{ledger}\n"
    prompt += local_thinking_protocol(l3_exec_cmd)

    failure_kind = classify_failure(feedback or "")
    if l3_role_label == "L3-kimi":
        esc_disp = command_display_name(l3_exec_cmd, cfg, l3_role_label)
        print(f"  🧠 [升级深度排错] 第 {int(task.get('retries', 0)) + 1} 轮：连续失败或同错重复，切换 {esc_disp} 定位并修复问题", flush=True)
    elif is_cloud_retry:
        retry_disp = command_display_name(l3_exec_cmd, cfg, l3_role_label)
        reason = "跨文件/接口问题优先云端" if failure_kind == "architecture" else f"切换 {retry_disp} 定位并修复问题"
        print(f"  ☁️ [升级云端排错] 第 {int(task.get('retries', 0)) + 1} 轮：{reason}", flush=True)
    elif feedback and failure_kind == "deterministic":
        print("  🏠 [本地精确修复] 检测到 lint/测试等确定性错误，继续用本地模型，避免过早消耗云端 Token", flush=True)
    _t_l3 = time.monotonic()
    code, out, err = run_cli(
        l3_exec_cmd,
        prompt,
        cwd=root,
        role=l3_role_label,
        task_id=task["id"],
        max_steps=max_steps,
        detail="正在编写与自测代码",
    )
    _record_l3_run(task["id"], l3_role_label, code, out, err, time.monotonic() - _t_l3)
    hit_max_steps = "max steps reached" in (err + "\n" + out).lower()

    # 只读超步截停（code=125）或 60 步撞墙零改动时，把刚才的调研结论直接转入 1 次「强制立即写代码接力」
    if (code == 125 or hit_max_steps) and not get_changed_files(root) and not is_quota_error(out, err):
        notes_preview = (_extract_plan_notes(out) or out[-1500:]).strip()[-1800:]
        relay_steps = min(30, max(18, max_steps // 2))
        print(
            f"  ⚡ [只读熔断 -> 强制写代码接力] L3 调研已截停但尚未改代码，带着调研笔记立即转入 {relay_steps} 步写码接力！",
            flush=True,
        )
        relay_prompt = (
            f"【🚨 强制写代码接力：你总共只有 {relay_steps} 步，调研已完成，现在立即动刀！】\n"
            f"- 仓库绝对根目录（严禁 `cd /app`、严禁 `cd ~`、严禁访问任何其他路径副本！）：`{root}`\n"
            f"- 允许修改/新建的文件（严禁改动其他文件）：{task['files']}\n"
            f"- 验收命令：{task['verify_cmd']}\n"
            f"- 任务：[{task['id']}] {task['title']}\n"
            f"- 验收标准：{task['criteria']}\n"
            f"- 设计与契约：{task.get('spec_excerpt') or '见验收标准'}\n\n"
            f"【刚完成的调研结论（严禁再花步数重复 grep/sed，第 1 步直接 `apply_patch`/`write_file` 落盘代码！）】\n"
            f"{notes_preview or '（请直接读取目标文件并立即开始修改）'}\n\n"
            "【铁律】第 1~3 步内必须完成首次文件写入！写完立刻跑目标单测并修错，最后跑 1 次完整验收命令即可结束。"
        )
        _t_relay = time.monotonic()
        code, out, err = run_cli(
            l3_exec_cmd,
            relay_prompt,
            cwd=root,
            role=f"{l3_role_label}-write",
            task_id=task["id"],
            max_steps=relay_steps,
            detail="调研截停接力：强制立即落盘代码并自测",
        )
        _record_l3_run(task["id"], f"{l3_role_label}-write", code, out, err, time.monotonic() - _t_relay)
        hit_max_steps = "max steps reached" in (err + "\n" + out).lower()

    if code != 0:
        print(f"  [L3 退出码 {code}] {trim_failure_log(out, err, 400)}", flush=True)
        # 当 L3-kimi 调用失败（如 Kimi CLI 报 Prompt turn ended with reason: failed / 额度异常）时，
        # 自动回退到云端 DeepSeek 排错继续完成当前轮，避免直接零改动停机熔断！
        if l3_role_label == "L3-kimi":
            fb_cmd = list(cfg.get("l3_deepseek_cmd") or cfg.get("l3_retry_cmd") or DEFAULT_CONFIG["l3b_cmd"])
            cur_bin = Path(l3_exec_cmd[0]).name.lower() if l3_exec_cmd else ""
            fb_bin = Path(fb_cmd[0]).name.lower() if fb_cmd else ""
            if fb_cmd and fb_bin != cur_bin:
                print(
                    f"  ⚠️ [L3-kimi 调用失败 -> 自动回退 DeepSeek 排错] Kimi 异常退出 (code={code})，立即切换 {command_display_name(fb_cmd, cfg, 'L3-fix')} 继续修复！",
                    flush=True,
                )
                _t_fb = time.monotonic()
                code, out, err = run_cli(
                    fb_cmd,
                    prompt,
                    cwd=root,
                    role="L3-fix",
                    task_id=task["id"],
                    max_steps=max_steps,
                    detail="L3-kimi 异常，自动回退 DeepSeek 排错",
                )
                _record_l3_run(task["id"], "L3-fix", code, out, err, time.monotonic() - _t_fb)
                if code != 0:
                    print(f"  [L3-fix 回退退出码 {code}] {trim_failure_log(out, err, 400)}", flush=True)
    quota_err = trim_failure_log(out, err, 300) if (code != 0 and is_quota_error(out, err)) else ""
    hit_max_steps = "max steps reached" in (err + "\n" + out).lower()
    if hit_max_steps:
        print(f"  [警告] L3 达到最大步数上限 ({max_steps}) 提前中止", flush=True)
    return hit_max_steps, _extract_plan_notes(out), quota_err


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
) -> tuple[bool, str, str]:
    """混合/全云端模式的双 L3 并行；本地起步模式直接合并为单 L3 串行。"""
    if cfg.get("l3_mode") == "local" or not has_head_commit(root):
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
    memory = load_memory(root, max_chars=min(900, int(cfg.get("memory_max_chars", 900))), task=task)
    memory_block = f"[项目避坑铁律]\n{memory}\n" if memory else ""
    max_steps = int(cfg.get("l3_max_steps", 60))
    edit_deadline = min(25, max(10, max_steps // 3))
    if cfg.get("l3_mode") == "cloud":
        cmd_a = cmd_b = cfg.get("l3_deepseek_cmd") or cfg["l3b_cmd"]
    else:
        cmd_a = cfg.get("l3_local_cmd") or cfg.get("l3a_cmd") or cfg["l3_cmd"]
        cmd_b = cfg.get("l3_deepseek_cmd") or cfg.get("l3b_cmd") or DEFAULT_CONFIG["l3b_cmd"]
    code_model_a = command_display_name(cmd_a, cfg, "L3A-biz")
    code_model_b = command_display_name(cmd_b, cfg, "L3B-test")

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
[🚨 硬性步数预算：你总共只有 {max_steps} 步（到点强杀）] 把多个 `grep`/`sed` 合并到 1~2 条命令（单次可读 300~400 行，严禁几十步碎片化小切片读取），第 10 步前必须开始改代码，最后预留至少 8 步运行验收并收尾，严禁翻查 `.ai/` 或做多余 `/tmp` 变异测试。
{local_thinking_protocol(cmd_a)}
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
[🚨 硬性步数预算：你总共只有 {max_steps} 步（到点强杀）] 先规划好步数：快速阅读接口签名，在第 {edit_deadline} 步前开始写测试，最后预留至少 6 步运行测试收尾；**严禁在 `/tmp` 复制项目做变异测试（mutation testing）或挂多余 xfail 脚手架**，严禁翻查 `.ai/` 目录。
{local_thinking_protocol(cmd_b)}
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
    record_flow_step(root, task["id"], task["title"], round_no, "l3a_biz", "L3A 业务编码", code_model_a, "running", summary=f"并行编写业务文件 ({len(biz_files)} 个)")
    record_flow_step(root, task["id"], task["title"], round_no, "l3b_test", "L3B 测试编写", code_model_b, "running", summary=f"并行编写测试文件 ({len(test_files)} 个)")
    print(f"  ⚡ [双 L3 并行启动] L3A 业务={biz_files} | L3B 测试={test_files}", flush=True)

    res_a: dict[str, Any] = {"hit_max": False, "notes": "", "dur": 0.0, "quota_err": "", "code": 0, "tail": ""}
    res_b: dict[str, Any] = {"hit_max": False, "notes": "", "dur": 0.0, "quota_err": "", "code": 0, "tail": ""}

    def run_a() -> None:
        t0 = time.monotonic()
        code, out, err = run_cli(cmd_a, prompt_a, cwd=root, role="L3A-biz", task_id=task["id"], max_steps=max_steps, detail="并行编写业务代码", project_root=root)
        dur = round(time.monotonic() - t0, 1)
        hit = "max steps reached" in (err + "\n" + out).lower()
        qerr = trim_failure_log(out, err, 300) if (code != 0 and is_quota_error(out, err)) else ""
        tail = trim_failure_log(out, err, 600)
        _record_l3_run(task["id"], "L3A-biz", code, out, err, dur)
        res_a.update({"hit_max": hit, "notes": _extract_plan_notes(out), "dur": dur, "quota_err": qerr, "code": code, "tail": tail})
        workers_state[0]["status"] = "error" if (qerr or code != 0) else ("warn" if hit else "ok")
        update_live_state(root, parallel_workers=workers_state)
        st_a = "reject" if (code != 0 and not qerr) else ("warn" if (hit or qerr) else "ok")
        sum_a = "L3 额度/余额不足中断" if qerr else (f"L3A 异常退出 (code={code})" if code != 0 else ("达到步数上限" if hit else "业务代码编写完成"))
        record_flow_step(root, task["id"], task["title"], round_no, "l3a_biz", "L3A 业务编码", code_model_a, st_a, duration_s=dur, summary=sum_a, detail=tail if code != 0 else "")

    def run_b() -> None:
        t0 = time.monotonic()
        code, out, err = run_cli(cmd_b, prompt_b, cwd=wt_dir, role="L3B-test", task_id=task["id"], max_steps=max_steps, detail="并行编写验收测试", project_root=root)
        dur = round(time.monotonic() - t0, 1)
        hit = "max steps reached" in (err + "\n" + out).lower()
        qerr = trim_failure_log(out, err, 300) if (code != 0 and is_quota_error(out, err)) else ""
        tail = trim_failure_log(out, err, 600)
        _record_l3_run(task["id"], "L3B-test", code, out, err, dur)
        res_b.update({"hit_max": hit, "notes": _extract_plan_notes(out), "dur": dur, "quota_err": qerr, "code": code, "tail": tail})
        workers_state[1]["status"] = "error" if (qerr or code != 0) else ("warn" if hit else "ok")
        update_live_state(root, parallel_workers=workers_state)
        st_b = "reject" if (code != 0 and not qerr) else ("warn" if (hit or qerr) else "ok")
        sum_b = "L3 额度/余额不足中断" if qerr else (f"L3B 异常退出 (code={code})" if code != 0 else ("达到步数上限" if hit else "测试代码编写完成"))
        record_flow_step(root, task["id"], task["title"], round_no, "l3b_test", "L3B 测试编写", code_model_b, st_b, duration_s=dur, summary=sum_b, detail=tail if code != 0 else "")

    # 只有混合/全云端模式会到这里：本地 A+云端 B，或云端 A+B 真正并行。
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

    if not merged_tests and test_files and not res_b["quota_err"]:
        # L3B 被分配了测试文件却 0 改动（常见于 秒退/报错/只聊天不改文件）：绝不能标绿欺骗用户！
        b_diag = f"L3B 未产生任何测试改动 (code={res_b['code']}, 耗时={res_b['dur']}s)\n{res_b['tail']}"
        record_flow_step(
            root, task["id"], task["title"], round_no, "l3b_test", "L3B 测试编写", code_model_b, "reject",
            duration_s=res_b["dur"], summary=f"未写出测试文件 (code={res_b['code']})", detail=b_diag,
        )
        print(f"  ⚠️ [L3B 未写出测试] {b_diag[:300]}", flush=True)
    merge_summary = f"0 冲突合并 {len(merged_tests)} 个测试文件：{merged_tests}" if merged_tests else "L3B 未产生新测试改动"
    print(f"  🔀 [双 L3 合并完成] {merge_summary}", flush=True)
    debug_log(root, f"PARALLEL_MERGE [{task['id']}] round={round_no}", merge_summary, task_id=task["id"])
    record_flow_step(root, task["id"], task["title"], round_no, "merge", "合并业务+测试", "git", "ok" if merged_tests else "warn", summary=merge_summary)

    combined_notes = "\n".join(x for x in [res_a["notes"], res_b["notes"]] if x)
    combined_qerr = res_a["quota_err"] or res_b["quota_err"]
    return bool(res_a["hit_max"] or res_b["hit_max"]), combined_notes, combined_qerr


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
    """【L2 上级出方案】第 4~5 轮由 L2 看清现场精简 Diff 与报错后给出精确修复方案，再交由常规 L3 落地执行。"""
    hist = task.get("attempt_history") or []
    ledger = format_attempt_ledger(hist, exclude_latest=bool(feedback))
    model_feedback = feedback_for_model(root, task, feedback)
    changed = get_changed_files(root)
    diff_snippet = ""
    if changed:
        raw_diff = get_diff_for_review(root, changed, max_chars=4000)
        if raw_diff.strip():
            diff_snippet = f"\n[L3 当前工作区精简 Diff（供定位现场代码）]\n{raw_diff[:4000]}\n"
    files_low = [str(f).lower() for f in (task.get("files") or [])]
    touches_fe = any(f.endswith((".vue", ".tsx", ".jsx", ".html", ".css", ".scss")) or "frontend/" in f for f in files_low)
    fe_hint = (
        "（前端缺陷请顺带核查：按钮 `:disabled` 是否覆盖全部守卫、是否先检后写、catch 是否保留用户输入、是否复用共享纯函数）"
        if touches_fe else ""
    )
    prompt = f"""你是上级 Tech Lead（L2）。执行层 L3 在任务 [{task['id']}] {task['title']} 已累计被打回 {len(hist)} 轮，请结合下方报错与当前工作区代码改动，给出**精准、一步到位的修改方案**交由 L3 直接照改。

[🚨 最新打回 / 报错]
{model_feedback}
{diff_snippet}
[任务约束]
- 验收标准：{task['criteria']}
- 允许修改的文件：{task['files']}
- 验收命令：{task['verify_cmd']}
{f"{chr(10)}{ledger}" if ledger else ""}

请只输出一个合法 JSON 对象{fe_hint}：
{{"plan": "精确到文件名、函数名/行号、具体怎么改的分步骤方案（300字内）", "add_files": ["仅当现有 files 确实遗漏了必须修改的关联文件时填写，最多2个，否则留空数组"]}}"""
    code, out, err, _ = run_l2_cli(
        cfg, prompt, cwd=root, role="L2-plan-fix", task_id=task["id"],
        detail="L2 正在结合现场 Diff 制定精准修复方案", expect_json="dict",
    )
    if code != 0 or not out:
        return f"请仔细核对失败日志并换一种实现思路：\n{feedback}", []
    try:
        res = extract_json(out, expect="dict")
        plan = str(res.get("plan", "")).strip() or out[:800]
        add_files = _filter_safe_add_files(res.get("add_files") or [])
        return plan, add_files
    except ValueError:
        return out[:800], []


def l2_direct_fix(root: Path, cfg: dict[str, Any], task: dict[str, Any], feedback: str) -> bool:
    """【L2 亲自下场改代码】当 L3 连续犯相同错误或第 6 轮兜底时，由 L2 亲自修改代码（完成后走独立终审）。"""
    ledger = format_attempt_ledger(task.get("attempt_history", []), exclude_latest=bool(feedback))
    model_feedback = feedback_for_model(root, task, feedback)
    _, diff_stat, _ = sh(["git", "diff", "--stat"], cwd=root)
    prompt = f"""你是上级 Tech Lead（L2）。现在请你**亲自下场做最小精确修复**（工作区已保留前序合法改动，完成后将由独立终审会话复核）：

[🚨 本轮必须直接修复的报错]
{model_feedback}

[任务与工作区边界]
- 仓库绝对根目录（严禁 `cd /app` 或 `cd ~`）：{root}
- 任务：[{task['id']}] {task['title']}
- 验收标准：{task['criteria']}
- 允许修改的文件（严禁改动其他文件）：{task['files']}
- 验收命令：{task['verify_cmd']}
{f"- 当前已有改动统计：{chr(10)}{diff_stat.strip()[:400]}{chr(10)}" if diff_stat.strip() else ""}{f"{chr(10)}{ledger}{chr(10)}" if ledger else ""}
纪律：
1. **直接采信上方报错中已核实的定位与字段结论**，直接对允许修改的文件 `{task['files']}` 做最小精确补丁，**严禁重新通读后端或无关文件反复考证、严禁花步数重写无关注释**；
2. 如需启动后台服务必须重定向句柄（`nohup <cmd> </dev/null >/tmp/svc.log 2>&1 &`）；
3. 改完立即运行 `{task['verify_cmd']}` 确认全绿即可结束。"""
    code, out, err = run_cli(
        cfg["l2_cmd"], prompt, cwd=root, role="L2-fix", task_id=task["id"], detail="L2 亲自下场修改代码"
    )
    if code != 0:
        print(f"  [L2 直接修复失败 退出码 {code}] {trim_failure_log(out, err, 400)}", flush=True)
        return False
    return True


def kimi_review(
    root: Path,
    cfg: dict[str, Any],
    task: dict[str, Any],
    diff_text: str,
    runtime_evidence: str = "",
) -> tuple[bool, str, str, str]:
    """【独立终审】使用独立终审会话审查 L2 亲自修改的代码，保持职责分离且不调用 L1。"""
    lessons = load_memory(root, max_chars=600, task=task)
    lessons_block = f"\n[项目避坑铁律（审查必核）]\n{lessons}\n" if lessons else ""
    spec_ex = str(task.get("spec_excerpt") or "").strip()[:600]
    spec_block = f"\n[接口与契约摘要]\n{spec_ex}\n" if spec_ex else ""
    ev_block = f"\n[真实浏览器运行现场证据（Playwright 无头巡检）]\n{runtime_evidence}\n" if runtime_evidence else ""
    prompt = f"""你是独立终审工程师。本次代码由 **L2 亲自下场修改**，你在全新会话中独立审查其代码质量、功能内容与实际效果是否完全达标。

任务：[{task['id']}] {task['title']}
预期效果与验收标准：{task['criteria']}
允许修改的文件：{task['files']}
{spec_block}{lessons_block}{ev_block}
{diff_text}

审查铁律：
1. **默认只基于上方 Diff 审查**；仅当你怀疑 Diff 引用了不存在的字段/函数（例如后端接口返回键）时，**最多允许 2~3 次精准 `grep`/读文件核实**，拿到确切证据立刻给结论，**严禁反复自我怀疑复核、严禁运行测试/构建命令、严禁翻查 `git log` 或无关文件**。
2. 重点判断代码逻辑是否严谨、功能与体验是否符合预期且好用。
3. 只输出一个合法 JSON 对象：
{{"approved": true或false, "reason": "具体通过或打回理由", "lesson": "值得后续任务避坑的规则（≤1句），没有则留空"}}"""
    code, out, err = run_cli(
        cfg["final_review_cmd"], prompt, cwd=root, role="Kimi-review", task_id=task["id"],
        detail="L2 亲自改码，由独立终审会话复核",
    )
    if code != 0 or not out:
        return False, f"独立终审调用失败：{err or out}", "", ""
    try:
        approved, reason, handoff, lesson = _parse_review_verdict(out)
    except ValueError as exc:
        return False, f"独立终审返回非合法审查 JSON：{exc}", "", ""
    return approved, reason, handoff, lesson


def kimi_propose_solution(root: Path, cfg: dict[str, Any], task: dict[str, Any], feedback: str) -> dict[str, Any]:
    """【Kimi 熔断诊断（只诊断不改代码）】给出根因分析与人工介入建议，不调用 L1。"""
    advice = kimi_escalate(root, cfg, task, feedback)
    return {"action": "human_needed", "plan": advice, "add_files": []}


def l1_propose_solution(root: Path, cfg: dict[str, Any], task: dict[str, Any], feedback: str) -> dict[str, Any]:
    """【L1 协助排错（只出精准方案，严禁改代码）】仅当用户开启 enable_l1_assist 时调用；报错置顶 + 附现场精简 Diff + 安全白名单过滤。"""
    paths = ai_paths(root)
    spec = paths["spec"].read_text(encoding="utf-8") if paths["spec"].exists() else ""
    ledger = format_attempt_ledger(task.get("attempt_history", []), exclude_latest=bool(feedback))
    model_feedback = feedback_for_model(root, task, feedback) if feedback else ""
    changed = get_changed_files(root)
    diff_snippet = ""
    if changed:
        raw_diff = get_diff_for_review(root, changed, max_chars=4000)
        if raw_diff.strip():
            diff_snippet = f"\n[当前工作区精简 Diff（供定位现场代码）]\n{raw_diff[:4000]}\n"
    lessons = load_memory(root, max_chars=600, task=task)
    lessons_block = f"\n[项目避坑铁律]\n{lessons}\n" if lessons else ""
    hard_rules = extract_hard_rules(spec, 900)

    prompt = f"""你是项目总架构师 L1。任务 [{task['id']}] {task['title']} 在 L3 与 L2 均未闭环。
请结合下方报错与现场 Diff，判断是否能给出一份**精准到文件名、函数名/行号**的修复方案交由常规 L3 再执行 1 轮，还是必须由人类拍板。
注意：你只负责诊断与出方案，**严禁直接修改任何项目文件**！

[🚨 最新打回 / 报错]
{model_feedback}
{diff_snippet}
[任务约束]
- 验收标准：{task.get('criteria', '')}
- 当前允许修改的文件：{task.get('files', [])}
- 验收命令：{task.get('verify_cmd', '')}
{lessons_block}{f"{chr(10)}{ledger}{chr(10)}" if ledger else ""}
[规格书硬规范参考]
{hard_rules}

请只输出一个合法 JSON 对象：
{{"action": "retry_l3或human_needed", "plan": "若选 retry_l3 请给出精确到文件名/函数名/具体改法的分步修复方案（350字内）；若选 human_needed 请说明根因与需要人类决定的事项", "add_files": ["仅当确实遗漏了必须修改的关联文件时填写，最多2个，否则留空数组"]}}"""
    l1_cmd = cfg.get("l1_cmd") or DEFAULT_CONFIG["l1_cmd"]
    l1_disp = command_display_name(l1_cmd, cfg, "L1-assist")
    code, out, err = run_cli(l1_cmd, prompt, cwd=root, role="L1-assist", task_id=task["id"], detail=f"L1 ({l1_disp}) 正在诊断报错并制定修复方案")
    if code != 0 or not out.strip():
        fallback = kimi_escalate(root, cfg, task, feedback)
        return {"action": "human_needed", "plan": f"[L1({l1_disp}) 调用失败，已自动转终审诊断]\n{err or out}\n\n{fallback}", "add_files": []}
    try:
        res = extract_json(out, expect="dict")
        act = str(res.get("action") or "human_needed").strip().lower()
        if act not in ("retry_l3", "human_needed"):
            act = "human_needed"
        plan = str(res.get("plan") or "").strip() or out.strip()[:1200]
        add_files = _filter_safe_add_files(res.get("add_files") or [])
        return {"action": act, "plan": plan, "add_files": add_files}
    except ValueError:
        return {"action": "human_needed", "plan": out.strip()[:2000], "add_files": []}


def l1_escalate(root: Path, cfg: dict[str, Any], task: dict[str, Any], last_feedback: str) -> str:
    """当用户开启 enable_l1_assist 时，由 L1 给出熔断根因诊断（报错置顶 + 精简 Diff）；若调用失败自动回退独立终审诊断。"""
    paths = ai_paths(root)
    spec = paths["spec"].read_text(encoding="utf-8") if paths["spec"].exists() else ""
    ledger = format_attempt_ledger(task.get("attempt_history", []), exclude_latest=bool(last_feedback))
    model_feedback = feedback_for_model(root, task, last_feedback) if last_feedback else ""
    changed = get_changed_files(root)
    diff_snippet = ""
    if changed:
        raw_diff = get_diff_for_review(root, changed, max_chars=3000)
        if raw_diff.strip():
            diff_snippet = f"\n[当前工作区精简 Diff]\n{raw_diff[:3000]}\n"
    prompt = f"""任务 [{task['id']}] {task['title']} 在闭环中连续失败并已熔断。请作为 L1 架构师给出精简根因分析与调整建议（如拆分任务、修复接口契约或补充规范）。只诊断，严禁修改任何代码。

[🚨 最后一次失败信息]
{model_feedback}
{diff_snippet}
{f"{chr(10)}{ledger}{chr(10)}" if ledger else ""}
[规格书硬规范摘要]
{extract_hard_rules(spec, 1200)}"""
    l1_cmd = cfg.get("l1_cmd") or DEFAULT_CONFIG["l1_cmd"]
    l1_disp = command_display_name(l1_cmd, cfg, "L1-escalate")
    code, advice, err = run_cli(l1_cmd, prompt, cwd=root, role="L1-escalate", task_id=task["id"], detail=f"L1 ({l1_disp}) 正在做熔断根因诊断")
    text = (advice or "").strip()
    if code != 0 or not text:
        print(f"  ⚠️ [L1({l1_disp}) 熔断诊断失败，回退终审诊断] {err or advice}", flush=True)
        return kimi_escalate(root, cfg, task, last_feedback)
    full = f"[L1 · {l1_disp} 协助诊断]\n{text}"
    print(f"\n--- [L1 ({l1_disp}) 熔断建议] ---")
    print(text)
    print("---------------------------")
    return full


def _parse_review_verdict(raw_out: str) -> tuple[bool, str, str, str]:
    """严格校验审查结果 JSON Schema，拦截模型泄漏的工具调用（如 {"name":"run_shell","arguments":{...}}）及空理由误杀。"""
    res = extract_json(raw_out, expect="dict")
    if "name" in res and "arguments" in res and "approved" not in res:
        raise ValueError(f"模型泄漏了工具调用 JSON（name={res.get('name')}），并非审查结论")
    if "approved" not in res or not isinstance(res.get("approved"), bool):
        raise ValueError(f"审查 JSON 缺少合法布尔字段 `approved`（实际键：{list(res.keys())[:6]}）")
    approved = bool(res["approved"])
    reason = str(res.get("reason") or "").strip()
    if not approved and len(reason) < 3:
        raise ValueError("审查 JSON 返回 approved=false 但缺少有效打回理由 `reason`")
    return approved, reason, str(res.get("handoff") or ""), str(res.get("lesson") or "")


def _ollama_direct_json_chat(
    root: Path,
    cfg: dict[str, Any],
    cmd_template: list[str],
    prompt: str,
    role: str,
    task_id: str,
    detail: str = "",
) -> Optional[tuple[int, str, str]]:
    """当 R 审查/判重配置为本地 Ollama 时，直接走零工具 JSON-Mode HTTP 接口，彻底杜绝小模型泄漏工具调用 JSON 且提速 5~10x。"""
    joined = " ".join(str(x) for x in (cmd_template or []))
    if "11434" not in joined and "--api-key ollama" not in joined.lower():
        return None
    import urllib.request
    import urllib.error

    eff_cmd, active_model = _apply_role_model(cmd_template, role, cfg)
    base_url = "http://127.0.0.1:11434/v1"
    model = active_model
    for i, tok in enumerate(eff_cmd):
        if tok == "--base-url" and i + 1 < len(eff_cmd):
            base_url = eff_cmd[i + 1].rstrip("/")
        elif tok == "--model" and i + 1 < len(eff_cmd) and not model:
            model = eff_cmd[i + 1]
    model = model or "qwen2.5-coder:14b"
    endpoint = f"{base_url}/chat/completions"
    payload = json.dumps(
        {
            "model": model,
            "messages": [
                {"role": "system", "content": "你必须只输出一个合法 JSON 对象，严禁输出工具调用或任何额外文字。"},
                {"role": "user", "content": prompt},
            ],
            "temperature": 0.1,
            "response_format": {"type": "json_object"},
        },
        ensure_ascii=False,
    ).encode("utf-8")

    t0 = time.monotonic()
    print(f"  ⏳ [{role} | ollama:{model}] ({task_id}) {detail or '零工具 JSON 模式审查中'}...", flush=True)
    req = urllib.request.Request(endpoint, data=payload, headers={"Content-Type": "application/json", "Authorization": "Bearer ollama"}, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=180) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
        data = json.loads(raw)
        content = str((((data.get("choices") or [{}])[0]).get("message") or {}).get("content") or "").strip()
        dur = round(time.monotonic() - t0, 2)
        print(f"  ✓ [{role} | ollama:{model}] ({task_id}) 结束 ({dur}s)", flush=True)
        usage = data.get("usage") or {}
        log_event(root, {"role": role, "task_id": task_id, "model": f"ollama · {model}", "code": 0, "duration_s": dur, "prompt_chars": len(prompt), "output_chars": len(content), "prompt_tokens": int(usage.get("prompt_tokens", 0) or 0), "output_tokens": int(usage.get("completion_tokens", 0) or 0)})
        debug_log(root, f"OLLAMA_JSON_CALL {role} ({task_id}) | model={model} | {dur}s", content[:2000], task_id=task_id)
        return 0, content, ""
    except Exception as exc:
        dur = round(time.monotonic() - t0, 2)
        print(f"  ✗ [{role} | ollama:{model}] ({task_id}) 直连失败 ({dur}s): {exc}", flush=True)
        record_central_error(
            root,
            kind="cli_error",
            task_id=task_id,
            stage=role,
            model=f"ollama · {model}",
            exit_code=1,
            summary=f"Ollama JSON 直连失败 ({dur}s): {exc}",
            detail=str(exc),
        )
        return 1, "", str(exc)


def split_review_diff(diff_text: str, max_chars: int) -> list[str]:
    """无损拆分完整 Diff；分段只控制单次上下文大小，不丢弃任何字符。"""
    max_chars = max(2000, int(max_chars))
    if len(diff_text) <= max_chars:
        return [diff_text]
    chunks: list[str] = []
    current: list[str] = []
    current_len = 0

    def flush() -> None:
        nonlocal current, current_len
        if current:
            chunks.append("".join(current))
            current = []
            current_len = 0

    for line in diff_text.splitlines(keepends=True):
        # 优先在新文件的 Diff 边界换段，单文件过大时再按行无损拆分。
        if line.startswith("diff --git ") and current and current_len + len(line) > max_chars:
            flush()
        while len(line) > max_chars:
            flush()
            chunks.append(line[:max_chars])
            line = line[max_chars:]
        if current and current_len + len(line) > max_chars:
            flush()
        current.append(line)
        current_len += len(line)
    flush()
    return chunks or [""]


def r_code_review(root: Path, cfg: dict[str, Any], task: dict[str, Any], diff_text: str) -> tuple[bool, str, bool]:
    """完整分段审查所有变更，禁止把输入截断或其他分段不可见当成代码缺陷。"""
    chunks = split_review_diff(diff_text, int(cfg.get("diff_max_chars", 12000)))
    if len(chunks) > 1:
        print(f"  📚 [R 完整分段审查] Diff 共 {len(diff_text)} 字符，无损拆为 {len(chunks)} 段逐段检查", flush=True)
    rejections: list[str] = []
    last_reason = ""
    for idx, chunk in enumerate(chunks, 1):
        segment = (
            f"[审查输入说明] 这是未截断完整 Diff 的第 {idx}/{len(chunks)} 段。"
            "其他段会独立审查；本段没有具体代码缺陷时必须通过，不得因看不到其他段而打回。\n\n"
            f"{chunk}"
        )
        approved, reason, invalid = _r_code_review_chunk(root, cfg, task, segment)
        last_reason = reason
        if invalid:
            return False, f"R 审查第 {idx}/{len(chunks)} 段时发生基础设施错误：{reason}", True
        if not approved:
            rejections.append(f"[Diff 第 {idx}/{len(chunks)} 段] {reason}")
    if rejections:
        return False, "\n".join(rejections), False
    if len(chunks) > 1:
        return True, f"完整 Diff 的 {len(chunks)} 个分段均已通过代码审查", False
    return True, last_reason, False


def _r_code_review_chunk(root: Path, cfg: dict[str, Any], task: dict[str, Any], diff_text: str) -> tuple[bool, str, bool]:
    """【R 代码检查员（只读）】审查一个无损 Diff 分段。"""
    paths = ai_paths(root)
    spec_text = paths["spec"].read_text(encoding="utf-8") if paths["spec"].exists() else ""
    hard_rules = extract_hard_rules(spec_text, 1000)
    r_playbook = load_role_playbooks("r", task=task, max_chars=600)
    r_pb_block = f"\n[代码审计专项清单]\n{r_playbook}\n" if r_playbook else ""
    proj_lessons = load_memory(root, max_chars=600, task=task)
    lessons_block = f"\n[项目避坑铁律（审查必核，违背须打回）]\n{proj_lessons}\n" if proj_lessons else ""

    prompt = f"""你是严格的代码检查员（角色 R，只读检查，严禁修改任何文件）。
你的职责是在提交给产品/内容负责人（L2）验收之前，先拦截所有代码层面的缺陷。

[全局编码红线]
{hard_rules}
{r_pb_block}{lessons_block}
[当前任务]
- 编号：[{task['id']}] {task['title']}
- 验收标准：{task['criteria']}
- 允许修改的文件：{task['files']}

[本次工作区变更 Diff 或无损分段]
{diff_text}

检查铁律：
1. **严禁运行 pytest / npm test / build / 解释器命令**（本地单元测试门禁刚刚已全量跑通！严禁再去跑测试或探测 `.venv`/`python`）。直接基于上方 Diff 审查，最多只做 0~1 次只读定位，严禁大范围翻仓库或执行 `git log`，严禁修改文件。若输入标明为分段，只能指出本段可见的具体缺陷，**不得因未看到其他分段、无法确认全部验收点而打回**。
2. 重点检查：逻辑 Bug、空值/异常边界处理、是否违背分层或编码红线、是否存在硬编码/注释断言/假通过、关键路径是否缺少单测。
3. 不要纠结代码风格洁癖；有问题请精确指出文件名与原因，本段没有具体问题就直接放行，其他分段会分别审查。
4. **必须只输出一个合法 JSON 对象**（不要输出长篇大论导致截断）：
{{"approved": true或false, "reason": "具体通过或打回给 L3 修复的技术理由"}}"""

    r_steps = min(3, max(1, int(cfg.get("r_max_steps", 3))))
    direct = _ollama_direct_json_chat(root, cfg, cfg["r_cmd"], prompt, "R-review", task["id"], "零工具 JSON 模式审查代码质量")
    if direct is not None:
        code, out, err = direct
    else:
        code, out, err = run_cli(
            cfg["r_cmd"],
            prompt,
            cwd=root,
            role="R-review",
            task_id=task["id"],
            max_steps=r_steps,
            detail="正在审查代码质量与边界缺陷",
        )

    # 第 1 层严格 Schema 解析（拦截工具调用 JSON 泄漏与空理由误杀）
    if code == 0 and out:
        try:
            approved, reason, _, _ = _parse_review_verdict(out)
            return approved, reason, False
        except ValueError as exc:
            print(f"  [R 格式异常] {exc}", flush=True)

    # 若 R 因余额/额度耗尽失败，直接停止不再瞎跑
    if code != 0 and is_quota_error(out, err):
        stop_msg = "代码检查员 R 额度/余额不足，已停止工作流（请补充额度或切换模型）"
        print(f"  🛑 [R 额度不足停止] {stop_msg}", flush=True)
        return False, stop_msg, True

    # 第 2 层兜底：R 首轮输出不规范时，用纯文本无工具指令原地重试一次
    print("  [R 重试] R 首轮未输出合法审查 JSON，正在以禁止调用工具模式快速重试一次...", flush=True)
    retry_prompt = (
        "【严禁调用任何工具，直接回答！】\n"
        f"请直接根据以下 Diff 分段判断任务 [{task['id']}] {task['title']} 的本段代码质量是否通过（验收标准：{task['criteria']}）。\n"
        "只能指出本段可见的具体缺陷，不得因其他分段不可见或无法确认全部验收点而打回。"
        "只输出一行合法 JSON，必须包含布尔字段 approved 与非空字符串 reason，不要输出任何工具调用：\n"
        '{"approved": true或false, "reason": "简短理由"}\n\n'
        f"{diff_text}"
    )
    direct2 = _ollama_direct_json_chat(root, cfg, cfg["r_cmd"], retry_prompt, "R-review-retry", task["id"], "无工具 JSON 模式重试")
    if direct2 is not None:
        code2, out2, _ = direct2
    else:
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
            approved2, reason2, _, _ = _parse_review_verdict(out2)
            return approved2, reason2, False
        except ValueError as exc2:
            print(f"  [R 重试格式异常] {exc2}", flush=True)

    # 第 3 层严格停机：R 两次都未输出合法审查 JSON（无输出/非 JSON/工具调用泄漏），直接停机，绝不放行或误杀
    stop_msg = f"代码检查员 R 输出不规范（非合法审查 JSON 或无输出），已立即停止本任务以避免误判。\n最近输出：{(out2 or out or err)[:300]}"
    print(f"  🛑 [R 输出不规范停机] {stop_msg}", flush=True)
    return False, stop_msg, True


def _has_explicit_interface_contract(task: dict[str, Any]) -> bool:
    """P2 并行准入守卫：只有当任务规格写明了具体接口/函数/字段契约时才允许 L3A/L3B 盲并行，避免双方接口名对不上。"""
    spec = str(task.get("spec_excerpt") or "").strip()
    steps = " ".join(str(x) for x in (task.get("implementation_steps") or []))
    text = f"{spec}\n{steps}"
    if len(spec) < 40:
        return False
    cues = ("def ", "class ", "function ", "export ", "GET ", "POST ", "PUT ", "DELETE ", "/api/", "->", "字段", "签名", "返回", "入参", "参数", "props", "emit")
    return any(c in text for c in cues)


def _task_touches_frontend(task: Optional[dict[str, Any]]) -> bool:
    if not task:
        return True
    files = [str(f).lower() for f in (task.get("files") or [])]
    return any(
        f.endswith((".vue", ".tsx", ".jsx", ".ts", ".js", ".mjs", ".html", ".css", ".scss")) or "frontend/" in f
        for f in files
    )


def _url_reachable(url: str, timeout_s: float = 2.0) -> bool:
    import urllib.request
    import urllib.error

    if not url:
        return False
    try:
        req = urllib.request.Request(url, method="GET")
        with urllib.request.urlopen(req, timeout=timeout_s) as resp:
            return int(getattr(resp, "status", 200)) < 500
    except urllib.error.HTTPError as exc:
        # 4xx means the HTTP server IS up and responding
        return int(exc.code) < 500
    except Exception:
        return False


def _start_bg_service(cmd_str: str, cwd: Path) -> Optional[subprocess.Popen[str]]:
    if not (cmd_str or "").strip():
        return None
    return subprocess.Popen(
        cmd_str,
        cwd=str(cwd),
        shell=True,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        text=True,
        start_new_session=True,
    )


def _stop_bg_service(proc: Optional[subprocess.Popen[str]]) -> None:
    if proc is None or proc.poll() is not None:
        return
    try:
        os.killpg(os.getpgid(proc.pid), signal.SIGTERM)
        proc.wait(timeout=4)
    except Exception:
        try:
            os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
        except Exception:
            try:
                proc.kill()
            except Exception:
                pass


def _format_browser_evidence(report: dict[str, Any], root: Path) -> tuple[str, str]:
    """把 Playwright 巡检 JSON 压缩成适合喂给 L2 的高信噪比运行证据（≤1400 字符）。返回 (short_summary, evidence_text)。"""
    status = str(report.get("status") or "unknown")
    if status == "missing_playwright":
        hint = str(report.get("install_hint") or "npm install -D playwright && npx playwright install chromium")
        return f"未安装 Playwright（跳过实测）：{hint}", ""
    if status in ("config_error", "runner_error"):
        err = str(report.get("error") or "巡检执行失败")
        return f"浏览器巡检异常：{err[:160]}", f"浏览器巡检异常：{err}"

    sm = report.get("summary") or {}
    short = (
        f"巡检 {report.get('routes_checked', 0)} 个页面："
        f"console报错={sm.get('console_errors', 0)} | "
        f"JS异常={sm.get('page_errors', 0)} | "
        f"5xx/断网={sm.get('server_5xx_or_net_errors', 0)} | "
        f"4xx={sm.get('client_4xx_errors', 0)} | "
        f"横向溢出={sm.get('max_horizontal_overflow_px', 0)}px"
        + (" | ⚠白屏" if sm.get("any_blank") else "")
    )
    lines = [f"- 总览：{short}"]
    for r in (report.get("routes") or [])[:4]:
        dom = r.get("dom") or {}
        shot_raw = str(r.get("screenshot") or "")
        shot_rel = shot_raw
        if shot_raw:
            try:
                shot_rel = Path(shot_raw).resolve().relative_to(root.resolve()).as_posix()
            except Exception:
                pass
        lines.append(
            f"- 页面 `{r.get('route', '/')}` (HTTP {r.get('http_status', 0)}, {r.get('duration_ms', 0)}ms) | "
            f"白屏={dom.get('is_blank')} | 按钮={dom.get('buttons_total', 0)}(禁用{dom.get('buttons_disabled', 0)}) | "
            f"溢出={dom.get('horizontal_overflow_px', 0)}px"
            + (f" | 截图=`{shot_rel}`" if shot_rel else "")
        )
        if r.get("nav_error"):
            lines.append(f"  · 导航失败：{r['nav_error']}")
        for pe in (r.get("page_errors") or [])[:4]:
            lines.append(f"  · [JS未捕获异常] {pe}")
        for ce in (r.get("console_errors") or [])[:4]:
            lines.append(f"  · [console.error] {ce}")
        for se in (r.get("server_errors") or [])[:4]:
            lines.append(f"  · [请求失败 {se.get('status')}] {se.get('method')} {se.get('url')} {se.get('failure', '')}".strip())
        for ce4 in (r.get("client_errors") or [])[:3]:
            lines.append(f"  · [4xx {ce4.get('status')}] {ce4.get('method')} {ce4.get('url')}")
        for bn in (dom.get("error_banners") or [])[:3]:
            lines.append(f"  · [页面错误提示] {bn}")
        sample = str(dom.get("visible_text_sample") or "").strip()
        if sample:
            lines.append(f"  · [页面可见文案摘录] {sample[:260]}")
    return short, "\n".join(lines)[:1500]


def run_browser_inspect(
    root: Path,
    cfg: dict[str, Any],
    task: Optional[dict[str, Any]] = None,
    round_no: int = 1,
    force: bool = False,
) -> dict[str, Any]:
    """【0 Token 确定性浏览器实测巡检】
    自动复用已运行服务或临时拉起前后端，通过 Playwright 无头浏览器采集控制台报错、4xx/5xx、DOM 健康度与截图。
    """
    bi = dict(DEFAULT_CONFIG["browser_inspect"])
    bi.update(cfg.get("browser_inspect") or {})
    if not force and not bi.get("enabled", False):
        return {"ran": False, "skipped_reason": "disabled"}
    url = str(bi.get("url") or "").strip()
    if not url:
        return {"ran": False, "skipped_reason": "missing_url"}
    if not force and bi.get("only_frontend_tasks", True) and not _task_touches_frontend(task):
        return {"ran": False, "skipped_reason": "non_frontend_task"}

    inspector_js = AI_TEAM_HOME / "scripts" / "browser_inspect.mjs"
    if not inspector_js.exists():
        return {"ran": False, "skipped_reason": "missing_script"}
    node_bin = shutil.which("node")
    if not node_bin:
        return {"ran": True, "status": "runner_error", "blocking": False, "summary": "未找到 node 命令，跳过浏览器巡检", "evidence_text": "", "screenshots": []}

    task_id = str((task or {}).get("id") or "inspect")
    folder = task_folder(root, task_id) if task else (ai_paths(root)["dir"] / "inspect")
    folder.mkdir(parents=True, exist_ok=True)
    report_path = folder / f"inspect-r{max(1, int(round_no))}.json"
    shot_dir = folder / f"shots-r{max(1, int(round_no))}"

    routes = bi.get("routes") or ["/"]
    if isinstance(routes, str):
        routes = [r.strip() for r in routes.split(",") if r.strip()] or ["/"]
    startup_timeout = max(5, int(bi.get("startup_timeout_s", 25)))
    inspect_timeout = max(10, int(bi.get("timeout_s", 30)))

    spawned: list[subprocess.Popen[str]] = []
    t0 = time.monotonic()
    try:
        # 优先复用用户已启动的本地服务；未启动时才按配置拉起并在结束时彻底关闭进程组
        if not _url_reachable(url, timeout_s=1.5):
            be_cmd = str(bi.get("backend_cmd") or "").strip()
            fe_cmd = str(bi.get("frontend_cmd") or "").strip()
            be_health = str(bi.get("backend_health_url") or "").strip()
            if be_cmd and (not be_health or not _url_reachable(be_health, timeout_s=1.5)):
                p_be = _start_bg_service(be_cmd, root)
                if p_be:
                    spawned.append(p_be)
                if be_health:
                    deadline = time.monotonic() + startup_timeout
                    while time.monotonic() < deadline and not _url_reachable(be_health, timeout_s=1.5):
                        time.sleep(0.6)
            if fe_cmd:
                p_fe = _start_bg_service(fe_cmd, root)
                if p_fe:
                    spawned.append(p_fe)
            deadline = time.monotonic() + startup_timeout
            while time.monotonic() < deadline and not _url_reachable(url, timeout_s=1.5):
                time.sleep(0.6)
            if not _url_reachable(url, timeout_s=2.0):
                msg = f"巡检目标页面无法访问：{url}（等待 {startup_timeout}s 未就绪）"
                return {
                    "ran": True,
                    "status": "fail",
                    "blocking": False,
                    "duration_s": round(time.monotonic() - t0, 1),
                    "summary": msg,
                    "evidence_text": msg,
                    "screenshots": [],
                }

        cmd = [
            node_bin,
            str(inspector_js),
            "--url", url,
            "--routes", ",".join(str(r) for r in routes),
            "--out", str(report_path),
            "--screenshot-dir", str(shot_dir),
            "--project-root", str(root),
            "--timeout-ms", str(inspect_timeout * 1000),
        ]
        proc = subprocess.run(
            cmd,
            cwd=str(root),
            capture_output=True,
            text=True,
            timeout=inspect_timeout + 20,
        )
        report: dict[str, Any] = {}
        if report_path.exists():
            try:
                report = json.loads(report_path.read_text(encoding="utf-8"))
            except Exception:
                report = {}
        if not report:
            try:
                report = json.loads((proc.stdout or "").strip() or "{}")
            except Exception:
                report = {"status": "runner_error", "error": (proc.stderr or proc.stdout or f"exit={proc.returncode}")[:400]}

        short_summary, evidence_text = _format_browser_evidence(report, root)
        st = str(report.get("status") or "runner_error")
        blocking = bool(st == "fail" and bi.get("block_on_runtime_error", True))
        screenshots: list[str] = []
        for r in (report.get("routes") or []):
            sp = str(r.get("screenshot") or "")
            if sp and Path(sp).is_file():
                try:
                    screenshots.append(Path(sp).resolve().relative_to(root.resolve()).as_posix())
                except Exception:
                    screenshots.append(sp)
        return {
            "ran": True,
            "status": st,
            "blocking": blocking,
            "duration_s": round(time.monotonic() - t0, 1),
            "summary": short_summary,
            "evidence_text": evidence_text,
            "report": report,
            "screenshots": screenshots,
        }
    except subprocess.TimeoutExpired:
        return {
            "ran": True,
            "status": "runner_error",
            "blocking": False,
            "duration_s": round(time.monotonic() - t0, 1),
            "summary": f"浏览器巡检超时（>{inspect_timeout + 20}s）",
            "evidence_text": f"浏览器巡检超时（>{inspect_timeout + 20}s）",
            "screenshots": [],
        }
    finally:
        for p in reversed(spawned):
            _stop_bg_service(p)


def l2_review(
    root: Path,
    cfg: dict[str, Any],
    task: dict[str, Any],
    diff_text: str,
    r_note: str = "",
    runtime_evidence: str = "",
) -> tuple[bool, str, str, str, bool, bool]:
    """【L2 内容与效果验收官】在 R 通过代码检查后，审核功能内容与实际效果。
    P1 工单交接：传入上一轮打回账本 + R 简短事实结论（不含 L3 借口）+ 可选 Playwright 真实浏览器运行证据。
    """
    l2_pb = load_role_playbooks("l2", task=task, max_chars=500)
    l2_pb_block = f"\n[前端与体验验收标准]\n{l2_pb}\n" if l2_pb else ""
    proj_lessons = load_memory(root, max_chars=600, task=task)
    lessons_block = f"\n[项目避坑铁律（验收必核，违背须打回）]\n{proj_lessons}\n" if proj_lessons else ""
    spec_ex = str(task.get("spec_excerpt") or "").strip()[:600]
    spec_block = f"\n[接口与契约摘要]\n{spec_ex}\n" if spec_ex else ""
    ledger = format_attempt_ledger(task.get("attempt_history", []))
    ledger_block = f"\n[上一轮打回待核销清单（请先确认这些问题已闭环，不要遗漏）]\n{ledger}\n" if ledger else ""
    r_block = f"\n[R 代码检查 1 行事实结论（仅供参考，请保持独立判断）]\n{r_note[:240]}\n" if r_note else ""
    ev_block = f"\n[真实浏览器运行现场证据（Playwright 无头巡检，0 Token 实测）]\n{runtime_evidence}\n" if runtime_evidence else ""
    prompt = f"""你是产品内容与交付效果验收官（L2 管理层）。
代码质量与单测已经由代码检查员 R 审核通过；你的核心职责是**审核内容、产品效果与易用性**，带领小 AI 做出真正能让人使用且好用的项目。
{l2_pb_block}{spec_block}{lessons_block}{ledger_block}{r_block}{ev_block}
任务：[{task['id']}] {task['title']}
预期效果与验收标准：{task['criteria']}
允许修改的文件：{task['files']}

{diff_text}

验收铁律：
1. **默认只基于上方 Diff 审查**；仅当你怀疑 Diff 引用了不存在的字段/函数时，**最多允许 2~3 次精准核实**，查到即停；严禁反复复核、严禁运行测试/构建、严禁执行 `git log` 翻查旧 commit。
2. 重点判断：本次实现的**功能内容、交互逻辑、输出/错误提示、实际效果**是否与任务预期和项目方向存在偏差？是否真正好用、完整、不敷衍？
3. 若发现与预期效果有偏差，直接打回并给出清晰的产品/内容修正方向。
4. 只输出一个合法 JSON 对象：
{{"approved": true或false, "reason": "具体通过或打回理由（聚焦功能内容与实际效果）", "lesson": "若发现了值得后续任务避坑的环境/架构/产品规则则写1句，否则留空"}}"""

    code, out, err, _ = run_l2_cli(
        cfg, prompt, cwd=root, role="L2-review", task_id=task["id"],
        detail="正在验收内容效果与需求一致度", expect_json="dict",
    )
    who = "L2 内容验收"
    if code != 0 or not out:
        return False, f"{who}调用失败：{trim_failure_log(out, err, 400)}", "", "", False, True
    try:
        approved, reason, handoff, lesson = _parse_review_verdict(out)
    except ValueError as exc:
        return False, f"{who}返回非合法审查 JSON：{exc}", "", "", False, True
    return approved, reason, handoff, lesson, False, False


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
    direct_j = _ollama_direct_json_chat(root, cfg, judge_cmd, prompt, "R-judge", task["id"], "判断连续两次打回是否同一根因")
    if direct_j is not None:
        code, out, _ = direct_j
    else:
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
            if "same_reason" in res and isinstance(res.get("same_reason"), bool):
                same = bool(res["same_reason"])
                why = str(res.get("reason", "")).strip() or ("判定为同一根因" if same else "判定为不同问题")
                return same, why
        except ValueError:
            pass
    return False, "语义判重未返回合法 JSON，保守按不同问题继续"


def kimi_escalate(root: Path, cfg: dict[str, Any], task: dict[str, Any], last_feedback: str) -> str:
    """熔断后由独立终审会话做精简根因诊断，不修改代码，也不消耗 L1 Token。"""
    paths = ai_paths(root)
    spec = paths["spec"].read_text(encoding="utf-8") if paths["spec"].exists() else ""
    ledger = format_attempt_ledger(task.get("attempt_history", []), exclude_latest=bool(last_feedback))
    model_fb = feedback_for_model(root, task, last_feedback) if last_feedback else ""
    prompt = f"""任务 [{task['id']}] {task['title']} 在闭环中连续失败并已熔断。请给出精简根因分析与可直接用于快修的最小修改方案（只诊断，严禁修改任何代码；最多精准查 2~3 个相关文件，严禁反复翻全仓库）。

[🚨 最后一次失败信息]
{model_fb}

[任务约束]
- 允许修改的文件：{task.get('files', [])}
- 验收命令：{task.get('verify_cmd', '')}
{f"{chr(10)}{ledger}{chr(10)}" if ledger else ""}
[规格书硬规范摘要]
{extract_hard_rules(spec, 1200)}"""
    _, advice, err = run_cli(cfg["final_review_cmd"], prompt, cwd=root, role="Kimi-escalate", task_id=task["id"])
    text = advice or err or ""
    print("\n--- [终审熔断建议] ---")
    print(text)
    print("----------------------")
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


def is_protected_branch(branch: str, cfg: Optional[dict[str, Any]] = None) -> bool:
    b = (branch or "").strip()
    protected = set((cfg or {}).get("protected_branches") or ["main", "master"])
    protected.add("HEAD")
    return b in protected


def make_feature_branch_name(scope_goal: str = "") -> str:
    ts = datetime.now().strftime("%Y%m%d-%H%M")
    slug = re.sub(r"[^a-zA-Z0-9]+", "-", (scope_goal or "").lower()).strip("-")[:28]
    return f"aiteam/{ts}-{slug}" if slug else f"aiteam/{ts}"


def _github_web_base(remote_url: str) -> str:
    url = (remote_url or "").strip()
    if not url:
        return ""
    m = re.match(r"^git@github\.com:([^/]+/[^/]+?)(?:\.git)?$", url)
    if m:
        return f"https://github.com/{m.group(1)}"
    m2 = re.match(r"^https?://(?:[^@]+@)?github\.com/([^/]+/[^/]+?)(?:\.git)?/?$", url)
    if m2:
        return f"https://github.com/{m2.group(1)}"
    return ""


def get_github_status(root: Path, cfg: Optional[dict[str, Any]] = None, check_gh_auth: bool = False) -> dict[str, Any]:
    """获取当前 Git 仓库的分支、远端 origin、未推送提交数、GitHub 关联与自动推送配置状态"""
    cfg = cfg or load_config(root)
    _, branch, _ = sh(["git", "rev-parse", "--abbrev-ref", "HEAD"], cwd=root)
    branch = branch.strip()
    _, remote_url, _ = sh(["git", "remote", "get-url", "origin"], cwd=root)
    remote_url = remote_url.strip()
    has_remote = bool(remote_url)
    protected = is_protected_branch(branch, cfg)

    ahead = 0
    behind = 0
    if has_remote and branch and branch != "HEAD":
        up_code, _, _ = sh(["git", "rev-parse", "--abbrev-ref", "--symbolic-full-name", "@{u}"], cwd=root)
        if up_code == 0:
            c2, ab_out, _ = sh(["git", "rev-list", "--left-right", "--count", "@{u}...HEAD"], cwd=root)
            if c2 == 0 and ab_out:
                parts = ab_out.strip().split()
                if len(parts) == 2:
                    behind, ahead = int(parts[0]), int(parts[1])
        else:
            # 远端尚无同名分支，统计相对 HEAD 的总提交数（上限展示）
            c3, cnt_out, _ = sh(["git", "rev-list", "--count", "HEAD"], cwd=root)
            if c3 == 0 and cnt_out.strip().isdigit():
                ahead = int(cnt_out.strip())

    gh_installed = bool(shutil.which("gh"))
    gh_authed: Optional[bool] = None
    if check_gh_auth and gh_installed:
        ac, _, _ = sh(["gh", "auth", "status"], cwd=root)
        gh_authed = (ac == 0)

    state_file = ai_paths(root)["dir"] / "github_state.json"
    last_push: dict[str, Any] = {}
    if state_file.exists():
        try:
            last_push = json.loads(state_file.read_text(encoding="utf-8"))
        except Exception:
            last_push = {}

    web_base = _github_web_base(remote_url)
    compare_url = f"{web_base}/compare/{branch}?expand=1" if (web_base and branch and not protected) else ""
    return {
        "branch": branch,
        "is_protected": protected,
        "protected_branches": list(cfg.get("protected_branches") or ["main", "master"]),
        "has_remote": has_remote,
        "remote_url": remote_url,
        "web_base": web_base,
        "compare_url": compare_url,
        "ahead": ahead,
        "behind": behind,
        "gh_installed": gh_installed,
        "gh_authed": gh_authed,
        "auto_push": bool(cfg.get("github_auto_push", True)),
        "auto_pr": bool(cfg.get("github_auto_pr", False)),
        "last_push": last_push,
    }


def github_link_remote(root: Path, remote_url: str) -> tuple[bool, str]:
    url = (remote_url or "").strip()
    if not url or not re.match(r"^(https?://|git@|ssh://)", url):
        return False, "请输入合法的 Git 远程仓库地址（例如 https://github.com/user/repo.git 或 git@github.com:user/repo.git）"
    c_exist, _, _ = sh(["git", "remote", "get-url", "origin"], cwd=root)
    if c_exist == 0:
        code, out, err = sh(["git", "remote", "set-url", "origin", url], cwd=root)
    else:
        code, out, err = sh(["git", "remote", "add", "origin", url], cwd=root)
    if code != 0:
        return False, f"关联远程仓库失败：{err or out}"
    return True, f"已关联远程仓库 origin -> {url}"


def github_create_repo(root: Path, repo_name: str, private: bool = True, description: str = "") -> tuple[bool, str, str]:
    """使用 gh CLI 一键在 GitHub 创建新仓库并关联 origin（不推送 main 分支）"""
    if not shutil.which("gh"):
        return False, "", "未检测到 GitHub CLI (`gh`)。请先 `brew install gh && gh auth login`，或直接粘贴已有 GitHub 仓库 URL 关联。"
    name = re.sub(r"[^a-zA-Z0-9._/-]+", "-", (repo_name or root.name).strip()).strip("-")
    if not name:
        return False, "", "请提供有效的仓库名称"
    cmd = ["gh", "repo", "create", name, "--private" if private else "--public", "--source", ".", "--remote", "origin"]
    if description.strip():
        cmd += ["--description", description.strip()[:200]]
    code, out, err = sh(cmd, cwd=root)
    if code != 0:
        return False, "", f"创建 GitHub 仓库失败：{err or out}"
    _, remote_url, _ = sh(["git", "remote", "get-url", "origin"], cwd=root)
    return True, remote_url.strip(), f"已创建 GitHub 仓库并关联 origin：{remote_url.strip() or out.strip()}"


def github_create_branch(
    root: Path,
    branch_name: str,
    cfg: Optional[dict[str, Any]] = None,
    allow_protected: bool = False,
) -> tuple[bool, str, str]:
    cfg = cfg or load_config(root)
    name = (branch_name or "").strip() or make_feature_branch_name()
    if is_protected_branch(name, cfg) and not allow_protected:
        return False, "", f"禁止自动创建或切换到受保护主干分支 `{name}`，请使用功能分支名或手动确认。"
    exists_code, _, _ = sh(["git", "show-ref", "--verify", "--quiet", f"refs/heads/{name}"], cwd=root)
    if exists_code == 0:
        code, out, err = sh(["git", "checkout", name], cwd=root)
    else:
        code, out, err = sh(["git", "checkout", "-b", name], cwd=root)
    if code != 0:
        return False, "", f"创建/切换分支 `{name}` 失败：{err or out}"
    return True, name, f"已切换到功能分支 `{name}`"


def github_push_branch(
    root: Path,
    cfg: Optional[dict[str, Any]] = None,
    branch: Optional[str] = None,
    allow_protected: bool = False,
) -> tuple[bool, str, str]:
    """安全推送当前分支到 GitHub origin（自动流程严格禁止推 main/master；仅用户手动二次确认后才允许 allow_protected=True）"""
    cfg = cfg or load_config(root)
    _, cur_branch, _ = sh(["git", "rev-parse", "--abbrev-ref", "HEAD"], cwd=root)
    target = (branch or cur_branch or "").strip()
    if not target or target == "HEAD":
        return False, "", "当前处于 detached HEAD 状态，请先切换到具体分支再推送。"
    if is_protected_branch(target, cfg) and not allow_protected:
        return (
            False,
            "",
            f"安全拦截：禁止自动推送到受保护分支 `{target}`！请先创建功能分支，或手动确认后推送。",
        )
    _, remote_url, _ = sh(["git", "remote", "get-url", "origin"], cwd=root)
    remote_url = remote_url.strip()
    if not remote_url:
        return False, "", "尚未关联 GitHub 远程仓库（origin），请先关联或一键创建仓库。"

    code, out, err = sh(["git", "push", "-u", "origin", target], cwd=root)
    if code != 0:
        return False, "", f"推送分支 `{target}` 失败：{err or out}"

    web_base = _github_web_base(remote_url)
    compare_url = f"{web_base}/compare/{target}?expand=1" if web_base else ""
    state = {
        "ts": now_iso(),
        "branch": target,
        "remote_url": remote_url,
        "compare_url": compare_url,
        "ok": True,
    }
    try:
        paths = ai_paths(root)
        paths["dir"].mkdir(parents=True, exist_ok=True)
        (paths["dir"] / "github_state.json").write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")
    except Exception:
        pass
    debug_log(root, f"GITHUB_PUSH [{target}]", f"remote={remote_url}\ncompare={compare_url}\n{out}\n{err}")
    return True, compare_url, f"已安全推送分支 `{target}` 到 GitHub（origin）" + (f" | PR 链接：{compare_url}" if compare_url else "")


def github_create_pr(
    root: Path,
    cfg: Optional[dict[str, Any]] = None,
    title: str = "",
    body: str = "",
    base: str = "",
) -> tuple[bool, str, str]:
    """推送当前功能分支并使用 gh CLI 创建 Pull Request"""
    cfg = cfg or load_config(root)
    if not shutil.which("gh"):
        return False, "", "未检测到 GitHub CLI (`gh`)，请直接打开 compare 链接在网页创建 PR。"
    ok_push, _, push_msg = github_push_branch(root, cfg)
    if not ok_push:
        return False, "", push_msg

    _, cur_branch, _ = sh(["git", "rev-parse", "--abbrev-ref", "HEAD"], cwd=root)
    cur_branch = cur_branch.strip()
    paths = ai_paths(root)
    done_lines: list[str] = []
    if paths["tasks"].exists():
        try:
            tasks = json.loads(paths["tasks"].read_text(encoding="utf-8"))
            done_lines = [f"- [x] **[{t['id']}]** {t['title']}" for t in tasks if t.get("status") == "done"]
        except Exception:
            pass
    pr_title = (title or "").strip() or f"feat(aiteam): {cur_branch}"
    pr_body = (body or "").strip() or (
        "## AI Team 自动交付摘要\n\n" + ("\n".join(done_lines) if done_lines else "由 AI Team 自动开发并通过门禁与双层审查。")
    )
    cmd = ["gh", "pr", "create", "--title", pr_title, "--body", pr_body, "--head", cur_branch]
    if base.strip():
        cmd += ["--base", base.strip()]
    code, out, err = sh(cmd, cwd=root)
    if code != 0:
        return False, "", f"创建 PR 失败：{err or out}"
    pr_url = (out.strip().splitlines()[-1] if out.strip() else "").strip()
    debug_log(root, f"GITHUB_PR [{cur_branch}]", f"pr_url={pr_url}\n{out}\n{err}")
    return True, pr_url, f"已创建 Pull Request：{pr_url}"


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


def save_checkpoint(
    root: Path,
    task_id: str,
    round_no: int,
    stage: str,
    actor: str = "L3",
    esc_stage: str = "l3_normal",
) -> None:
    """持久化当前运行断点到 .ai/checkpoint.json，用户手动中止后下次启动可从断点无缝续接。"""
    try:
        p = ai_paths(root)["dir"] / "checkpoint.json"
        p.parent.mkdir(parents=True, exist_ok=True)
        data = {
            "task_id": task_id,
            "round": round_no,
            "stage": stage,
            "actor": actor,
            "esc_stage": esc_stage,
            "ts": now_iso(),
        }
        p.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    except Exception:
        pass


def load_checkpoint(root: Path) -> Optional[dict[str, Any]]:
    p = ai_paths(root)["dir"] / "checkpoint.json"
    if not p.exists():
        return None
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) and data.get("task_id") else None
    except Exception:
        return None


def clear_checkpoint(root: Path, only_task: Optional[str] = None) -> None:
    p = ai_paths(root)["dir"] / "checkpoint.json"
    if not p.exists():
        return
    if only_task:
        cur = load_checkpoint(root)
        if cur and cur.get("task_id") != only_task:
            return
    try:
        p.unlink(missing_ok=True)
    except Exception:
        pass


def _build_interrupted_resume_note(root: Path, task_id: str) -> str:
    ws = _workspace_checkpoint(root)
    log_p = task_log_path(root, task_id)
    tail = ""
    if log_p.exists():
        try:
            lines = [ln for ln in log_p.read_text(encoding="utf-8", errors="replace").splitlines() if ln.strip()]
            tail = "\n".join(lines[-15:])[-1200:]
        except Exception:
            tail = ""
    return (
        "【断点续接指令（上次运行被用户手动中止）】\n"
        "工作区已完整保留上次中断前写到一半的代码改动，**严禁从头重写或重复通读无关文件**，"
        "请直接从当前进度继续完成剩余实现并跑通验收命令！\n"
        f"{ws}\n"
        + (f"\n上次中断前最后日志轨迹：\n{tail}\n" if tail else "")
    )


def compute_next_escalation_stage(
    root: Path,
    cfg: dict[str, Any],
    cur_stage: str,
    task_obj: dict[str, Any],
    hist: list[dict[str, Any]],
    judge_fn: Optional[Any] = None,
) -> str:
    """升级状态机（省钱 + 止损并重）：
    - 常规推进（每次打回原因不同、在持续收敛）：
      * 第 1~3 轮：L3 自己写与增量修错（l3_normal）
      * 第 4~5 轮：L2 结合现场 Diff 给出精准修复建议，由常规便宜 L3 落地执行（l2_guide，最多 2 轮）
      * 第 6 轮：L2 亲自下场改代码兜底（l2_takeover）
    - 异常快车道（过程中 L3 连续两轮犯相同根因错误）：
      * 不再原地打转，立即升级 L2 亲自下场接管（l2_takeover）！
    """
    if cur_stage in ("l3_normal", "l2_guide") and len(hist) >= 2:
        prev_e, cur_e = hist[-2], hist[-1]
        fn = judge_fn or judge_same_failure_reason
        same_err, why = fn(root, cfg, task_obj, prev_e, cur_e)
        if same_err:
            print(f"  🚨 [同错止损 -> L2 亲自接管] 连续两轮犯相同错误（{why}），直接交由 L2 亲自下场修复！", flush=True)
            return "l2_takeover"

    if cur_stage == "l3_normal":
        l3_cap = max(3, int(cfg.get("max_retries", 3)))
        if len(hist) >= l3_cap:
            print(f"  [升级 -> L2 出方案] L3 已累计被打回 {len(hist)} 轮（不同报错），第 4~5 轮由 L2 出方案交由常规 L3 执行", flush=True)
            task_obj["l2_guide_rounds"] = 0
            return "l2_guide"
        print(f"  [继续 L3 自修] 第 {len(hist)}/{l3_cap} 次打回（与上轮不同），暂不惊动 L2，交由 L3 继续增量修复", flush=True)
        return "l3_normal"

    if cur_stage == "l2_guide":
        guide_used = int(task_obj.get("l2_guide_rounds", 0)) + 1
        task_obj["l2_guide_rounds"] = guide_used
        if guide_used < 2:
            print(f"  [继续 L2 建议→L3 执行] L2 指导第 {guide_used}/2 轮遇到新问题（非重复错），下一轮继续由 L2 出建议给 L3 修复", flush=True)
            return "l2_guide"
        print("  [升级 -> L2 亲自修复] 已完成 2 轮 L2 指导仍未闭环，第 6 轮由 L2 亲自下场修改代码", flush=True)
        return "l2_takeover"

    if cur_stage == "l2_takeover":
        return "l1_takeover"
    return "l1_takeover"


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

    tasks_preview: list[dict[str, Any]] = json.loads(paths["tasks"].read_text(encoding="utf-8"))
    active_ckpt = load_checkpoint(root)
    ckpt_valid = bool(
        active_ckpt
        and any(t.get("id") == active_ckpt.get("task_id") and t.get("status") != "done" for t in tasks_preview)
        and (not only_task or only_task == active_ckpt.get("task_id"))
    )
    if not ckpt_valid and active_ckpt and not only_task:
        clear_checkpoint(root)
        active_ckpt = None

    if not allow_dirty:
        dirty = get_changed_files(root)
        if dirty:
            if ckpt_valid and active_ckpt:
                print(
                    f"[断点续接] 检测到上次中止任务 [{active_ckpt['task_id']}]（阶段：{active_ckpt.get('stage')}）遗留的工作区改动，自动保留并续跑！",
                    flush=True,
                )
            else:
                preview = ", ".join(rel for _, rel in dirty[:5])
                sys.exit(
                    f"工作区存在未提交改动（{preview} 等 {len(dirty)} 个文件）。\n"
                    "为防止失败回滚误伤你本地代码，请先 commit/stash，或传入 `--allow-dirty`。"
                )

    orig_branch: Optional[str] = None
    active_branch: Optional[str] = None
    if not dry_run:
        _, cur_head_br, _ = sh(["git", "rev-parse", "--abbrev-ref", "HEAD"], cwd=root)
        cur_head_br = cur_head_br.strip()
        if branch is not None:
            target_branch = branch or make_feature_branch_name()
            if is_protected_branch(target_branch, cfg):
                target_branch = make_feature_branch_name()
            orig_branch, active_branch = ensure_feature_branch(root, target_branch)
        elif is_protected_branch(cur_head_br, cfg):
            # 强主干保护：即使未显式传 --branch，若当前位于 main/master，也强制自动切出功能分支！
            target_branch = make_feature_branch_name()
            orig_branch, active_branch = ensure_feature_branch(root, target_branch)
        needed_roles = ["l2", "final_review", "l3"] if no_review else ["l2", "final_review", "r", "l3"]
        cfg = preflight_check_models(root, cfg, needed_roles)

    run_start_iso = now_iso()
    tasks: list[dict[str, Any]] = json.loads(paths["tasks"].read_text(encoding="utf-8"))
    max_total_attempts = max(int(cfg.get("max_retries", 3)), int(cfg.get("max_total_attempts", 6)))
    done_count = 0
    blocked_ids: list[str] = []
    l3_quota_stop_reason = ""

    def _next_escalation_stage(cur_stage: str, task_obj: dict[str, Any], hist: list[dict[str, Any]]) -> str:
        return compute_next_escalation_stage(root, cfg, cur_stage, task_obj, hist)

    for t in tasks:
        if only_task and t["id"] != only_task:
            continue
        if t.get("status") == "done":
            continue
        # 每个任务开始前热加载最新配置，保证网页修改模型/开关无需重启立即生效
        cfg = load_config(root)
        max_total_attempts = max(int(cfg.get("max_retries", 3)), int(cfg.get("max_total_attempts", 6)))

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
        if int(t.get("retries", 0)) >= max_total_attempts:
            print(
                f"  🔄 [自动重启已熔断任务] [{t['id']}] 此前已达最大重试上限 ({t.get('retries')}/{max_total_attempts})，已自动重置重试计数重新推进！",
                flush=True,
            )
            t["retries"] = 0
            t["status"] = "todo"
            t["esc_stage"] = "l3_normal"
            t["l2_guide_rounds"] = 0
            t["attempt_history"] = []
            t.pop("last_feedback", None)
            t.pop("last_feedback_file", None)
            save_tasks(root, tasks)
        feedback: Optional[str] = t.get("last_feedback") or None
        prev_esc = str(t.get("escalation_advice") or "").strip()
        if prev_esc and (not feedback or prev_esc[:80] not in feedback):
            esc_header = f"[上次熔断根因诊断与调整建议（请直接按此方案修复，避免重蹈覆辙）]\n{prev_esc}"
            feedback = f"{esc_header}\n\n{feedback}" if feedback else esc_header
            print(f"  💡 [载入熔断诊断] 已将上次熔断根因诊断注入本轮上下文，供 AI 直接按建议修复。", flush=True)
        last_sig: Optional[str] = None
        t.setdefault("attempt_history", [])
        esc_stage: str = str(t.get("esc_stage") or "l3_normal")
        human_stop_reason: Optional[str] = None
        infra_streak = 0
        resume_ckpt: Optional[dict[str, Any]] = (
            active_ckpt if (active_ckpt and active_ckpt.get("task_id") == t["id"]) else None
        )
        if resume_ckpt:
            active_ckpt = None

        preflight_checked: set[str] = set()
        coordinator_state: dict[str, dict[str, Any]] = {}
        l1_assist_used = False

        while int(t.get("retries", 0)) < max_total_attempts:
            # 每轮开始热加载 .ai/config.json，确保模型切换、A/B 并行与 L1 协助开关即时生效
            cfg = load_config(root)
            max_total_attempts = max(int(cfg.get("max_retries", 3)), int(cfg.get("max_total_attempts", 6)))
            round_no = int(t.get("retries", 0)) + 1
            ckpt_stage = str(resume_ckpt.get("stage") or "") if resume_ckpt else ""
            ckpt_actor = str(resume_ckpt.get("actor") or "L3") if resume_ckpt else "L3"
            resume_ckpt = None  # 仅首轮消费断点

            print(f"  ▶ 第 {round_no}/{max_total_attempts} 轮 [模式: {esc_stage}]" + (f" [断点续接: {ckpt_stage}]" if ckpt_stage else ""), flush=True)
            update_live_state(
                root,
                status="running",
                task_id=t["id"],
                task_title=t["title"],
                stage=ckpt_stage or "l3_code",
                round=round_no,
                max_retries=max_total_attempts,
                parallel_workers=[],
            )

            hit_max_steps = False
            plan_notes = ""
            l3_quota_err = ""
            actor = ckpt_actor if ckpt_stage in ("gates", "r_review", "l2_review") else "L3"
            t_code0 = time.monotonic()
            reset_l3_runs(t["id"])

            skip_coding_for_resume = bool(ckpt_stage in ("gates", "r_review", "l2_review") and get_changed_files(root))
            skip_r_for_resume = bool(skip_coding_for_resume and ckpt_stage == "l2_review")

            if skip_coding_for_resume:
                print(f"  ⏩ [断点续接] 检测到上次中止于 `{ckpt_stage}`，保留工作区代码并跳过重复编码，直接继续！", flush=True)
            else:
                save_checkpoint(root, t["id"], round_no, "l3_code", actor, esc_stage)
                if ckpt_stage == "l3_code":
                    resume_note = _build_interrupted_resume_note(root, t["id"])
                    feedback = (resume_note + "\n\n" + feedback) if feedback else resume_note
                    print("  ⏩ [断点续接] 保留上次写到一半的代码，已注入断点续接指令继续完成编码...", flush=True)

            def _consult_coordinator(issue_text: str) -> tuple[str, str]:
                """只在确定性检查发现异常时调用协调员（每任务限 2 次且同一问题不重复咨询）。
                返回 (outcome, message)：outcome ∈ updated|retry_gate|code_defect|retry_l3|human_needed。"""
                nonlocal feedback
                st = coordinator_state.setdefault(t["id"], {"count": 0, "sigs": []})
                sig_now = hashlib.sha1(issue_text.encode("utf-8")).hexdigest()[:12]
                if sig_now in st["sigs"]:
                    return "human_needed", (
                        "【需人工介入】同一环境/编排问题在协调员处理后仍重复出现（不再循环调用协调员）。"
                        f"上次根因：{issue_text[:200]}"
                    )
                if int(st["count"]) >= 2:
                    return "human_needed", (
                        "【需人工介入】本任务环境/编排问题超过协调员自动处理上限（2 次），"
                        "请人工检查验收命令、依赖与任务编排。"
                    )
                st["count"] = int(st["count"]) + 1
                st["sigs"].append(sig_now)
                print("  🧭 [环境/编排协调员] 确定性检查发现异常，调用独立 Kimi 会话协调（不修改业务代码、不调用 L1）...", flush=True)
                t_c0 = time.monotonic()
                decision = run_coordinator(root, cfg, t, issue_text)
                outcome, msg = apply_coordinator_decision(decision, t, root)
                record_flow_step(
                    root, t["id"], t["title"], round_no, "coordinator", "环境/编排协调员", "Kimi",
                    "ok" if outcome in ("updated", "retry_l3", "code_defect") else ("warn" if outcome == "retry_gate" else "reject"),
                    duration_s=time.monotonic() - t_c0,
                    summary=msg[:240] or "协调员已给出诊断",
                    detail=str(decision.get("summary") or "")[:2000],
                )
                if outcome == "updated":
                    save_tasks(root, tasks)
                    print(f"  🔧 [协调员安全修复任务编排] {msg}", flush=True)
                    feedback = None  # 编排已修正，旧环境错误不再作为 L3 反馈
                    return "updated", msg
                if outcome == "retry_gate":
                    return "retry_gate", msg  # msg = resume_stage
                if outcome in ("retry_l3", "code_defect"):
                    return "code_defect", msg
                return "human_needed", msg

            def _retry_current_gate(resume_stage: str) -> None:
                """保存断点并从当前失败门禁直接续跑：不重新编码、不增加 round_no/retries、保留工作区合法改动。"""
                nonlocal resume_ckpt
                save_checkpoint(root, t["id"], round_no, resume_stage, actor, esc_stage)
                resume_ckpt = {
                    "task_id": t["id"], "round": round_no, "stage": resume_stage,
                    "actor": actor, "esc_stage": esc_stage,
                }

            if not skip_coding_for_resume and t["id"] not in preflight_checked:
                # L3 编码前的确定性可执行性预检（0 Token）：正常任务不增加任何 Kimi 调用。
                preflight_checked.add(t["id"])
                findings = preflight_task_feasibility(root, t, cfg)
                if findings:
                    issue_text = "【编码前确定性可执行性检查发现潜在问题】\n" + "\n".join(
                        f"- [{f['code']}] {f['detail']}" for f in findings
                    )
                    print(f"  🔍 [预检发现 {len(findings)} 个潜在可执行性问题] 仅在发现问题时调用协调员...", flush=True)
                    record_flow_step(
                        root, t["id"], t["title"], round_no, "preflight", "可执行性预检", "local", "warn",
                        summary=f"发现 {len(findings)} 个潜在可执行性问题", detail=issue_text[:2400],
                    )
                    outcome, msg = _consult_coordinator(issue_text)
                    if outcome == "updated":
                        print(f"  🔧 [协调员安全修复任务编排] {msg}", flush=True)
                        # 任务编排已修正，正常进入编码
                    elif outcome == "retry_gate":
                        _retry_current_gate(msg)
                        continue
                    elif outcome == "human_needed":
                        human_stop_reason = msg
                        break
                    # code_defect / retry_l3：协调员认为可按普通任务推进，正常编码

            if skip_coding_for_resume:
                pass
            elif esc_stage == "l2_guide":
                # 第 4~5 轮：上级 L2 结合现场 Diff 给出精准修复方案，交由常规便宜 L3 落地执行（不叠加触发 L3-kimi）
                print(f"  [升级 L2 出方案] 第 {round_no} 轮：请 L2 结合现场 Diff 制定精确修复方案交由常规 L3 执行...", flush=True)
                l2_plan_text, add_files = l2_propose_solution(root, cfg, t, feedback or "请分析前序失败原因")
                if add_files:
                    existing_set = set(t.get("files", []))
                    added = [f for f in add_files if f not in existing_set]
                    if added:
                        t["files"] = list(t.get("files", [])) + added
                        save_tasks(root, tasks)
                        print(f"  [L2 增补白名单] 已安全追加允许修改文件：{added}", flush=True)
                cfg = load_config(root)
                selected_cmd, selected_role, _ = select_l3_cmd(cfg, t, feedback, prefer_standard_l3=True)
                code_model = command_display_name(selected_cmd, cfg, selected_role)
                record_flow_step(root, t["id"], t["title"], round_no, "l3_code", "L2方案→L3执行", code_model, "running", summary="按 L2 方案执行修复中...", detail=l2_plan_text)
                hit_max_steps, plan_notes, l3_quota_err = l3_code(
                    root, cfg, t, feedback, l2_plan=l2_plan_text, prefer_standard_l3=True
                )
                record_flow_step(
                    root, t["id"], t["title"], round_no, "l3_code", "L2方案→L3执行", code_model,
                    "warn" if (hit_max_steps or l3_quota_err) else "ok",
                    duration_s=time.monotonic() - t_code0,
                    summary="L3 额度/余额不足中断，转上级收尾" if l3_quota_err else ("达到步数上限" if hit_max_steps else "已按 L2 方案完成编码"),
                    detail=l3_quota_err or l2_plan_text,
                )
            elif esc_stage == "l2_takeover":
                # 第 6 轮或同错止损 -> 由 L2 亲自下场改代码（L1 绝不改代码）
                actor = "L2"
                code_model = command_display_name(cfg["l2_cmd"], cfg, "L2-fix")
                record_flow_step(root, t["id"], t["title"], round_no, "l3_code", "L2 亲自修复", code_model, "running", summary="L2 亲自下场修改代码...")
                print("  [升级 L2 亲修] L2 亲自下场修改代码（完成后将由独立终审会话复核）...", flush=True)
                l2_ok = l2_direct_fix(root, cfg, t, feedback or "")
                if not l2_ok:
                    human_stop_reason = "L2 亲自修复调用失败（按规范 L1 不直接修改代码以节省 Token），已停止等待人工介入。"
                    record_flow_step(root, t["id"], t["title"], round_no, "l3_code", "L2 亲自修复", code_model, "reject", duration_s=time.monotonic() - t_code0, summary="L2 亲修失败，已停止", outcome="rejected", reject_by="L2 亲自修复", reject_reason=human_stop_reason)
                    break
                record_flow_step(root, t["id"], t["title"], round_no, "l3_code", "L2 亲自修复", code_model, "ok", duration_s=time.monotonic() - t_code0, summary="L2 亲自修复完成，等待门禁与独立终审")
            elif esc_stage == "l1_takeover":
                cfg = load_config(root)
                if cfg.get("enable_l1_assist", False) and not l1_assist_used:
                    l1_assist_used = True
                    l1_model = command_display_name(cfg.get("l1_cmd") or DEFAULT_CONFIG["l1_cmd"], cfg, "L1-assist")
                    print(f"  🧠 [L1 (agy) 协助排错] 已开启 L1 协助开关，正在调用 {l1_model} 制定修复方案...", flush=True)
                    t_l10 = time.monotonic()
                    record_flow_step(root, t["id"], t["title"], round_no, "l1_assist", "L1 (agy) 协助排错", l1_model, "running", summary="正在由 L1 (agy) 诊断报错并出方案...")
                    decision = l1_propose_solution(root, cfg, t, feedback or "")
                    plan_txt = str(decision.get("plan") or "").strip()
                    add_files = decision.get("add_files") or []
                    if decision.get("action") == "retry_l3" and plan_txt:
                        if add_files:
                            existing_set = set(t.get("files", []))
                            added = [f for f in add_files if f not in existing_set]
                            if added:
                                t["files"] = list(t.get("files", [])) + added
                                save_tasks(root, tasks)
                                print(f"  [L1 增补白名单] 已安全追加允许修改文件：{added}", flush=True)
                        record_flow_step(
                            root, t["id"], t["title"], round_no, "l1_assist", "L1 (agy) 协助排错", l1_model, "ok",
                            duration_s=time.monotonic() - t_l10, summary="L1 (agy) 已给出精准修复方案，交由 L3 执行", detail=plan_txt,
                        )
                        cfg = load_config(root)
                        selected_cmd, selected_role, _ = select_l3_cmd(cfg, t, feedback, prefer_standard_l3=True)
                        code_model = command_display_name(selected_cmd, cfg, selected_role)
                        record_flow_step(root, t["id"], t["title"], round_no, "l3_code", "L1方案→L3执行", code_model, "running", summary="按 L1 (agy) 方案执行修复中...", detail=plan_txt)
                        hit_max_steps, plan_notes, l3_quota_err = l3_code(
                            root, cfg, t, feedback, l2_plan=plan_txt, prefer_standard_l3=True
                        )
                        record_flow_step(
                            root, t["id"], t["title"], round_no, "l3_code", "L1方案→L3执行", code_model,
                            "warn" if (hit_max_steps or l3_quota_err) else "ok",
                            duration_s=time.monotonic() - t_code0,
                            summary="L3 额度/余额不足中断，转上级收尾" if l3_quota_err else ("达到步数上限" if hit_max_steps else "已按 L1 方案完成修复"),
                            detail=l3_quota_err or plan_txt,
                        )
                    else:
                        human_stop_reason = f"[L1 · agy 诊断需人工介入]\n{plan_txt or 'L3 与 L2 均未通过，L1 建议人工介入。'}"
                        record_flow_step(
                            root, t["id"], t["title"], round_no, "l1_assist", "L1 (agy) 协助排错", l1_model, "reject",
                            duration_s=time.monotonic() - t_l10, summary="L1 (agy) 判定需人工介入", detail=human_stop_reason,
                            outcome="rejected", reject_by="L1 (agy) 诊断停机", reject_reason=human_stop_reason,
                        )
                        print(f"  🛑 [L1 (agy) 诊断 -> 停止等待人工] {human_stop_reason[:200]}", flush=True)
                        break
                else:
                    # 默认未开启 L1 协助开关：仅由 Kimi 诊断，不消耗 L1 Token。
                    decision = kimi_propose_solution(root, cfg, t, feedback or "")
                    human_stop_reason = decision.get("plan") or "L3 与 L2 均未通过，Kimi 已给出诊断建议，请人类介入。"
                    print(f"  🛑 [Kimi 只诊断不改码 -> 停止等待人工] {human_stop_reason[:200]}", flush=True)
                    break
            else:
                use_parallel = l3_parallel_enabled(cfg, parallel_l3)
                biz_files, test_files = split_task_files(t.get("files", []))
                if use_parallel and round_no == 1 and biz_files and test_files:
                    if _has_explicit_interface_contract(t):
                        hit_max_steps, plan_notes, l3_quota_err = l3_parallel_code(root, cfg, t, round_no, biz_files, test_files, feedback)
                    else:
                        print("  ℹ️ [双 L3 准入保护] 本任务 spec_excerpt 缺少明确接口/字段契约，自动退回单 L3 串行以避免 A/B 盲写接口冲突。", flush=True)
                        sel_cmd, sel_role, sel_cloud = select_l3_cmd(cfg, t, feedback)
                        if sel_role == "L3-kimi":
                            actor = "L2"
                        code_model = command_display_name(sel_cmd, cfg, sel_role) + ("（云端排错）" if sel_cloud else "")
                        l3_label = "L3 排错" if sel_cloud else "L3 编码"
                        record_flow_step(root, t["id"], t["title"], round_no, "l3_code", l3_label, code_model, "running", summary="缺少明确契约，串行编写业务与测试...")
                        hit_max_steps, plan_notes, l3_quota_err = l3_code(root, cfg, t, feedback)
                        record_flow_step(
                            root, t["id"], t["title"], round_no, "l3_code", l3_label, code_model,
                            "warn" if (hit_max_steps or l3_quota_err) else "ok",
                            duration_s=time.monotonic() - t_code0,
                            summary="L3 额度/余额不足中断，转上级收尾" if l3_quota_err else ("达到步数上限提前中止" if hit_max_steps else "编码完成，进入门禁检查"),
                            detail=l3_quota_err,
                        )
                else:
                    sel_cmd, sel_role, sel_cloud = select_l3_cmd(cfg, t, feedback)
                    if sel_role == "L3-kimi":
                        # P0 职责分离：一旦 Kimi 亲自作为 L3-kimi 改码，本轮验收必须切独立终审会话，严禁自写自审！
                        actor = "L2"
                        print("  🔒 [职责分离] 本轮由 L3-kimi 改码，验收将自动转交独立 Kimi 终审会话。", flush=True)
                    code_model = command_display_name(sel_cmd, cfg, sel_role) + ("（云端排错）" if sel_cloud else "")
                    l3_label = "L3 排错" if sel_cloud else "L3 编码"
                    record_flow_step(root, t["id"], t["title"], round_no, "l3_code", l3_label, code_model, "running", summary="云端模型定位并修复上一轮问题..." if sel_cloud else "正在编写与自测代码...")
                    hit_max_steps, plan_notes, l3_quota_err = l3_code(root, cfg, t, feedback)
                    if sel_role == "L3-kimi" and last_l3_run_tag(t["id"]) == "L3-fix":
                        actor = "L3"
                        fb_cmd = list(cfg.get("l3_deepseek_cmd") or cfg.get("l3_retry_cmd") or DEFAULT_CONFIG["l3b_cmd"])
                        code_model = command_display_name(fb_cmd, cfg, "L3-fix") + "（L3-kimi回退）"
                    record_flow_step(
                        root, t["id"], t["title"], round_no, "l3_code", l3_label, code_model,
                        "warn" if (hit_max_steps or l3_quota_err) else "ok",
                        duration_s=time.monotonic() - t_code0,
                        summary="L3 额度/余额不足中断，转上级收尾" if l3_quota_err else ("达到步数上限提前中止" if hit_max_steps else "编码完成，进入门禁检查"),
                        detail=l3_quota_err,
                    )

            # L3 中途因 Token/余额不足中断：仅交由 L2 收尾当前这一个任务（L1 不下场改代码），完成后自动停机不跑下一个任务！
            if l3_quota_err:
                l3_quota_stop_reason = f"L3 ({command_display_name(cfg['l3_cmd'], cfg, 'L3-code')}) 额度/余额不足：{l3_quota_err[:220]}"
                print(
                    f"  ⚠️ [L3 额度耗尽 -> L2 收尾当前任务] {l3_quota_stop_reason}\n"
                    f"     正在交由 L2 接手收尾 [{t['id']}]，本任务结束后将自动停机以节省 Token！",
                    flush=True,
                )
                debug_log(root, f"L3_QUOTA_HANDOFF [{t['id']}] round={round_no}", l3_quota_stop_reason, task_id=t["id"])
                handoff_fb = (
                    "【L3 执行中途因 Token/余额不足中断，请 L2 接手收尾当前任务】\n"
                    "工作区已保留 L3 写到一半的代码改动（请勿无故丢弃已完成部分），请直接补齐剩余实现并确保验收命令全绿通过。\n"
                    f"L3 中断提示：{l3_quota_err}\n"
                    + (f"\n上一轮反馈：\n{feedback}" if feedback else "")
                )
                t_sup0 = time.monotonic()
                l2_ok = l2_direct_fix(root, cfg, t, handoff_fb)
                if not l2_ok:
                    human_stop_reason = f"{l3_quota_stop_reason}\nL2 收尾亦不可用（L1 不参与改码），已停止。"
                    break
                actor = "L2"
                esc_stage = "l2_takeover"
                sup_model = command_display_name(cfg["l2_cmd"], cfg, "L2-fix")
                record_flow_step(
                    root, t["id"], t["title"], round_no, "l3_code", "L2 代为收尾", sup_model, "ok",
                    duration_s=time.monotonic() - t_sup0,
                    summary="L3 额度耗尽，L2 已收尾当前任务（本任务后将自动停机省 Token）",
                    detail=l3_quota_stop_reason,
                )

            # 0 & 1. 全量变更扫描（含 untracked 新文件）+ 零改动拦截 + 越界回滚
            save_checkpoint(root, t["id"], round_no, "gates", actor, esc_stage)
            update_live_state(root, stage="gates", detail="检查文件边界与静态门禁")
            print("  · [门禁 1/3] 检查文件变更与边界...", flush=True)
            changed = get_changed_files(root)
            # 自动清理 AI 在仓库内遗留的未追踪临时草稿文件（如 *.tmp.*、*.tmp、tmp_*），避免无辜连带回滚合法业务代码
            cleaned_temps: list[str] = []
            kept_changed: list[tuple[str, str]] = []
            for xy, rel in changed:
                name_l = Path(rel).name.lower()
                is_untracked = (xy == "??")
                is_temp = (".tmp." in name_l or name_l.endswith(".tmp") or name_l.startswith("tmp_") or name_l.endswith(".bak"))
                if is_untracked and is_temp and not is_allowed_file(rel, t.get("files", [])):
                    try:
                        (root / rel).unlink(missing_ok=True)
                        cleaned_temps.append(rel)
                        continue
                    except Exception:
                        pass
                kept_changed.append((xy, rel))
            if cleaned_temps:
                print(f"  🧹 [自动清理临时文件] 已清理 {len(cleaned_temps)} 个未追踪临时脚本（不回滚合法改动）：{cleaned_temps[:5]}", flush=True)
                changed = kept_changed
            illegal = [rel for _, rel in changed if not is_allowed_file(rel, t.get("files", []))]
            debug_log(
                root,
                f"GATE_BOUNDARY [{t['id']}] round={round_no}",
                f"hit_max_steps={hit_max_steps}\nchanged={changed}\nallowed={t.get('files', [])}\nillegal={illegal}",
                task_id=t["id"],
            )
            dropped_illegal: list[str] = []

            def _fail_round(stage_name: str, sig_val: str, short_summary: str, full_fb: str) -> Optional[str]:
                nonlocal feedback, esc_stage
                raw_fb = full_fb
                if dropped_illegal and stage_name != "boundary":
                    boundary_note = (
                        f"\n\n[边界提醒] 本轮越界修改的 {dropped_illegal} 已被自动回滚；"
                        f"请严禁改动白名单外文件，仅在允许列表 {t.get('files', [])} 内兼容修复。"
                    )
                    full_fb = full_fb + boundary_note
                feedback = full_fb
                feedback_file = write_failure_artifact(root, t["id"], round_no, stage_name, full_fb)
                apply_round_failure(t, round_no, stage_name, sig_val, short_summary, full_fb, feedback_file)
                esc_stage = _next_escalation_stage(esc_stage, t, t["attempt_history"])
                t["esc_stage"] = esc_stage
                save_tasks(root, tasks)
                return workflow_stop_reason(stage_name, raw_fb)

            def _resolve_env_issue(stage_name: str, full_fb: str, category: str) -> str:
                """环境/编排/基础设施失败：完整落盘 + 记录历史，但不增加 L3 失败次数、不推进模型升级；
                交由协调员诊断并只做高置信度安全修复。返回 resolved|gate:<stage>|code|stop。"""
                nonlocal human_stop_reason
                feedback_file = write_failure_artifact(root, t["id"], round_no, stage_name, full_fb)
                record_env_orchestration_failure(
                    t, round_no, stage_name, failure_signature(stage_name, full_fb),
                    full_fb[-200:].replace("\n", " "), full_fb, feedback_file, category,
                )
                save_tasks(root, tasks)
                outcome, msg = _consult_coordinator(full_fb)
                if outcome == "updated":
                    print(f"  🔁 [从当前门禁续跑] 协调员已安全修复编排，保留现有改动并直接重跑门禁（不重复编码、不增加重试次数）...", flush=True)
                    return "resolved"
                if outcome == "retry_gate":
                    return f"gate:{msg}"
                if outcome == "code_defect":
                    return "code"  # 协调员判定为代码缺陷：走正常 L3 修复流程（计入失败次数）
                human_stop_reason = msg
                return "stop"

            if not changed and not t.get("allow_empty_diff", False):
                silence_kind, silence_detail = diagnose_l3_silence(t["id"])
                human_stop_reason = (
                    f"【不规范输出/零改动自动停机 ({silence_kind})】L3 未产生任何代码改动或有效输出，已立即停止以避免无意义的后续检查与循环。\n"
                    + silence_detail
                )
                print(f"  🛑 [零改动/无输出停机 ({silence_kind})] L3 未产生有效改动，已立即停止本任务。", flush=True)
                record_flow_step(
                    root, t["id"], t["title"], round_no, "boundary", "边界检查", "local", "reject",
                    summary=f"L3 无改动/输出异常 ({silence_kind})，已立即停止", detail=silence_detail,
                    outcome="rejected", reject_by="不规范输出停机门禁", reject_reason=human_stop_reason,
                )
                t["retries"] = round_no
                save_tasks(root, tasks)
                break

            if illegal:
                illegal_set = set(illegal)
                illegal_entries = [(xy, rel) for xy, rel in changed if rel in illegal_set]
                legal_entries = [(xy, rel) for xy, rel in changed if rel not in illegal_set]
                # 只精准回滚越界文件，绝不连带销毁白名单内辛苦写好的合法代码！
                rollback_changes(root, illegal_entries)
                if legal_entries:
                    dropped_illegal = list(illegal)
                    changed = legal_entries
                    warn_msg = f"已仅回滚越界文件 {illegal}，保留 {len(legal_entries)} 个白名单合法改动继续执行门禁（节省整轮重跑）"
                    print(f"  🧹 [精准越界清理] {warn_msg}", flush=True)
                    record_flow_step(
                        root, t["id"], t["title"], round_no, "boundary", "边界检查", "local", "warn",
                        summary=f"已自动清回 {len(illegal)} 个越界文件，保留 {len(legal_entries)} 个合法改动继续", detail=warn_msg,
                    )
                else:
                    msg = f"仅改动了白名单外文件：{illegal}（已精准回滚），无合法文件改动，仅允许：{t['files']}"
                    print(f"  [越界拦截] {msg}", flush=True)
                    record_flow_step(
                        root, t["id"], t["title"], round_no, "boundary", "边界检查", "local", "reject",
                        summary=f"仅改了 {len(illegal)} 个越界文件（已回滚）", outcome="rejected", reject_by="文件边界门禁", reject_reason=msg,
                    )
                    _fail_round("boundary", failure_signature("boundary", msg), msg, msg)
                    continue
            else:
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
                    full_log = full_failure_log(lout, lerr)
                    trimmed = trim_failure_log(lout, lerr, 1600)
                    print(f"  [静态检查未通过] 第 {round_no} 次打回...", flush=True)
                    record_flow_step(
                        root, t["id"], t["title"], round_no, "lint", "静态检查", "local", "reject",
                        duration_s=time.monotonic() - t_l0, summary="静态检查未通过", detail=trimmed,
                        outcome="rejected", reject_by="静态检查", reject_reason=trimmed[-500:],
                    )
                    lint_fb = f"静态检查 `{lint_cmd}` 失败：\n{full_log}"
                    env_category = classify_failure(full_log)
                    if env_category in ("environment", "orchestration", "infrastructure"):
                        # 高置信度环境/编排错误：不消耗 L3 重试次数，交由协调员诊断与安全修复。
                        verdict = _resolve_env_issue("lint", lint_fb, env_category)
                        if verdict == "resolved":
                            _retry_current_gate("gates")
                            continue
                        if verdict.startswith("gate:"):
                            _retry_current_gate(verdict.split(":", 1)[1])
                            continue
                        if verdict == "stop":
                            break
                        # verdict == "code"：协调员判定为代码缺陷，走正常 L3 修复流程（计入失败次数）。
                    stop_reason = _fail_round("lint", failure_signature("lint", full_log), full_log[-200:].replace("\n", " "), lint_fb)
                    if stop_reason and env_category not in ("environment", "orchestration", "infrastructure"):
                        human_stop_reason = stop_reason
                        break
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
                    full_log = full_failure_log(vout, verr)
                    trimmed = trim_failure_log(vout, verr, 2200)
                    sig = failure_signature("verify", full_log)
                    print(f"  [测试未通过] 第 {round_no} 次打回 (sig={sig})...", flush=True)
                    record_flow_step(
                        root, t["id"], t["title"], round_no, "verify", "单元测试", "local", "reject",
                        duration_s=time.monotonic() - t_v0, summary=f"测试失败 (sig={sig})", detail=trimmed,
                        outcome="rejected", reject_by="单元测试", reject_reason=trimmed[-600:],
                    )
                    fb = f"验证命令 `{verify_cmd}` 失败：\n{full_log}"
                    if sig == last_sig:
                        fb = "注意：与上一轮报错完全相同，请换一种排查思路！\n" + fb
                    last_sig = sig
                    env_category = classify_failure(full_log)
                    if env_category in ("environment", "orchestration", "infrastructure"):
                        # 高置信度环境/编排错误：不消耗 L3 重试次数，交由协调员诊断与安全修复。
                        verdict = _resolve_env_issue("verify", fb, env_category)
                        if verdict == "resolved":
                            _retry_current_gate("gates")
                            continue
                        if verdict.startswith("gate:"):
                            _retry_current_gate(verdict.split(":", 1)[1])
                            continue
                        if verdict == "stop":
                            break
                        # verdict == "code"：协调员判定为代码缺陷，走正常 L3 修复流程（计入失败次数）。
                    stop_reason = _fail_round("verify", sig, trimmed[-200:].replace("\n", " "), fb)
                    if stop_reason and env_category not in ("environment", "orchestration", "infrastructure"):
                        human_stop_reason = stop_reason
                        break
                    continue
                record_flow_step(root, t["id"], t["title"], round_no, "verify", "单元测试", "local", "ok", duration_s=time.monotonic() - t_v0, summary="全部测试通过")

            # 4. R 初审 -> 终审（热加载最新模型配置，保证中途改模型立刻生效）
            cfg = load_config(root)
            handoff = ""
            lesson = ""
            if not no_review and not t.get("skip_review", False):
                diff_text = get_filtered_diff(root, changed, cfg)
                r_model = command_display_name(cfg["r_cmd"], cfg, "R-review")

                if skip_r_for_resume:
                    r_ok, r_reason = True, "上次已通过 R 代码检查（断点续接直接进入上级验收）"
                    print(f"  ⏩ [断点续接] {r_reason}", flush=True)
                else:
                    save_checkpoint(root, t["id"], round_no, "r_review", actor, esc_stage)
                    update_live_state(root, stage="r_review", detail="代码检查员 R 审查代码中")
                    record_flow_step(root, t["id"], t["title"], round_no, "r_review", "R 代码检查", r_model, "running", summary="正在审查代码质量...")
                    t_r0 = time.monotonic()
                    full_diff_text = get_filtered_diff(root, changed, cfg, truncate=False)
                    r_ok, r_reason, r_invalid = r_code_review(root, cfg, t, full_diff_text)
                    debug_log(
                        root,
                        f"GATE_R_REVIEW [{t['id']}] round={round_no} | approved={r_ok} | invalid={r_invalid} | display={r_model}",
                        r_reason,
                        task_id=t["id"],
                    )
                    if r_invalid:
                        human_stop_reason = r_reason
                        record_flow_step(
                            root, t["id"], t["title"], round_no, "r_review", "R 代码检查", r_model, "reject",
                            duration_s=time.monotonic() - t_r0, summary="R 输出不规范，已立即停止", detail=r_reason,
                            outcome="rejected", reject_by="R 不规范输出停机", reject_reason=r_reason,
                        )
                        t["retries"] = round_no
                        save_tasks(root, tasks)
                        break
                    if not r_ok:
                        print(f"  [R 代码检查打回] {r_reason}", flush=True)
                        record_flow_step(
                            root, t["id"], t["title"], round_no, "r_review", "R 代码检查", r_model, "reject",
                            duration_s=time.monotonic() - t_r0, summary=f"代码检查未通过，打回 {actor}", detail=r_reason,
                            outcome="rejected", reject_by="R 代码检查", reject_reason=r_reason,
                        )
                        stop_reason = _fail_round("r_review", failure_signature("r_review", r_reason), r_reason, f"代码检查员 R 未通过：{r_reason}")
                        if stop_reason:
                            human_stop_reason = stop_reason
                            break
                        continue
                    record_flow_step(
                        root, t["id"], t["title"], round_no, "r_review", "R 代码检查", r_model, "ok",
                        duration_s=time.monotonic() - t_r0, summary=r_reason[:120] or "代码质量通过", detail=r_reason,
                    )

                save_checkpoint(root, t["id"], round_no, "l2_review", actor, esc_stage)
                cfg = load_config(root)

                # 可选：Playwright 无头浏览器实测巡检（0 Token，仅在开启且符合条件时触发）
                runtime_evidence = ""
                inspect_res = run_browser_inspect(root, cfg, t, round_no=round_no)
                if inspect_res.get("ran"):
                    bi_st = str(inspect_res.get("status") or "warn")
                    bi_sum = str(inspect_res.get("summary") or "")
                    bi_ev = str(inspect_res.get("evidence_text") or bi_sum)
                    bi_dur = float(inspect_res.get("duration_s") or 0.0)
                    print(f"  🌐 [Playwright 浏览器巡检] {bi_sum} ({bi_dur}s)", flush=True)
                    debug_log(root, f"GATE_BROWSER_INSPECT [{t['id']}] round={round_no} | status={bi_st}", bi_ev, task_id=t["id"])
                    if inspect_res.get("blocking"):
                        record_flow_step(
                            root, t["id"], t["title"], round_no, "browser_inspect", "浏览器巡检", "Playwright", "reject",
                            duration_s=bi_dur, summary=bi_sum, detail=bi_ev,
                            outcome="rejected", reject_by="浏览器实测巡检", reject_reason=bi_ev,
                        )
                        stop_reason = _fail_round(
                            "browser_inspect",
                            failure_signature("browser_inspect", bi_ev),
                            bi_sum,
                            f"Playwright 浏览器真实运行巡检发现阻断性错误（未消耗 L2 Token，请直接修复）：\n{bi_ev}",
                        )
                        if stop_reason:
                            human_stop_reason = stop_reason
                            break
                        continue
                    record_flow_step(
                        root, t["id"], t["title"], round_no, "browser_inspect", "浏览器巡检", "Playwright",
                        "ok" if bi_st == "ok" else "warn",
                        duration_s=bi_dur, summary=bi_sum, detail=bi_ev,
                    )
                    runtime_evidence = bi_ev

                if actor == "L2":
                    # 职责分离：L2 亲自改的代码，由另一个全新 Kimi 会话独立终审。
                    review_model = command_display_name(cfg["final_review_cmd"], cfg, "Kimi-review")
                    print(f"  [R 代码检查通过] L2 亲自修改的代码 -> 转交独立 Kimi 会话 ({review_model}) 终审...", flush=True)
                    update_live_state(root, stage="l2_review", detail="L2 亲自改码，由 Kimi 独立终审中")
                    record_flow_step(root, t["id"], t["title"], round_no, "l2_review", "Kimi 独立终审", review_model, "running", summary="正在由独立 Kimi 会话审查 L2 代码...")
                    t_rev0 = time.monotonic()
                    ok, reason, handoff, lesson = kimi_review(root, cfg, t, diff_text, runtime_evidence=runtime_evidence)
                    debug_log(root, f"GATE_KIMI_REVIEW [{t['id']}] round={round_no} | approved={ok}", f"reason={reason}\nhandoff={handoff}\nlesson={lesson}", task_id=t["id"])
                    if not ok:
                        print(f"  [Kimi 终审打回] {reason}", flush=True)
                        if lesson:
                            append_memory(root, t["id"], t["title"], "", lesson)
                        record_flow_step(
                            root, t["id"], t["title"], round_no, "l2_review", "Kimi 独立终审", review_model, "reject",
                            duration_s=time.monotonic() - t_rev0, summary="Kimi 终审未通过", detail=reason,
                            outcome="rejected", reject_by="Kimi 独立终审", reject_reason=reason,
                        )
                        stop_reason = _fail_round("kimi_review", failure_signature("kimi_review", reason), reason, f"Kimi 独立终审未通过：{reason}")
                        if stop_reason:
                            human_stop_reason = stop_reason
                            break
                        continue
                    record_flow_step(root, t["id"], t["title"], round_no, "l2_review", "Kimi 独立终审", review_model, "ok", duration_s=time.monotonic() - t_rev0, summary=reason[:120] or "Kimi 终审通过", detail=reason)
                elif actor == "L3":
                    l2_model = command_display_name(cfg["l2_cmd"], cfg, "L2-review")
                    print(f"  [R 代码检查通过] {r_reason[:120]} -> 转交 L2 ({l2_model}) 验收内容与效果...", flush=True)
                    update_live_state(root, stage="l2_review", detail="L2 验收功能内容与效果中")
                    record_flow_step(root, t["id"], t["title"], round_no, "l2_review", "L2 内容验收", l2_model, "running", summary="正在验收功能内容与效果...")
                    t_l20 = time.monotonic()
                    ok, reason, handoff, lesson, _, infra_error = l2_review(root, cfg, t, diff_text, r_note=r_reason, runtime_evidence=runtime_evidence)
                    rev_label = "L2 内容验收"
                    rev_model = l2_model
                    debug_log(
                        root,
                        f"GATE_L2_REVIEW [{t['id']}] round={round_no} | approved={ok} | infra_error={infra_error}",
                        f"reason={reason}\nhandoff={handoff}\nlesson={lesson}",
                        task_id=t["id"],
                    )
                    if infra_error:
                        human_stop_reason = f"{rev_label}输出不规范或调用失败（非合法审查 JSON / 无输出），已立即停止本任务：\n{reason}"
                        print(f"  🛑 [验收输出不规范停机] {human_stop_reason[:240]}", flush=True)
                        record_flow_step(
                            root, t["id"], t["title"], round_no, "l2_review", rev_label, rev_model, "reject",
                            duration_s=time.monotonic() - t_l20, summary="验收输出不规范，已立即停止", detail=reason,
                            outcome="rejected", reject_by="验收不规范输出停机", reject_reason=human_stop_reason,
                        )
                        t["retries"] = round_no
                        save_tasks(root, tasks)
                        break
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
                        stop_reason = _fail_round("l2_review", failure_signature("l2_review", reason), reason, f"{rev_label}未通过：{reason}")
                        if stop_reason:
                            human_stop_reason = stop_reason
                            break
                        continue
                    else:
                        record_flow_step(
                            root, t["id"], t["title"], round_no, "l2_review", rev_label, rev_model, "ok",
                            duration_s=time.monotonic() - t_l20, summary=reason[:120] or "内容与效果通过", detail=reason,
                        )
                else:
                    # 未知执行者不得绕过终审，更不能自动转成 L1 签收。
                    human_stop_reason = f"未知代码执行者 `{actor}`，已停止以避免绕过独立终审。"
                    print(f"  🛑 [终审停机] {human_stop_reason}", flush=True)
                    break

            # 5. 提交代码 + 写入共享记忆
            update_live_state(root, stage="commit", detail="正在提交代码并同步共享记忆")
            committed = stage_and_commit(root, changed, f"feat({t['id']}): {t['title']}")
            if not committed:
                print(f"  [提示] [{t['id']}] 没有需要提交的文件改动。")
            t["status"] = "done"
            t.pop("last_feedback", None)
            t.pop("last_feedback_file", None)
            t.pop("esc_stage", None)
            t.pop("l2_guide_rounds", None)
            t.pop("escalation_advice", None)
            save_tasks(root, tasks)
            clear_checkpoint(root, only_task=t["id"])
            append_memory(root, t["id"], t["title"], handoff or f"由 {actor} 完成并通过校验", lesson)
            record_flow_step(
                root, t["id"], t["title"], round_no, "commit", "提交入库", "git", "ok",
                summary=f"已提交 {len(changed)} 个文件并沉淀记忆（执行者：{actor}）", task_status="done", outcome="passed",
            )
            done_count += 1
            print(f"<<< [{t['id']}] 验收通过并已提交（最终完成者：{actor}）！")
            break

        if t.get("status") != "done":
            cfg = load_config(root)
            t["status"] = "blocked"
            blocked_ids.append(t["id"])
            save_tasks(root, tasks)
            if human_stop_reason:
                advice = human_stop_reason
            elif cfg.get("enable_l1_assist", False):
                advice = l1_escalate(root, cfg, t, feedback or "未知失败")
            else:
                advice = kimi_escalate(root, cfg, t, feedback or "未知失败")
            t["escalation_advice"] = (advice or "")[:2500]
            save_tasks(root, tasks)
            log_file = debug_log(root, f"TASK_BLOCKED [{t['id']}]", advice, task_id=t["id"])
            record_flow_step(
                root, t["id"], t["title"], 0, task_status="blocked", escalation_advice=advice,
            )
            notify_macos(cfg, "AI Team 需要人工介入", f"[{t['id']}] {t['title']} 已达救援上限或需人类拍板")
            if continue_on_block:
                leftover = get_changed_files(root)
                if leftover:
                    patch_file = task_folder(root, t["id"]) / "blocked.patch"
                    patch_file.write_text(get_filtered_diff(root, leftover, cfg, truncate=False), encoding="utf-8")
                    rollback_changes(root, leftover)
                    print(f"  [工作区已清理] {t['id']} 未通过改动已备份至 {patch_file.relative_to(root)}", flush=True)
                print(f"!!! [{t['id']}] 已标记 blocked 并跳过，继续执行其他无冲突任务（日志：{log_file}）...", flush=True)
                continue
            print_report(root, since_iso=run_start_iso, header="本次执行简报（已停机待介入）")
            clear_live_state(root)
            sys.exit(f"!!! [{t['id']}] 经三级救援仍需人工介入，详细日志见 {log_file} !!!")

        if l3_quota_stop_reason:
            print(
                f"\n🛑 [省 Token 自动停机] 当前任务 [{t['id']}] 已由上级收尾完成。\n"
                f"   原因：{l3_quota_stop_reason}\n"
                "   为避免高阶模型（L2/L1）消耗过多 Token，已自动暂停后续任务！请充值/补充 L3 额度后重新执行 `aiteam exec`。",
                flush=True,
            )
            debug_log(root, f"AUTO_STOP_L3_QUOTA [{t['id']}]", l3_quota_stop_reason, task_id=t["id"])
            notify_macos(cfg, "AI Team 已自动停机省 Token", f"[{t['id']}] 已由上级收尾，L3 欠费已暂停后续任务")
            break

    if not dry_run:
        clear_live_state(root)
        print_report(root, since_iso=run_start_iso, header="本次执行简报")
        if active_branch and orig_branch and active_branch != orig_branch:
            print(f"[分支提示] 本次改动已隔离在 `{active_branch}`，体验满意后执行 `git checkout {orig_branch} && git merge {active_branch}`。")

        # 全部 Task 均已完成且未触发熔断/欠费停机时，自动安全推送当前功能分支到 GitHub（严格禁止推 main）
        all_tasks_done = bool(tasks) and all(t.get("status") == "done" for t in tasks)
        if all_tasks_done and done_count > 0 and not blocked_ids and not l3_quota_stop_reason and cfg.get("github_auto_push", True):
            gh_st = get_github_status(root, cfg)
            if gh_st["has_remote"] and not gh_st["is_protected"]:
                print(f"\n☁️ [GitHub 自动传输] 全部 {len(tasks)} 个任务均已完成，正在推送分支 `{gh_st['branch']}` 到云端...", flush=True)
                ok_push, compare_url, push_msg = github_push_branch(root, cfg)
                print(f"  {'✓' if ok_push else '⚠️'} {push_msg}", flush=True)
                if ok_push and cfg.get("github_auto_pr", False) and gh_st["gh_installed"]:
                    ok_pr, pr_url, pr_msg = github_create_pr(root, cfg)
                    print(f"  {'✓' if ok_pr else '⚠️'} {pr_msg}", flush=True)
            elif not gh_st["has_remote"]:
                print("\n[GitHub 提示] 全部任务已完成，但当前仓库尚未关联远程 origin。可在控制台顶部「GitHub 云端」一键关联或创建仓库。", flush=True)

        summary_msg = f"完成 {done_count} 个任务" + (f"，熔断 {len(blocked_ids)} 个({','.join(blocked_ids)})" if blocked_ids else "")
        notify_macos(cfg, "AI Team 执行完成", f"{root.name}：{summary_msg}")


def _mark_linked_task_done(root: Path, task_id: str, lesson: str = "") -> bool:
    """将关联任务在 .ai/tasks.json 中同步标记为 done 并清理残留阻塞字段与断点。"""
    tasks_p = ai_paths(root)["tasks"]
    if not tasks_p.exists():
        return False
    try:
        all_tasks = json.loads(tasks_p.read_text(encoding="utf-8"))
    except Exception:
        return False
    updated = False
    title = task_id
    for item in all_tasks:
        if str(item.get("id") or "") == task_id:
            item["status"] = "done"
            item.pop("last_feedback", None)
            item.pop("last_feedback_file", None)
            item.pop("esc_stage", None)
            item.pop("l2_guide_rounds", None)
            item.pop("escalation_advice", None)
            title = str(item.get("title") or task_id)
            updated = True
            break
    if updated:
        save_tasks(root, all_tasks)
        clear_checkpoint(root, only_task=task_id)
        if lesson:
            append_memory(root, task_id, title, "", lesson)
    return updated


def quick_fix(
    root: Path,
    goal: str,
    files: Optional[list[str]] = None,
    verify_cmd_override: Optional[str] = None,
    no_review: bool = False,
    no_commit: bool = False,
    allow_dirty: bool = False,
    for_task: Optional[str] = None,
) -> None:
    """轻量快修模式：支持独立快修，或通过 --for-task 绑定任务（快修完自动交由 L2 验收并同步标记该任务 done）。"""
    cfg = ensure_initialized(root)
    if not allow_dirty:
        dirty = get_changed_files(root)
        if dirty:
            preview = ", ".join(rel for _, rel in dirty[:5])
            sys.exit(f"工作区存在未提交改动（{preview} 等 {len(dirty)} 个文件），请先 commit/stash 或传 `--allow-dirty`。")

    linked_task: Optional[dict[str, Any]] = None
    linked_tid = str(for_task or "").strip()
    if linked_tid:
        tasks_p = ai_paths(root)["tasks"]
        if tasks_p.exists():
            try:
                all_tasks = json.loads(tasks_p.read_text(encoding="utf-8"))
                linked_task = next((x for x in all_tasks if str(x.get("id") or "") == linked_tid), None)
            except Exception:
                linked_task = None
        if linked_task is None:
            print(f"  ⚠️ [提示] 未在 tasks.json 中找到关联任务 `{linked_tid}`，将按独立 Quick 快修执行。", flush=True)
            linked_tid = ""

    if no_review:
        needed_roles = ["l3"]
    elif linked_task is not None:
        needed_roles = ["l3", "r", "l2"]
    else:
        needed_roles = ["l3", "r"]
    cfg = preflight_check_models(root, cfg, needed_roles)
    # Quick 轻量快修固定使用云端 DeepSeek（速度更快，不走慢速本地 Ollama）
    quick_cfg = dict(cfg)
    quick_cfg["l3_mode"] = "cloud"
    quick_ds = cfg.get("l3_deepseek_cmd") or cfg.get("l3_retry_cmd") or cfg.get("l3b_cmd") or DEFAULT_CONFIG["l3b_cmd"]
    quick_cfg["l3_deepseek_cmd"] = list(quick_ds)
    quick_cfg["l3_cmd"] = list(quick_ds)
    quick_cfg["l3_max_steps"] = int(cfg.get("quick_max_steps", 25))
    cfg = quick_cfg

    if linked_task is not None:
        verify_cmd = (
            verify_cmd_override
            if (verify_cmd_override is not None and verify_cmd_override.strip())
            else str(linked_task.get("verify_cmd") or cfg.get("verify_cmd", ""))
        ).strip()
        allowed_files = files if files else list(linked_task.get("files") or [])
        flow_tid = str(linked_task["id"])
        task: dict[str, Any] = {
            "id": flow_tid,
            "title": str(linked_task.get("title") or goal[:60]),
            "criteria": str(linked_task.get("criteria") or goal),
            "files": allowed_files if allowed_files else ["*"],
            "context_files": list(linked_task.get("context_files") or allowed_files),
            "spec_excerpt": str(linked_task.get("spec_excerpt") or "轻量快修任务：最小改动直击根因，严禁无关重构或修改 .ai/ 目录。"),
            "verify_cmd": verify_cmd,
            "attempt_history": [],
        }
        print(f"\n>>> [Quick 关联快修 · {flow_tid}] {task['title']}（修完后将自动交由 L2 验收并同步任务完成）")
        feedback: Optional[str] = f"[本次快修明确指令（请直接按此最小精准修复）]\n{goal}"
    else:
        verify_cmd = (verify_cmd_override if verify_cmd_override is not None else cfg.get("verify_cmd", "")).strip()
        allowed_files = files or []
        flow_tid = "quick"
        task = {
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
        feedback = None

    max_retries = max(2, int(cfg.get("max_retries", 3)))
    run_start_iso = now_iso()

    for round_no in range(1, max_retries + 1):
        live_cfg = load_config(root)
        quick_ds = live_cfg.get("l3_deepseek_cmd") or live_cfg.get("l3_retry_cmd") or live_cfg.get("l3b_cmd") or DEFAULT_CONFIG["l3b_cmd"]
        live_cfg["l3_mode"] = "cloud"
        live_cfg["l3_deepseek_cmd"] = list(quick_ds)
        live_cfg["l3_cmd"] = list(quick_ds)
        live_cfg["l3_max_steps"] = int(live_cfg.get("quick_max_steps", 25))
        cfg = live_cfg
        print(f"  ▶ 第 {round_no}/{max_retries} 轮", flush=True)
        update_live_state(root, status="running", task_id=flow_tid, task_title=task["title"], stage="l3_code", round=round_no, max_retries=max_retries)
        task["retries"] = round_no - 1
        selected_cmd, selected_role, _ = select_l3_cmd(cfg, task, feedback, prefer_standard_l3=True)
        code_model = command_display_name(selected_cmd, cfg, selected_role)
        record_flow_step(root, flow_tid, task["title"], round_no, "l3_code", "Quick 快修编码", code_model, "running", summary="Quick 快修编码中...")
        t_c0 = time.monotonic()
        actor = "L3"
        hit_max_steps, plan_notes, qerr = l3_code(root, cfg, task, feedback, prefer_standard_l3=True)
        if qerr:
            actor = "L2"
            print(f"  ⚠️ [Quick L3 额度不足 -> 上级收尾] {qerr}", flush=True)
            l2_direct_fix(root, cfg, task, f"L3 执行中途因额度/余额不足中断，请接手收尾完成本次快修：\n{feedback or goal}")
        record_flow_step(
            root, flow_tid, task["title"], round_no, "l3_code", "Quick 快修编码", code_model,
            "warn" if (hit_max_steps or qerr) else "ok",
            duration_s=time.monotonic() - t_c0,
            summary="达到步数上限" if hit_max_steps else ("L3 额度不足已由上级收尾" if qerr else "编码完成"),
        )
        changed = get_changed_files(root)
        debug_log(root, f"QUICK_BOUNDARY round={round_no}", f"changed={changed}\nallowed={allowed_files}", task_id=flow_tid)

        if not changed:
            msg = "Quick 未修改任何文件或输出异常，已立即停止。" + (f"\n{plan_notes}" if plan_notes else "")
            print(f"  🛑 [Quick 零改动停机] {msg}", flush=True)
            record_flow_step(root, flow_tid, task["title"], round_no, "boundary", "边界检查", "local", "reject", summary="零改动停机", outcome="rejected", reject_by="零改动停机门禁", reject_reason=msg)
            break

        if allowed_files:
            illegal = [rel for _, rel in changed if not is_allowed_file(rel, allowed_files)]
            if illegal:
                illegal_set = set(illegal)
                illegal_entries = [(xy, rel) for xy, rel in changed if rel in illegal_set]
                legal_entries = [(xy, rel) for xy, rel in changed if rel not in illegal_set]
                rollback_changes(root, illegal_entries)
                if legal_entries:
                    changed = legal_entries
                    print(f"  🧹 [Quick 精准越界清理] 已仅回滚越界文件 {illegal}，保留 {len(legal_entries)} 个合法改动继续验证", flush=True)
                else:
                    msg = f"越界修改了 {illegal}，仅允许修改 {allowed_files}"
                    print(f"  [越界拦截] {msg}", flush=True)
                    record_flow_step(root, flow_tid, task["title"], round_no, "boundary", "边界检查", "local", "reject", summary="越界修改已回滚", outcome="rejected", reject_by="文件边界门禁", reject_reason=msg)
                    feedback = msg
                    feedback_file = write_failure_artifact(root, flow_tid, round_no, "boundary", msg)
                    task["last_feedback_file"] = feedback_file
                    task["attempt_history"].append({"round": round_no, "stage": "boundary", "summary": msg[:200], "reason": msg, "feedback_file": feedback_file})
                    continue

        record_flow_step(root, flow_tid, task["title"], round_no, "boundary", "边界检查", "local", "ok", summary=f"通过（改动 {len(changed)} 个文件）")

        if verify_cmd:
            update_live_state(root, stage="gates", detail="运行 Quick 验证命令")
            print(f"  · 运行验证：{verify_cmd}", flush=True)
            t_v0 = time.monotonic()
            vcode, vout, verr = sh(verify_cmd, cwd=root, shell=True)
            debug_log(root, f"QUICK_VERIFY round={round_no} | code={vcode}", f"{vout}\n{verr}", task_id=flow_tid)
            if vcode != 0:
                full_log = full_failure_log(vout, verr)
                trimmed = trim_failure_log(vout, verr, 2000)
                print(f"  [验证未通过] 第 {round_no} 次打回...", flush=True)
                record_flow_step(root, flow_tid, task["title"], round_no, "verify", "单元测试", "local", "reject", duration_s=time.monotonic() - t_v0, summary="测试未通过", detail=trimmed, outcome="rejected", reject_by="单元测试", reject_reason=trimmed[-600:])
                feedback = f"验证命令 `{verify_cmd}` 失败：\n{full_log}"
                feedback_file = write_failure_artifact(root, flow_tid, round_no, "verify", feedback)
                task["last_feedback_file"] = feedback_file
                task["attempt_history"].append({"round": round_no, "stage": "verify", "summary": full_log[-180:].replace("\n", " "), "reason": feedback, "feedback_file": feedback_file})
                stop_reason = workflow_stop_reason("verify", feedback)
                if stop_reason:
                    print(f"  🛑 [Quick 环境/编排停机] {stop_reason}", flush=True)
                    break
                continue
            record_flow_step(root, flow_tid, task["title"], round_no, "verify", "单元测试", "local", "ok", duration_s=time.monotonic() - t_v0, summary="全部测试通过")

        lesson = ""
        if not no_review:
            update_live_state(root, stage="r_review", detail="代码检查员 R 审查代码中")
            r_model = command_display_name(cfg["r_cmd"], cfg, "R-review")
            record_flow_step(root, flow_tid, task["title"], round_no, "r_review", "R 代码检查", r_model, "running", summary="正在审查代码质量...")
            t_r0 = time.monotonic()
            diff_text = get_filtered_diff(root, changed, cfg)
            full_diff_text = get_filtered_diff(root, changed, cfg, truncate=False)
            r_ok, r_reason, r_invalid = r_code_review(root, cfg, task, full_diff_text)
            debug_log(root, f"QUICK_R_REVIEW round={round_no} | approved={r_ok} | invalid={r_invalid} | display={r_model}", r_reason, task_id=flow_tid)
            if r_invalid:
                print(f"  🛑 [Quick R 输出不规范停机] {r_reason}", flush=True)
                record_flow_step(root, flow_tid, task["title"], round_no, "r_review", "R 代码检查", r_model, "reject", duration_s=time.monotonic() - t_r0, summary="R 输出不规范停机", detail=r_reason, outcome="rejected", reject_by="R 不规范输出停机", reject_reason=r_reason)
                break
            if not r_ok:
                print(f"  [R 代码检查打回] {r_reason}", flush=True)
                record_flow_step(root, flow_tid, task["title"], round_no, "r_review", "R 代码检查", r_model, "reject", duration_s=time.monotonic() - t_r0, summary="代码检查未通过", detail=r_reason, outcome="rejected", reject_by="R 代码检查", reject_reason=r_reason)
                feedback = f"代码检查员 R 未通过：{r_reason}"
                feedback_file = write_failure_artifact(root, flow_tid, round_no, "r_review", feedback)
                task["last_feedback_file"] = feedback_file
                task["attempt_history"].append({"round": round_no, "stage": "r_review", "summary": r_reason[:200], "reason": feedback, "feedback_file": feedback_file})
                stop_reason = workflow_stop_reason("r_review", feedback)
                if stop_reason:
                    print(f"  🛑 [Quick 编排冲突停机] {stop_reason}", flush=True)
                    break
                continue
            record_flow_step(root, flow_tid, task["title"], round_no, "r_review", "R 代码检查", r_model, "ok", duration_s=time.monotonic() - t_r0, summary=r_reason[:120] or "代码检查通过", detail=r_reason)
            print(f"  [R 代码检查通过] {r_reason[:120]}", flush=True)

            # 绑定任务（--for-task）时：R 通过后必须再由任务验收官（L2 / 独立终审）对照原任务验收标准终审通过，才同步标记该任务 done！
            if linked_task is not None:
                cfg = load_config(root)
                runtime_evidence = ""
                bi_res = run_browser_inspect(root, cfg, task, round_no)
                if not bi_res.get("skipped"):
                    runtime_evidence = str(bi_res.get("evidence_text") or "")
                update_live_state(root, stage="l2_review", detail=f"快修完成，交由验收官核验 [{flow_tid}] 验收标准")
                t_l20 = time.monotonic()
                if actor == "L2":
                    rev_model = command_display_name(cfg["final_review_cmd"], cfg, "Kimi-review")
                    rev_label = "独立终审"
                    record_flow_step(root, flow_tid, task["title"], round_no, "l2_review", rev_label, rev_model, "running", summary="正在对照原任务验收标准复核快修改动...")
                    ok_l2, l2_reason, _, lesson = kimi_review(root, cfg, task, diff_text, runtime_evidence=runtime_evidence)
                    infra_err = False
                else:
                    rev_model = command_display_name(cfg["l2_cmd"], cfg, "L2-review")
                    rev_label = "L2 任务验收"
                    record_flow_step(root, flow_tid, task["title"], round_no, "l2_review", rev_label, rev_model, "running", summary="正在对照原任务验收标准验收快修效果...")
                    ok_l2, l2_reason, _, lesson, _, infra_err = l2_review(root, cfg, task, diff_text, r_note=r_reason, runtime_evidence=runtime_evidence)
                debug_log(root, f"QUICK_L2_REVIEW [{flow_tid}] round={round_no} | approved={ok_l2}", f"reason={l2_reason}\nlesson={lesson}", task_id=flow_tid)
                if infra_err:
                    print(f"  🛑 [{rev_label}输出不规范停机] {l2_reason}", flush=True)
                    record_flow_step(root, flow_tid, task["title"], round_no, "l2_review", rev_label, rev_model, "reject", duration_s=time.monotonic() - t_l20, summary="验收输出不规范停机", detail=l2_reason, outcome="rejected", reject_by=f"{rev_label}异常", reject_reason=l2_reason)
                    break
                if not ok_l2:
                    print(f"  [{rev_label}打回] {l2_reason}", flush=True)
                    if lesson:
                        append_memory(root, flow_tid, task["title"], "", lesson)
                    record_flow_step(root, flow_tid, task["title"], round_no, "l2_review", rev_label, rev_model, "reject", duration_s=time.monotonic() - t_l20, summary="任务验收未通过，继续快修", detail=l2_reason, outcome="rejected", reject_by=rev_label, reject_reason=l2_reason)
                    feedback = f"{rev_label}未通过：{l2_reason}"
                    feedback_file = write_failure_artifact(root, flow_tid, round_no, "l2_review", feedback)
                    task["last_feedback_file"] = feedback_file
                    task["attempt_history"].append({"round": round_no, "stage": "l2_review", "summary": l2_reason[:200], "reason": feedback, "feedback_file": feedback_file})
                    continue
                record_flow_step(root, flow_tid, task["title"], round_no, "l2_review", rev_label, rev_model, "ok", duration_s=time.monotonic() - t_l20, summary=l2_reason[:120] or "任务验收通过", detail=l2_reason)
                print(f"  ✅ [{rev_label}通过] {l2_reason[:120]}", flush=True)

        if not no_commit:
            commit_msg = f"feat({flow_tid}): {task['title']} (quick-fix)" if linked_task is not None else f"fix(quick): {goal[:60]}"
            stage_and_commit(root, changed, commit_msg)
            print(f"<<< [Quick 快修] 验证通过并已提交{'，正在同步任务完成状态' if linked_task is not None else ''}！")
        else:
            print("<<< [Quick 快修] 验证通过（已按 --no-commit 保留在工作区未提交）。")

        if linked_task is not None:
            _mark_linked_task_done(root, flow_tid, lesson=lesson)
            print(f"✅ [任务进度已同步] [{flow_tid}] {task['title']} 已自动标记为 done，下游依赖任务已解锁！", flush=True)

        record_flow_step(
            root, flow_tid, task["title"], round_no, "commit",
            "提交并完成任务" if linked_task is not None else ("提交入库" if not no_commit else "完成"),
            "git", "ok",
            summary=f"快修验收通过并已同步 {flow_tid} 为 done（{len(changed)} 个文件）" if linked_task is not None else f"快修通过（{len(changed)} 个文件）",
            task_status="done", outcome="passed",
        )
        clear_live_state(root)
        print_report(root, since_iso=run_start_iso, header="Quick 快修简报")
        notify_macos(cfg, "AI Team 快修并验收完成" if linked_task is not None else "AI Team 快修完成", f"{root.name}：{flow_tid if linked_task is not None else goal[:50]}")
        return

    clear_live_state(root)
    record_flow_step(root, flow_tid, task["title"], 0, task_status="blocked")
    print_report(root, since_iso=run_start_iso, header="Quick 快修简报（未通过）")
    notify_macos(cfg, "AI Team 快修失败", f"{root.name}：{flow_tid if linked_task is not None else goal[:50]}")
    sys.exit(f"!!! [Quick 快修] 连续 {max_retries} 轮未通过，详情见 {task_log_path(root, flow_tid)} !!!")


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
    ensure_initialized(root)
    mem_file = ai_paths(root)["memory"]
    text = mem_file.read_text(encoding="utf-8") if mem_file.exists() else ""
    if not compact:
        print(text or "(空)")
        return
    lessons = parse_project_lessons(text)
    final_list = save_project_lessons(root, lessons)
    new_len = len(mem_file.read_text(encoding="utf-8"))
    print(f"已 0-Token 自动清理去重 {mem_file}（保留 {len(final_list)}/{MAX_PROJECT_LESSONS} 条项目避坑铁律，{len(text)} -> {new_len} 字符）。")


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

    p_plan = sub.add_parser("plan", parents=[sub_common], help="L2 智能规划任务（已有清单时自动按需求判断增/删/改；首次或 --fresh 从零拆解）")
    p_plan.add_argument("scope", help="自然语言需求（如：新增某功能 / 删除 T35a-2 / 拆分 T17 / 修改验收标准）")
    p_plan.add_argument("--append", action="store_true", help="（兼容参数，默认已自动智能增量规划）")
    p_plan.add_argument("--replan", action="store_true", help="（兼容参数，默认已自动智能增量规划）")
    p_plan.add_argument("--fresh", action="store_true", help="归档旧任务表并按蓝图从零全新拆解")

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
    p_quick.add_argument("--for-task", dest="for_task", default=None, help="可选：绑定任务 ID；快修通过 R 后自动交由 L2 验收并同步标记该任务为 done")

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

    p_gh = sub.add_parser("github", parents=[sub_common], help="GitHub 云端仓库关联、分支隔离、安全推送与 PR 管理")
    p_gh.add_argument("action", choices=["status", "link", "create", "branch", "push", "pr"], help="执行动作")
    p_gh.add_argument("value", nargs="?", default="", help="仓库 URL / 仓库名 / 分支名 / PR 标题")
    p_gh.add_argument("--public", action="store_true", help="创建公开仓库（默认私有）")
    p_gh.add_argument("--allow-main", action="store_true", help="手动确认允许推送受保护主干分支 (main/master)")

    p_ui = sub.add_parser("ui", parents=[sub_common], help="启动零依赖本地可视化控制台（不影响命令行使用）")
    p_ui.add_argument("--host", default="127.0.0.1", help="监听地址（默认 127.0.0.1）")
    p_ui.add_argument("--port", type=int, default=8765, help="监听端口（默认 8765）")
    p_ui.add_argument("--no-open", action="store_true", help="启动时不自动打开浏览器")

    return parser


def _dispatch_command(args: argparse.Namespace, root: Path) -> None:
    if args.command == "init":
        cfg = ensure_initialized(root, force_config=args.force)
        print(f"已初始化 {root / '.ai'} | 技术栈={cfg.get('stacks')} | verify='{cfg.get('verify_cmd')}'")
    elif args.command == "spec":
        if not args.refine and not args.goal:
            sys.exit('请提供项目想法，例如：aiteam spec "我想做一个..."，或使用 --refine "修改意见"。')
        l1_spec(root, args.goal, one_shot=args.one_shot, refine=args.refine)
    elif args.command == "plan":
        l2_plan(root, args.scope, append=args.append, replan=args.replan, fresh=getattr(args, "fresh", False))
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
            for_task=args.for_task,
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
    elif args.command == "github":
        cfg = ensure_initialized(root)
        act = args.action
        if act == "status":
            st = get_github_status(root, cfg, check_gh_auth=True)
            print(json.dumps(st, ensure_ascii=False, indent=2))
        elif act == "link":
            ok, msg = github_link_remote(root, args.value)
            if not ok:
                sys.exit(msg)
            print(msg)
        elif act == "create":
            ok, _, msg = github_create_repo(root, args.value or root.name, private=not args.public)
            if not ok:
                sys.exit(msg)
            print(msg)
        elif act == "branch":
            ok, _, msg = github_create_branch(root, args.value, cfg)
            if not ok:
                sys.exit(msg)
            print(msg)
        elif act == "push":
            ok, _, msg = github_push_branch(root, cfg, allow_protected=bool(args.allow_main))
            if not ok:
                sys.exit(msg)
            print(msg)
        elif act == "pr":
            ok, _, msg = github_create_pr(root, cfg, title=args.value)
            if not ok:
                sys.exit(msg)
            print(msg)
    elif args.command == "ui":
        sys.path.insert(0, str(AI_TEAM_HOME))
        import web as web_ui

        web_ui.serve(root, host=args.host, port=args.port, open_browser=not args.no_open)


def main() -> None:
    parser = build_parser()
    args = parser.parse_args()
    target_dir = args.sub_dir if getattr(args, "sub_dir", None) else args.dir
    root = Path(target_dir).expanduser().resolve()
    try:
        _dispatch_command(args, root)
    except KeyboardInterrupt:
        raise
    except SystemExit as exc:
        code = exc.code
        is_err = (isinstance(code, str) and bool(code.strip())) or (isinstance(code, int) and code not in (0, 130, 143))
        if is_err and args.command != "ui":
            msg = str(code).strip()
            # execute_all 熔断退出时前面已记录 task_blocked，这里避免重复写无意义的通用退出句
            if "经三级救援仍需人工介入" not in msg:
                record_central_error(
                    root,
                    kind="fatal_exit",
                    command=str(args.command or ""),
                    stage=str(args.command or "cli"),
                    task_id=str(getattr(args, "task", None) or "-"),
                    exit_code=1 if isinstance(code, str) else int(code),
                    summary=msg[:240] or f"{args.command} 异常退出 (code={code})",
                    detail=msg[:3000],
                )
        raise
    except Exception as exc:
        if args.command != "ui":
            record_central_error(
                root,
                kind="crash",
                command=str(args.command or ""),
                stage=str(args.command or "cli"),
                task_id=str(getattr(args, "task", None) or "-"),
                exit_code=1,
                summary=f"{type(exc).__name__}: {exc}"[:240],
                detail=traceback.format_exc()[-3000:],
            )
        raise


if __name__ == "__main__":
    main()
