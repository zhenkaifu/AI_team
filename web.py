#!/usr/bin/env python3
from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
import time
import webbrowser
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Optional
from urllib.parse import parse_qs, urlparse

AI_TEAM_HOME = Path(__file__).resolve().parent
UI_FILE = AI_TEAM_HOME / "ui" / "index.html"
RUN_PY = AI_TEAM_HOME / "run.py"
RECENT_PROJECTS_FILE = AI_TEAM_HOME / ".recent-projects.json"

sys.path.insert(0, str(AI_TEAM_HOME))
import run as core  # noqa: E402


class JobManager:
    """管理后台运行的 CLI 子进程（plan / exec / quick / compact），支持实时输出与手动中止"""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self.proc: Optional[subprocess.Popen[str]] = None
        self.status: str = "idle"  # idle | running | done | failed | stopped
        self.action: str = ""
        self.project_dir: str = ""
        self.started_at: float = 0.0
        self.exit_code: Optional[int] = None
        self.output_lines: list[str] = []

    def is_running(self) -> bool:
        with self._lock:
            return self.proc is not None and self.proc.poll() is None

    def start(self, action: str, project_dir: Path, args: list[str]) -> tuple[bool, str]:
        with self._lock:
            if self.proc is not None and self.proc.poll() is None:
                return False, f"当前已有任务正在运行：{self.action}"
            cmd = [sys.executable, str(RUN_PY), *args]
            self.action = action
            self.project_dir = str(project_dir)
            self.status = "running"
            self.started_at = time.time()
            self.exit_code = None
            self.output_lines = [f"$ aiteam {' '.join(args)}\n"]
            self.proc = subprocess.Popen(
                cmd,
                cwd=str(project_dir),
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                bufsize=1,
            )
            t = threading.Thread(target=self._watch, args=(self.proc,), daemon=True)
            t.start()
            return True, "started"

    def _watch(self, proc: subprocess.Popen[str]) -> None:
        assert proc.stdout is not None
        for line in iter(proc.stdout.readline, ""):
            with self._lock:
                self.output_lines.append(line)
                if len(self.output_lines) > 800:
                    self.output_lines = self.output_lines[-600:]
        proc.stdout.close()
        code = proc.wait()
        with self._lock:
            self.exit_code = code
            if self.status != "stopped":
                self.status = "done" if code == 0 else "failed"

    def stop(self) -> bool:
        with self._lock:
            if self.proc is None or self.proc.poll() is not None:
                return False
            self.status = "stopped"
            self.proc.terminate()
            self.output_lines.append("\n[UI] 用户手动中止了任务。\n")
            return True

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            running = self.proc is not None and self.proc.poll() is None
            elapsed = round(time.time() - self.started_at, 1) if self.started_at and running else 0.0
            return {
                "status": "running" if running else self.status,
                "action": self.action,
                "project_dir": self.project_dir,
                "elapsed_s": elapsed,
                "exit_code": self.exit_code,
                "output": "".join(self.output_lines[-200:]),
            }


JOBS = JobManager()


def load_recent_projects(default_dir: Path) -> list[str]:
    items: list[str] = []
    try:
        if RECENT_PROJECTS_FILE.exists():
            data = json.loads(RECENT_PROJECTS_FILE.read_text(encoding="utf-8"))
            if isinstance(data, list):
                items = [str(x) for x in data if Path(str(x)).is_dir()]
    except Exception:
        pass
    cur = str(default_dir.resolve())
    if cur not in items:
        items.insert(0, cur)
    return items[:12]


def remember_project(project_dir: Path) -> list[str]:
    cur = str(project_dir.resolve())
    items = [p for p in load_recent_projects(project_dir) if p != cur]
    items.insert(0, cur)
    items = items[:12]
    try:
        RECENT_PROJECTS_FILE.write_text(json.dumps(items, ensure_ascii=False, indent=2), encoding="utf-8")
    except Exception:
        pass
    return items


def scan_local_projects(default_dir: Path) -> list[dict[str, Any]]:
    """自动扫描常见目录下的 Git/.ai 项目，让用户点选而无需手敲路径"""
    recent = load_recent_projects(default_dir)
    recent_set = set(recent)
    seen: set[str] = set()
    found: list[dict[str, Any]] = []

    def add_candidate(p: Path) -> None:
        try:
            rp = str(p.resolve())
        except Exception:
            return
        if rp in seen or not p.is_dir():
            return
        is_git = (p / ".git").exists()
        has_ai = (p / ".ai").is_dir()
        if not is_git and not has_ai and rp not in recent_set:
            return
        seen.add(rp)
        found.append({
            "dir": rp,
            "name": p.name,
            "is_git": is_git,
            "has_ai": has_ai,
            "is_recent": rp in recent_set,
        })

    for rp in recent:
        add_candidate(Path(rp))

    home = Path.home()
    search_roots = [
        default_dir.parent,
        home / "Desktop",
        home / "Projects",
        home / "Developer",
        home / "Workspace",
        home / "Documents",
    ]
    for sr in search_roots:
        try:
            if not sr.is_dir():
                continue
            for child in sorted(sr.iterdir(), key=lambda x: x.name.lower()):
                if child.name.startswith(".") or not child.is_dir():
                    continue
                add_candidate(child)
        except OSError:
            continue

    found.sort(key=lambda item: (not item["is_recent"], not item["has_ai"], item["name"].lower()))
    return found[:80]


def pick_folder_dialog() -> Optional[Path]:
    """调用 macOS 原生 Finder 文件夹选择器"""
    if sys.platform == "darwin":
        res = subprocess.run(
            ["osascript", "-e", 'POSIX path of (choose folder with prompt "Select Project Folder / 选择项目文件夹")'],
            capture_output=True,
            text=True,
        )
        if res.returncode != 0:
            return None
        chosen = res.stdout.strip()
        return Path(chosen).resolve() if chosen else None
    raise RuntimeError("当前系统暂不支持原生文件夹选择器，请从项目列表点选。")


def build_report_data(root: Path) -> dict[str, Any]:
    hist_file = core.ai_paths(root)["history"]
    role_stats: dict[str, dict[str, float]] = {}
    total_s = 0.0
    total_chars = 0
    total_calls = 0
    if hist_file.exists():
        for line in hist_file.read_text(encoding="utf-8", errors="replace").splitlines():
            if not line.strip():
                continue
            try:
                ev = json.loads(line)
            except json.JSONDecodeError:
                continue
            role = str(ev.get("role", "unknown"))
            st = role_stats.setdefault(role, {"calls": 0, "duration_s": 0.0, "in_chars": 0, "out_chars": 0})
            st["calls"] += 1
            dur = float(ev.get("duration_s", 0.0))
            st["duration_s"] = round(st["duration_s"] + dur, 2)
            st["in_chars"] += int(ev.get("prompt_chars", 0))
            st["out_chars"] += int(ev.get("output_chars", 0))
            total_s += dur
            total_chars += int(ev.get("prompt_chars", 0)) + int(ev.get("output_chars", 0))
            total_calls += 1
    return {
        "total_calls": total_calls,
        "total_duration_s": round(total_s, 1),
        "est_tokens": total_chars // 3,
        "roles": role_stats,
    }


def read_live_state(root: Path) -> dict[str, Any]:
    """读取 .ai/live.json 并校验进程存活，防止异常退出后状态卡死"""
    live_file = core.ai_paths(root)["live"]
    if not live_file.exists():
        return {"status": "idle"}
    try:
        data = json.loads(live_file.read_text(encoding="utf-8"))
    except Exception:
        return {"status": "idle"}
    if data.get("status") in ("running", "reconnecting"):
        pid = data.get("pid")
        if isinstance(pid, int) and pid > 0:
            try:
                os.kill(pid, 0)
            except OSError:
                return {"status": "idle"}
        now = time.time()
        started = float(data.get("started_at") or now)
        last_act = float(data.get("last_activity_at") or data.get("updated_at") or now)
        data["elapsed_s"] = round(max(0.0, now - started), 1)
        data["idle_s"] = round(max(0.0, now - last_act), 1)
    return data


def parse_log_timeline(text: str, max_events: int = 40) -> list[dict[str, Any]]:
    """把原始 .ai/logs/*.log 解析成面向人类阅读的结构化时间线事件卡片"""
    if not text.strip():
        return []
    raw_blocks = text.split("=" * 72)
    events: list[dict[str, Any]] = []

    for blk in raw_blocks:
        blk = blk.strip()
        if not blk:
            continue
        lines = blk.splitlines()
        header = lines[0].strip()
        ts = ""
        title = header
        if header.startswith("[") and "]" in header:
            idx = header.find("]")
            ts = header[1:idx]
            title = header[idx + 1 :].strip()

        body = "\n".join(lines[1:]).strip()
        status = "info"
        kind = "EVENT"
        summary = ""
        details = body

        if title.startswith("CLI_START "):
            kind = title.split()[1] if len(title.split()) > 1 else "CLI"
            has_stall = "[STALL_TIMEOUT]" in body
            has_timeout = "[TIMEOUT]" in body
            end_line = next((ln for ln in reversed(lines) if "CLI_END " in ln), "")
            plan_steps = [ln.replace("[STDOUT]", "").strip() for ln in lines if "[Plan step" in ln or "[Worker step" in ln]
            if has_stall:
                status = "warn"
                summary = "检测到静默断联（无输出），已自动中止并准备续接"
            elif has_timeout:
                status = "warn"
                summary = "达到单次总时长上限，已中止并准备续接"
            elif "code=0" in end_line:
                status = "ok"
                dur_part = end_line.split("|")[-3].strip() if len(end_line.split("|")) >= 3 else ""
                summary = f"执行完成 {dur_part}" + (f" · 共 {len(plan_steps)} 个执行步骤" if plan_steps else "")
            elif end_line:
                status = "error"
                summary = f"异常结束：{end_line.split('CLI_END')[-1].strip()}"
            else:
                status = "running"
                last_step = plan_steps[-1] if plan_steps else "正在运行中..."
                summary = last_step[:140]
            # 详情只保留非 PROMPT 部分的输出，避免展开时满屏 prompt
            out_only = [ln for ln in lines if ":STDOUT]" in ln or ":STDERR]" in ln or ln.startswith("[STDOUT]") or ln.startswith("[STDERR]") or ln.startswith("[STALL") or ln.startswith("[TIMEOUT")]
            details = "\n".join(out_only[-60:]) if out_only else body[:1200]

        elif title.startswith("GATE_BOUNDARY"):
            kind = "边界门禁"
            if "illegal=[]" in body and "changed=[]" in body:
                status = "warn"
                summary = "零改动拦截（未修改任何文件）"
            elif "illegal=[]" in body:
                status = "ok"
                summary = "文件边界检查通过"
            else:
                status = "error"
                summary = "检测到越界修改，已回滚"

        elif title.startswith("GATE_LINT"):
            kind = "静态检查"
            status = "ok" if "code=0" in title else "error"
            summary = "静态检查通过" if status == "ok" else "静态检查未通过，已打回修复"

        elif title.startswith("GATE_VERIFY"):
            kind = "单元测试"
            status = "ok" if "code=0" in title else "error"
            summary = "验收测试全部通过" if status == "ok" else "验收测试未通过，已打回修复"

        elif title.startswith("GATE_R_REVIEW"):
            kind = "R 代码检查"
            status = "ok" if "approved=True" in title else "warn"
            summary = ("通过：" if status == "ok" else "打回：") + body.replace("\n", " ")[:140]

        elif title.startswith("GATE_L2_REVIEW"):
            kind = "L2 内容验收"
            status = "ok" if "approved=True" in title else "warn"
            reason_line = next((ln[7:].strip() for ln in lines if ln.startswith("reason=")), body[:140])
            summary = ("验收通过：" if status == "ok" else "内容打回：") + reason_line[:140]

        elif title.startswith("MODEL_PREFLIGHT"):
            kind = "模型自检"
            status = "error" if "FAIL" in title else "ok"
            summary = body.splitlines()[0][:140] if body else title

        elif title.startswith("TASK_BLOCKED"):
            kind = "任务熔断"
            status = "error"
            summary = "连续多次未通过已熔断并上报 L1"

        else:
            summary = body.splitlines()[0][:140] if body else title

        events.append({
            "ts": _short_ts(ts),
            "kind": kind,
            "title": title,
            "status": status,
            "summary": summary,
            "details": details[:2500],
        })

    return events[-max_events:]


def _short_ts(ts: str) -> str:
    """从 ISO 时间戳提取 HH:MM:SS，避免截到时区 -08:00"""
    if "T" in ts:
        return ts.split("T", 1)[1][:8]
    return ts[:8]


def _clean_block_body(lines: list[str]) -> str:
    cleaned = [ln for ln in lines if ln.strip() and not set(ln.strip()) <= {"-", "="}]
    return "\n".join(cleaned).strip()


def build_flow_from_legacy_log(task_id: str, text: str) -> dict[str, Any]:
    """兼容旧版 .ai/logs/<task>.log，自动重组为按轮次分组的清晰演进流程"""
    flow: dict[str, Any] = {"task_id": task_id, "title": "", "status": "unknown", "rounds": []}
    if not text.strip():
        return flow

    raw_blocks = [b.strip() for b in text.split("=" * 72) if b.strip()]
    cur_round: Optional[dict[str, Any]] = None
    round_counter = 0

    def ensure_round(ts: str, explicit_r: Optional[int] = None) -> dict[str, Any]:
        nonlocal cur_round, round_counter
        if explicit_r is not None:
            for r in flow["rounds"]:
                if r["round"] == explicit_r:
                    cur_round = r
                    return r
            round_counter = max(round_counter, explicit_r)
            cur_round = {"round": explicit_r, "started_at": ts, "steps": [], "outcome": "running"}
            flow["rounds"].append(cur_round)
            return cur_round
        if cur_round is None:
            round_counter += 1
            cur_round = {"round": round_counter, "started_at": ts, "steps": [], "outcome": "running"}
            flow["rounds"].append(cur_round)
        return cur_round

    def upsert_step(rd: dict[str, Any], step: dict[str, Any]) -> None:
        idx = next((i for i, s in enumerate(rd["steps"]) if s["stage"] == step["stage"]), None)
        if idx is not None:
            rd["steps"][idx] = step
        else:
            rd["steps"].append(step)

    for blk in raw_blocks:
        lines = blk.splitlines()
        hdr = lines[0].strip()
        ts = ""
        title = hdr
        if hdr.startswith("[") and "]" in hdr:
            i = hdr.find("]")
            ts = _short_ts(hdr[1:i])
            title = hdr[i + 1 :].strip()
        body = _clean_block_body(lines[1:])

        r_match = None
        if "round=" in title:
            try:
                r_match = int(title.split("round=")[1].split()[0])
            except Exception:
                r_match = None

        if title.startswith("CLI_START L3-code") or title.startswith("CLI_START L2-fix"):
            if cur_round is None or cur_round.get("outcome") != "running" or any(s["stage"] == "l3_code" for s in cur_round["steps"]):
                round_counter += 1
                cur_round = {"round": round_counter, "started_at": ts, "steps": [], "outcome": "running"}
                flow["rounds"].append(cur_round)
            end_ln = next((ln for ln in reversed(lines) if "CLI_END " in ln), "")
            dur = 0.0
            for part in end_ln.split("|"):
                part = part.strip()
                if part.endswith("s") and part[:-1].replace(".", "", 1).isdigit():
                    dur = float(part[:-1])
            bin_name = title.split("bin=")[1].split()[0] if "bin=" in title else "deepseek"
            upsert_step(cur_round, {
                "stage": "l3_code",
                "label": "L2 接管修复" if "L2-fix" in title else "L3 编码",
                "model": Path(bin_name).name,
                "status": "warn" if "[STALL_TIMEOUT]" in blk else ("ok" if "code=0" in end_ln else "running"),
                "duration_s": round(dur, 1),
                "ts": ts,
                "summary": "编码完成" if "code=0" in end_ln else ("检测到静默断联" if "[STALL_TIMEOUT]" in blk else "运行中/异常"),
                "detail": "\n".join(ln for ln in lines if ln.startswith("[STDOUT]") or ln.startswith("[STDERR]"))[-2000:],
            })

        elif title.startswith("GATE_BOUNDARY"):
            rd = ensure_round(ts, r_match)
            if "illegal=[]" in body and "changed=[]" in body:
                upsert_step(rd, {"stage": "boundary", "label": "边界检查", "model": "local", "status": "reject", "duration_s": 0.0, "ts": ts, "summary": "零改动拦截", "detail": body})
                rd["outcome"] = "rejected"
                rd["reject_by"] = "零改动门禁"
                rd["reject_reason"] = "未修改任何文件（changed=[]）"
            elif "illegal=[]" in body:
                upsert_step(rd, {"stage": "boundary", "label": "边界检查", "model": "local", "status": "ok", "duration_s": 0.0, "ts": ts, "summary": "文件边界通过", "detail": body})
            else:
                upsert_step(rd, {"stage": "boundary", "label": "边界检查", "model": "local", "status": "reject", "duration_s": 0.0, "ts": ts, "summary": "越界修改已回滚", "detail": body})
                rd["outcome"] = "rejected"
                rd["reject_by"] = "文件边界门禁"
                rd["reject_reason"] = body[:500]

        elif title.startswith("GATE_LINT"):
            rd = ensure_round(ts, r_match)
            ok = "code=0" in title
            upsert_step(rd, {"stage": "lint", "label": "静态检查", "model": "local", "status": "ok" if ok else "reject", "duration_s": 0.0, "ts": ts, "summary": "通过" if ok else "未通过", "detail": body[:1800]})
            if not ok:
                rd["outcome"] = "rejected"
                rd["reject_by"] = "静态检查"
                rd["reject_reason"] = body[-500:]

        elif title.startswith("GATE_VERIFY"):
            rd = ensure_round(ts, r_match)
            ok = "code=0" in title
            upsert_step(rd, {"stage": "verify", "label": "单元测试", "model": "local", "status": "ok" if ok else "reject", "duration_s": 0.0, "ts": ts, "summary": "全部测试通过" if ok else "测试未通过", "detail": body[:1800]})
            if not ok:
                rd["outcome"] = "rejected"
                rd["reject_by"] = "单元测试"
                rd["reject_reason"] = body[-500:]

        elif title.startswith("GATE_R_REVIEW"):
            rd = ensure_round(ts, r_match)
            ok = "approved=True" in title
            upsert_step(rd, {"stage": "r_review", "label": "R 代码检查", "model": "deepseek", "status": "ok" if ok else "reject", "duration_s": 0.0, "ts": ts, "summary": "代码检查通过" if ok else "代码检查打回", "detail": body[:2000]})
            if not ok:
                rd["outcome"] = "rejected"
                rd["reject_by"] = "R 代码检查"
                rd["reject_reason"] = body[:1000]

        elif title.startswith("GATE_L2_REVIEW"):
            rd = ensure_round(ts, r_match)
            ok = "approved=True" in title
            reason_ln = next((ln[7:].strip() for ln in body.splitlines() if ln.startswith("reason=")), body[:500])
            upsert_step(rd, {"stage": "l2_review", "label": "L2 内容验收", "model": "kimi/L1", "status": "ok" if ok else "reject", "duration_s": 0.0, "ts": ts, "summary": "内容与效果通过" if ok else "内容/效果打回", "detail": body[:2000]})
            if ok:
                rd["outcome"] = "passed"
                flow["status"] = "done"
            else:
                rd["outcome"] = "rejected"
                rd["reject_by"] = "L2 内容验收"
                rd["reject_reason"] = reason_ln[:1000]

        elif title.startswith("TASK_BLOCKED"):
            flow["status"] = "blocked"
            flow["escalation"] = {"ts": ts, "advice": body[:2000]}

    return flow


def load_task_flow(root: Path, task_id: str, log_path: Optional[Path]) -> dict[str, Any]:
    if task_id and task_id not in ("-", "system"):
        flow_file = core.ai_paths(root)["tasks_dir"] / core._safe_task_id(task_id) / "flow.json"
        if flow_file.exists():
            try:
                flow = json.loads(flow_file.read_text(encoding="utf-8"))
                rounds = flow.get("rounds") or []
                for idx, rd in enumerate(rounds):
                    if rd.get("outcome") == "passed" or any(s.get("stage") == "commit" and s.get("status") == "ok" for s in rd.get("steps", [])):
                        flow["rounds"] = rounds[: idx + 1]
                        break
                return flow
            except Exception:
                pass
    if log_path and log_path.exists():
        return build_flow_from_legacy_log(task_id or log_path.stem, log_path.read_text(encoding="utf-8", errors="replace"))
    return {"task_id": task_id, "title": "", "status": "idle", "rounds": []}


def collect_project_state(root: Path) -> dict[str, Any]:
    paths = core.ai_paths(root)
    is_git_code, is_git_out, _ = core.sh(["git", "rev-parse", "--is-inside-work-tree"], cwd=root)
    is_git = is_git_code == 0 and is_git_out == "true"
    branch = ""
    dirty_count = 0
    if is_git:
        _, branch, _ = core.sh(["git", "rev-parse", "--abbrev-ref", "HEAD"], cwd=root)
        try:
            dirty_count = len(core.get_changed_files(root))
        except Exception:
            dirty_count = 0

    cfg = core.load_config(root) if paths["config"].exists() else core.DEFAULT_CONFIG
    spec = paths["spec"].read_text(encoding="utf-8") if paths["spec"].exists() else ""
    memory = paths["memory"].read_text(encoding="utf-8") if paths["memory"].exists() else ""
    tasks: list[dict[str, Any]] = []
    if paths["tasks"].exists():
        try:
            tasks = json.loads(paths["tasks"].read_text(encoding="utf-8"))
        except Exception:
            tasks = []
    discovery: dict[str, Any] = {}
    if paths["discovery"].exists():
        try:
            discovery = json.loads(paths["discovery"].read_text(encoding="utf-8"))
        except Exception:
            discovery = {}

    logs_list = [{"name": name, "size": p.stat().st_size} for name, p in core.discover_task_logs(root)]

    return {
        "dir": str(root),
        "name": root.name,
        "is_git": is_git,
        "branch": branch,
        "dirty_count": dirty_count,
        "recent_projects": load_recent_projects(root),
        "config": cfg,
        "spec": spec,
        "tasks": tasks,
        "memory": memory,
        "discovery": discovery,
        "logs_list": logs_list,
        "report": build_report_data(root),
        "job": JOBS.snapshot(),
        "live": read_live_state(root),
    }


def make_handler(default_root: Path):
    class AITeamHandler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:
            return  # 保持终端安静

        def _send_json(self, data: Any, status: int = HTTPStatus.OK) -> None:
            raw = json.dumps(data, ensure_ascii=False).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def _read_json(self) -> dict[str, Any]:
            length = int(self.headers.get("Content-Length", "0") or "0")
            if length <= 0:
                return {}
            body = self.rfile.read(length).decode("utf-8", errors="replace")
            return json.loads(body) if body.strip() else {}

        def _resolve_dir(self, raw_dir: Optional[str]) -> Path:
            target = Path(raw_dir).expanduser().resolve() if raw_dir else default_root
            if not target.is_dir():
                raise ValueError(f"目录不存在：{target}")
            return target

        def do_GET(self) -> None:
            parsed = urlparse(self.path)
            qs = parse_qs(parsed.query)
            try:
                if parsed.path in ("/", "/index.html"):
                    html = UI_FILE.read_bytes()
                    self.send_response(HTTPStatus.OK)
                    self.send_header("Content-Type", "text/html; charset=utf-8")
                    self.send_header("Content-Length", str(len(html)))
                    self.end_headers()
                    self.wfile.write(html)
                    return

                if parsed.path == "/api/state":
                    root = self._resolve_dir(qs.get("dir", [None])[0])
                    self._send_json(collect_project_state(root))
                    return

                if parsed.path == "/api/projects/scan":
                    root = self._resolve_dir(qs.get("dir", [None])[0])
                    self._send_json({"projects": scan_local_projects(root)})
                    return

                if parsed.path == "/api/logs":
                    root = self._resolve_dir(qs.get("dir", [None])[0])
                    task = qs.get("task", [""])[0]
                    tail_n = int(qs.get("tail", ["250"])[0])
                    log_items = core.discover_task_logs(root)
                    by_name = dict(log_items)
                    selected_name = task if (task and task in by_name) else (log_items[0][0] if log_items else task)
                    selected = by_name.get(selected_name) if selected_name else None
                    content = ""
                    events: list[dict[str, Any]] = []
                    if selected and selected.exists():
                        full_text = selected.read_text(encoding="utf-8", errors="replace")
                        events = parse_log_timeline(full_text)
                        lines = full_text.splitlines()
                        content = "\n".join(lines[-tail_n:])
                    flow = load_task_flow(root, selected_name, selected) if selected_name else {"rounds": []}
                    task_dir = str((core.ai_paths(root)["tasks_dir"] / core._safe_task_id(selected_name)).relative_to(root)) if selected_name and selected_name != "system" else ".ai/logs"
                    self._send_json({
                        "files": [{"name": name, "size": p.stat().st_size} for name, p in log_items],
                        "selected": selected_name,
                        "task_dir": task_dir,
                        "content": content,
                        "events": events,
                        "flow": flow,
                    })
                    return

                self._send_json({"error": "Not Found"}, status=HTTPStatus.NOT_FOUND)
            except Exception as exc:
                self._send_json({"error": str(exc)}, status=HTTPStatus.BAD_REQUEST)

        def do_POST(self) -> None:
            parsed = urlparse(self.path)
            try:
                payload = self._read_json()
                root = self._resolve_dir(payload.get("dir"))

                if parsed.path == "/api/projects/switch":
                    remember_project(root)
                    self._send_json(collect_project_state(root))
                    return

                if parsed.path == "/api/projects/pick":
                    chosen = pick_folder_dialog()
                    if not chosen:
                        self._send_json({"ok": False, "cancelled": True})
                        return
                    remember_project(chosen)
                    self._send_json({"ok": True, "state": collect_project_state(chosen)})
                    return

                if parsed.path == "/api/init":
                    cfg = core.ensure_initialized(root, force_config=bool(payload.get("force", False)))
                    remember_project(root)
                    self._send_json({"ok": True, "config": cfg, "state": collect_project_state(root)})
                    return

                if parsed.path == "/api/l1/discover":
                    goal = str(payload.get("goal", "")).strip()
                    qa_history = payload.get("qa_history") or []
                    round_no = int(payload.get("round_no", len(qa_history) + 1))
                    if not goal:
                        raise ValueError("请输入你的项目想法")
                    cfg = core.preflight_check_models(root, core.ensure_initialized(root), ["l1"])
                    turn = core.l1_discovery_turn(root, cfg, goal, qa_history, round_no)
                    paths = core.ai_paths(root)
                    paths["discovery"].write_text(
                        json.dumps({"goal": goal, "qa_history": qa_history, "last_turn": turn}, ensure_ascii=False, indent=2),
                        encoding="utf-8",
                    )
                    self._send_json({"ok": True, "turn": turn})
                    return

                if parsed.path == "/api/l1/draft":
                    goal = str(payload.get("goal", "")).strip()
                    qa_history = payload.get("qa_history") or []
                    north_star = payload.get("north_star") or []
                    if not goal:
                        raise ValueError("缺少项目目标")
                    cfg = core.preflight_check_models(root, core.ensure_initialized(root), ["l1"])
                    spec_text = core.l1_generate_blueprint(root, cfg, goal, qa_history=qa_history)
                    core.ai_paths(root)["spec"].write_text(spec_text, encoding="utf-8")
                    core.append_north_star(root, north_star)
                    self._send_json({"ok": True, "spec": spec_text})
                    return

                if parsed.path == "/api/l1/refine":
                    note = str(payload.get("note", "")).strip()
                    if not note:
                        raise ValueError("请输入修订意见")
                    cfg = core.preflight_check_models(root, core.ensure_initialized(root), ["l1"])
                    spec_text = core.l1_refine_spec(root, cfg, note)
                    self._send_json({"ok": True, "spec": spec_text})
                    return

                if parsed.path == "/api/spec/save":
                    core.ensure_initialized(root)
                    spec_text = str(payload.get("spec", ""))
                    core.ai_paths(root)["spec"].write_text(spec_text, encoding="utf-8")
                    self._send_json({"ok": True})
                    return

                if parsed.path == "/api/tasks/save":
                    core.ensure_initialized(root)
                    tasks = payload.get("tasks")
                    if not isinstance(tasks, list):
                        raise ValueError("tasks 必须是 JSON 数组")
                    core.save_tasks(root, tasks)
                    self._send_json({"ok": True})
                    return

                if parsed.path == "/api/memory/save":
                    core.ensure_initialized(root)
                    mem_text = str(payload.get("memory", ""))
                    core.ai_paths(root)["memory"].write_text(mem_text, encoding="utf-8")
                    self._send_json({"ok": True})
                    return

                if parsed.path == "/api/run/plan":
                    scope = str(payload.get("scope", "")).strip()
                    if not scope:
                        raise ValueError("请输入本阶段需求范围")
                    args = ["plan", "-C", str(root), scope]
                    if payload.get("append"):
                        args.append("--append")
                    ok, msg = JOBS.start("plan", root, args)
                    self._send_json({"ok": ok, "message": msg, "job": JOBS.snapshot()}, status=HTTPStatus.OK if ok else HTTPStatus.CONFLICT)
                    return

                if parsed.path == "/api/run/exec":
                    args = ["exec", "-C", str(root)]
                    if payload.get("task"):
                        args.extend(["--task", str(payload["task"])])
                    if payload.get("branch"):
                        args.extend(["--branch", str(payload["branch"])])
                    elif payload.get("auto_branch"):
                        args.append("--branch")
                    if payload.get("continue_on_block"):
                        args.append("--continue-on-block")
                    if payload.get("no_review"):
                        args.append("--no-review")
                    if payload.get("allow_dirty"):
                        args.append("--allow-dirty")
                    if payload.get("parallel_l3") is False:
                        args.append("--no-parallel-l3")
                    ok, msg = JOBS.start("exec", root, args)
                    self._send_json({"ok": ok, "message": msg, "job": JOBS.snapshot()}, status=HTTPStatus.OK if ok else HTTPStatus.CONFLICT)
                    return

                if parsed.path == "/api/run/quick":
                    goal = str(payload.get("goal", "")).strip()
                    if not goal:
                        raise ValueError("请输入要快速修复的问题描述")
                    args = ["quick", "-C", str(root), goal]
                    files = [f.strip() for f in (payload.get("files") or []) if str(f).strip()]
                    if files:
                        args.extend(["--files", *files])
                    if payload.get("verify_cmd") is not None and str(payload.get("verify_cmd")).strip():
                        args.extend(["--verify", str(payload["verify_cmd"]).strip()])
                    if payload.get("no_review"):
                        args.append("--no-review")
                    if payload.get("no_commit"):
                        args.append("--no-commit")
                    if payload.get("allow_dirty"):
                        args.append("--allow-dirty")
                    ok, msg = JOBS.start("quick", root, args)
                    self._send_json({"ok": ok, "message": msg, "job": JOBS.snapshot()}, status=HTTPStatus.OK if ok else HTTPStatus.CONFLICT)
                    return

                if parsed.path == "/api/run/compact":
                    ok, msg = JOBS.start("compact", root, ["memory", "-C", str(root), "--compact"])
                    self._send_json({"ok": ok, "message": msg, "job": JOBS.snapshot()}, status=HTTPStatus.OK if ok else HTTPStatus.CONFLICT)
                    return

                if parsed.path == "/api/run/stop":
                    stopped = JOBS.stop()
                    self._send_json({"ok": stopped, "job": JOBS.snapshot()})
                    return

                self._send_json({"error": "Not Found"}, status=HTTPStatus.NOT_FOUND)
            except SystemExit as exc:
                self._send_json({"error": str(exc)}, status=HTTPStatus.BAD_REQUEST)
            except Exception as exc:
                self._send_json({"error": str(exc)}, status=HTTPStatus.BAD_REQUEST)

    return AITeamHandler


class _ReusableHTTPServer(ThreadingHTTPServer):
    allow_reuse_address = True


def serve(root: Path, port: int = 8765, open_browser: bool = True) -> None:
    root = root.expanduser().resolve()
    remember_project(root)
    handler = make_handler(root)
    server = None
    actual_port = port
    for candidate in range(port, port + 10):
        try:
            server = _ReusableHTTPServer(("127.0.0.1", candidate), handler)
            actual_port = candidate
            break
        except OSError as exc:
            if getattr(exc, "errno", None) in (48, 98):  # EADDRINUSE (macOS=48, Linux=98)
                continue
            raise
    if server is None:
        raise SystemExit(
            f"端口 {port}~{port + 9} 均被占用。请先关掉旧的 aiteam ui 窗口，或运行：\n"
            f"  lsof -ti :{port} | xargs kill"
        )
    if actual_port != port:
        print(
            f"[提示] 端口 {port} 已被旧进程占用，已自动改用端口 {actual_port}（如需停掉旧进程可运行：lsof -ti :{port} | xargs kill）",
            flush=True,
        )
    url = f"http://127.0.0.1:{actual_port}"
    print(f"AI Team 可视化控制台已启动：{url}")
    print(f"当前项目：{root}（按 Ctrl+C 退出，完全不影响终端 CLI 使用）", flush=True)
    if open_browser:
        threading.Timer(0.5, lambda: webbrowser.open(url)).start()
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\n已停止 AI Team 可视化控制台。")
    finally:
        server.server_close()


if __name__ == "__main__":
    target = Path(sys.argv[1]) if len(sys.argv) > 1 else Path.cwd()
    serve(target)
