#!/usr/bin/env python3
from __future__ import annotations

import atexit
import json
import os
import re
import shutil
import signal
import socket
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
SERVER_BOOT_MTIME = max(Path(__file__).stat().st_mtime, RUN_PY.stat().st_mtime)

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
            cmd = [sys.executable, "-u", str(RUN_PY), *args]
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
                start_new_session=(os.name != "nt"),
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

    def _kill_proc_group(self, proc: subprocess.Popen[str], grace_s: float = 2.5) -> None:
        """优雅终止任务及其拉起的全部子进程（agy / kimi / vitest / npm），超时补 SIGKILL 防幽灵孤儿进程。"""
        if proc.poll() is not None:
            return
        try:
            if os.name != "nt":
                os.killpg(proc.pid, signal.SIGTERM)
            else:
                proc.terminate()
        except Exception:
            try:
                proc.terminate()
            except Exception:
                pass
        deadline = time.monotonic() + max(0.2, float(grace_s))
        while proc.poll() is None and time.monotonic() < deadline:
            time.sleep(0.1)
        if proc.poll() is None:
            try:
                if os.name != "nt":
                    os.killpg(proc.pid, signal.SIGKILL)
                else:
                    proc.kill()
            except Exception:
                try:
                    proc.kill()
                except Exception:
                    pass

    def stop(self) -> bool:
        with self._lock:
            proc = self.proc
            if proc is None or proc.poll() is not None:
                return False
            self.status = "stopped"
            self.output_lines.append("\n[UI] 用户手动中止了任务（已连带清理子进程组）。\n")
        self._kill_proc_group(proc)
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
atexit.register(JOBS.stop)

_ANSI_ESC_RE = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]")
_LOCAL_URL_RE = re.compile(
    r"https?://(?:localhost|127\.0\.0\.1|0\.0\.0\.0|\[::1\]):\d{2,5}(?:/[^\s'\"<>)\]]*)?",
    re.IGNORECASE,
)
_PORT_CONFLICT_PATTERNS = (
    re.compile(r"Port\s+(\d{2,5})\s+is\s+already\s+in\s+use", re.IGNORECASE),
    re.compile(r"(?:EADDRINUSE|address\s+already\s+in\s+use)[^\n]{0,90}?:(\d{2,5})\b", re.IGNORECASE),
    re.compile(r":(\d{2,5})\b[^\n]{0,90}?(?:EADDRINUSE|already\s+in\s+use)", re.IGNORECASE),
    re.compile(r"port\s+(\d{2,5})\b[^\n]{0,50}?(?:in\s+use|occupied|unavailable)", re.IGNORECASE),
)


def _is_port_free(port: int) -> bool:
    if port < 1024 or port > 65535:
        return False
    # 同时检查 IPv4 与 IPv6 环回端口，避免 macOS 上 Vite 仅监听 ::1 或 127.0.0.1 导致漏检
    for fam, addr in ((socket.AF_INET, "127.0.0.1"), (socket.AF_INET6, "::1")):
        try:
            with socket.socket(fam, socket.SOCK_STREAM) as s:
                s.settimeout(0.15)
                if s.connect_ex((addr, port)) == 0:
                    return False
        except OSError:
            pass
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            s.bind(("127.0.0.1", port))
        return True
    except OSError:
        return False


def _find_free_port(preferred: int) -> int:
    start = max(1025, min(65000, int(preferred or 5173) + 1))
    for cand in range(start, min(65535, start + 60)):
        if _is_port_free(cand):
            return cand
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def _detect_port_conflict(output_text: str, cmd: str = "", expected_url: str = "") -> Optional[dict[str, Any]]:
    text = output_text or ""
    if not text:
        return None
    port: Optional[int] = None
    for pat in _PORT_CONFLICT_PATTERNS:
        m = pat.search(text)
        if m:
            try:
                port = int(m.group(1))
                break
            except Exception:
                pass
    if port is None and re.search(r"EADDRINUSE|Address already in use|Errno\s+(?:48|98)", text, re.IGNORECASE):
        for hint in (expected_url, cmd, text):
            m2 = re.search(r"(?:localhost|127\.0\.0\.1|0\.0\.0\.0|--port|-p)[\s:=]+(\d{2,5})\b", hint or "", re.IGNORECASE)
            if m2:
                try:
                    port = int(m2.group(1))
                    break
                except Exception:
                    pass
    if port is None or port < 80 or port > 65535:
        return None
    return {
        "port": port,
        "suggested_port": _find_free_port(port),
    }


def _replace_port_in_text(text: str, old_port: int, new_port: int) -> str:
    old_s = str(old_port)
    new_s = str(new_port)
    out = re.sub(rf"(:){re.escape(old_s)}(?!\d)", rf"\g<1>{new_s}", text)
    out = re.sub(rf"((?:--port|-p|PORT)\s*[=\s]\s*){re.escape(old_s)}(?!\d)", rf"\g<1>{new_s}", out, flags=re.IGNORECASE)
    out = re.sub(rf"(http\.server\s+){re.escape(old_s)}(?!\d)", rf"\g<1>{new_s}", out)
    return out


def _build_alt_port_launch(
    root: Path,
    base_cmd: str,
    old_port: int,
    new_port: int,
) -> tuple[str, dict[str, str]]:
    """在不修改项目任何源码文件的前提下，构造改用空闲端口 new_port 的临时启动命令与环境变量。"""
    extra_env: dict[str, str] = {
        "PORT": str(new_port),
        "VITE_DEV_PORT": str(new_port),
        "VITE_PORT": str(new_port),
    }
    nm_bin = root / "node_modules" / ".bin"
    if nm_bin.is_dir():
        extra_env["PATH"] = f"{nm_bin}{os.pathsep}{os.environ.get('PATH', '')}"

    cmd = (base_cmd or "").strip()
    # 1. 若是 npm/pnpm/yarn/bun 脚本（如 `npm run dev`），尝试内存展开 package.json 脚本以同步替换所有写死端口
    m_pkg = re.match(r"^(npm|pnpm|yarn|bun)\s+(?:run\s+)?([A-Za-z0-9:_-]+)$", cmd)
    if m_pkg and (root / "package.json").is_file():
        script_name = m_pkg.group(2)
        try:
            pkg = json.loads((root / "package.json").read_text(encoding="utf-8"))
            raw_script = str(((pkg.get("scripts") or {}).get(script_name)) or "").strip()
        except Exception:
            raw_script = ""
        if raw_script:
            rewritten = _replace_port_in_text(raw_script, old_port, new_port)
            # 若脚本内含 `"vite"` 或裸 `vite` 且未显式带 `--port`，强制注入 `--port <new_port>`（覆盖 vite.config 中的固定端口）
            if re.search(r'(?:^|["\s&|;])vite(?=$|["\s&|;])', rewritten) and "--port" not in rewritten:
                rewritten = re.sub(r'(^|["\s&|;])vite(?=$|["\s&|;])', rf"\1vite --port {new_port}", rewritten, count=1)
            elif re.search(r"\bnext\s+dev\b", rewritten) and "-p " not in rewritten and "--port" not in rewritten:
                rewritten = re.sub(r"\bnext\s+dev\b", f"next dev -p {new_port}", rewritten, count=1)
            return rewritten, extra_env

    # 2. 直接命令（vite / next / uvicorn / http.server / streamlit / django 等）
    rewritten = _replace_port_in_text(cmd, old_port, new_port)
    if rewritten == cmd:
        if re.search(r"\bvite\b", cmd) and "--port" not in cmd:
            rewritten = f"{cmd} --port {new_port}"
        elif re.search(r"\buvicorn\b", cmd) and "--port" not in cmd:
            rewritten = f"{cmd} --port {new_port}"
        elif re.search(r"\bstreamlit\s+run\b", cmd) and "--server.port" not in cmd:
            rewritten = f"{cmd} --server.port {new_port}"
        elif re.search(r"\bmanage\.py\s+runserver\b", cmd):
            rewritten = f"{cmd} 127.0.0.1:{new_port}"
        elif re.search(r"\bhttp\.server\b", cmd):
            rewritten = f"{cmd} {new_port}"
    return rewritten, extra_env


class AppRunner:
    """托管用户在 Studio 内一键启动的目标项目进程（启动 / 安装依赖 / 构建），支持进程组彻底关闭与本地网址自动捕获。"""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self.proc: Optional[subprocess.Popen[str]] = None
        self.status: str = "idle"  # idle | running | done | failed | stopped
        self.mode: str = "run"  # run | install | build
        self.cmd: str = ""
        self.project_dir: str = ""
        self.started_at: float = 0.0
        self.ended_at: float = 0.0
        self.exit_code: Optional[int] = None
        self.output_lines: list[str] = []
        self.detected_urls: list[str] = []
        self.port_conflict: Optional[dict[str, Any]] = None
        self.base_cmd: str = ""
        self.expected_url: str = ""

    def _kill_proc_group(self, proc: subprocess.Popen[str]) -> None:
        if proc.poll() is not None:
            return
        try:
            if os.name != "nt":
                os.killpg(proc.pid, signal.SIGTERM)
            else:
                proc.terminate()
        except Exception:
            try:
                proc.terminate()
            except Exception:
                pass
        deadline = time.monotonic() + 2.5
        while proc.poll() is None and time.monotonic() < deadline:
            time.sleep(0.1)
        if proc.poll() is None:
            try:
                if os.name != "nt":
                    os.killpg(proc.pid, signal.SIGKILL)
                else:
                    proc.kill()
            except Exception:
                try:
                    proc.kill()
                except Exception:
                    pass

    def stop(self) -> bool:
        with self._lock:
            proc = self.proc
            if proc is None or proc.poll() is not None:
                return False
            self.status = "stopped"
            self.output_lines.append("\n[Studio] 已停止运行中的项目进程。\n")
        self._kill_proc_group(proc)
        return True

    def start(
        self,
        project_dir: Path,
        cmd: str,
        mode: str = "run",
        extra_env: Optional[dict[str, str]] = None,
        base_cmd: str = "",
        expected_url: str = "",
        banner_note: str = "",
    ) -> tuple[bool, str]:
        clean_cmd = (cmd or "").strip()
        if not clean_cmd:
            return False, "启动命令为空，请先识别或填写命令。"
        # 若已有运行中的项目进程，先干净关停再启动新进程，避免端口冲突
        self.stop()
        with self._lock:
            self.mode = mode if mode in ("run", "install", "build") else "run"
            self.cmd = clean_cmd
            self.base_cmd = (base_cmd or clean_cmd).strip()
            self.expected_url = (expected_url or "").strip()
            self.project_dir = str(project_dir.resolve())
            self.started_at = time.time()
            self.ended_at = 0.0
            self.exit_code = None
            self.status = "running"
            self.detected_urls = []
            self.port_conflict = None
            hdr = f"[Studio] {banner_note}\n" if banner_note else ""
            self.output_lines = [f"{hdr}$ {clean_cmd}\n"]
            env = dict(os.environ)
            env.setdefault("GIT_TERMINAL_PROMPT", "0")
            if self.mode in ("install", "build"):
                env.setdefault("NONINTERACTIVE", "1")
            if extra_env:
                env.update(extra_env)
            proc = subprocess.Popen(
                clean_cmd,
                cwd=str(project_dir),
                shell=True,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                bufsize=1,
                errors="replace",
                env=env,
                start_new_session=(os.name != "nt"),
            )
            self.proc = proc
            t = threading.Thread(target=self._watch, args=(proc,), daemon=True)
            t.start()
            return True, "started"

    def _watch(self, proc: subprocess.Popen[str]) -> None:
        assert proc.stdout is not None
        try:
            for raw_line in iter(proc.stdout.readline, ""):
                clean = _ANSI_ESC_RE.sub("", raw_line)
                found_urls = _LOCAL_URL_RE.findall(clean)
                with self._lock:
                    if self.proc is not proc:
                        break
                    self.output_lines.append(clean)
                    if len(self.output_lines) > 600:
                        self.output_lines = self.output_lines[-400:]
                    for u in found_urls:
                        norm_u = (
                            u.replace("://0.0.0.0:", "://localhost:")
                            .replace("://[::1]:", "://localhost:")
                            .rstrip(".,;:)")
                        )
                        if norm_u not in self.detected_urls:
                            self.detected_urls.append(norm_u)
        except Exception:
            pass
        finally:
            try:
                proc.stdout.close()
            except Exception:
                pass
        code = proc.wait()
        with self._lock:
            if self.proc is not proc:
                return
            self.exit_code = code
            self.ended_at = time.time()
            if self.status != "stopped":
                # 143 (128+SIGTERM) / -15 / 130 (128+SIGINT) / -2 表示进程被外部终止信号关闭，并非代码崩溃，避免误导送去 Quick 修
                if code in (143, -15, 130, -2):
                    self.status = "stopped"
                    self.output_lines.append(f"\n[Studio] 进程收到终止信号已关闭（exit {code}，属于正常停止/外部终止，非代码报错）。\n")
                else:
                    self.status = "done" if code == 0 else "failed"
                    if self.status == "failed" and self.mode == "run":
                        tail_raw = "".join(self.output_lines[-60:])
                        self.port_conflict = _detect_port_conflict(tail_raw, self.cmd, self.expected_url)

    def snapshot(self, for_project: Optional[str] = None) -> dict[str, Any]:
        with self._lock:
            cur_norm = str(Path(for_project).resolve()) if for_project else ""
            same_proj = (not cur_norm) or (self.project_dir == cur_norm)
            if not same_proj and self.status != "running":
                return {
                    "status": "idle",
                    "mode": "run",
                    "cmd": "",
                    "project_dir": cur_norm,
                    "is_current_project": True,
                    "elapsed_s": 0.0,
                    "exit_code": None,
                    "primary_url": "",
                    "detected_urls": [],
                    "output": "",
                    "tail_error": "",
                    "port_conflict": None,
                }
            running = self.proc is not None and self.proc.poll() is None
            elapsed = (
                round(time.time() - self.started_at, 1)
                if (self.started_at and running)
                else (round(self.ended_at - self.started_at, 1) if (self.started_at and self.ended_at) else 0.0)
            )
            st = "running" if running else self.status
            tail_text = "".join(self.output_lines[-200:])
            tail_err = "".join(self.output_lines[-45:]).strip()[-2400:] if st == "failed" else ""
            return {
                "status": st,
                "mode": self.mode,
                "cmd": self.cmd,
                "base_cmd": self.base_cmd or self.cmd,
                "project_dir": self.project_dir,
                "is_current_project": same_proj,
                "elapsed_s": elapsed,
                "exit_code": self.exit_code,
                "primary_url": self.detected_urls[0] if self.detected_urls else "",
                "detected_urls": list(self.detected_urls[:6]),
                "output": tail_text,
                "tail_error": tail_err,
                "port_conflict": self.port_conflict if st == "failed" else None,
            }


APPS = AppRunner()
atexit.register(APPS.stop)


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
    """按 AI 引擎/模型、角色、任务三个维度聚合真实/估算 Token 与人民币花费：
    严格拆分「API 精确计费（含 DeepSeek 峰谷 5 折核算）」与「未返回真实用量的 CLI 粗估/订阅」，绝不混为一谈。"""
    hist_file = core.ai_paths(root)["history"]
    role_stats: dict[str, dict[str, Any]] = {}
    engine_stats: dict[str, dict[str, Any]] = {}
    by_task: dict[str, dict[str, Any]] = {}
    l3_by_task: dict[str, dict[str, Any]] = {}
    recent_calls: list[dict[str, Any]] = []

    total_s = 0.0
    total_calls = 0
    total_in = 0
    total_hit = 0
    total_miss = 0
    total_out = 0
    exact_in = 0
    exact_hit = 0
    exact_miss = 0
    exact_out = 0
    api_cost_cny = 0.0
    api_peak_cost_cny = 0.0
    api_offpeak_cost_cny = 0.0
    est_cli_cost_cny = 0.0
    sub_ref_cost_cny = 0.0
    sub_calls = 0
    sub_duration_s = 0.0
    est_cli_calls = 0
    exact_calls = 0
    est_calls = 0

    if hist_file.exists():
        for line in hist_file.read_text(encoding="utf-8", errors="replace").splitlines():
            if not line.strip():
                continue
            try:
                ev = json.loads(line)
            except json.JSONDecodeError:
                continue

            role = str(ev.get("role", "unknown"))
            dur = float(ev.get("duration_s", 0.0) or 0.0)
            p_chars = int(ev.get("prompt_chars", 0) or 0)
            o_chars = int(ev.get("output_chars", 0) or 0)
            steps = int(ev.get("agent_steps", 0) or 0)
            raw_model = str(ev.get("model") or ev.get("bin") or ev.get("cmd") or "unknown").strip()
            task_id = str(ev.get("task_id") or "-").strip() or "-"

            calc = core.estimate_event_cost(ev)
            in_tok = int(calc["input_tokens"])
            hit_tok = int(calc["cache_hit_tokens"])
            miss_tok = int(calc["cache_miss_tokens"])
            out_tok = int(calc["output_tokens"])
            tot_tok = int(calc["total_tokens"])
            cost = float(calc["cost_cny"])
            billing = str(calc["billing"])
            src = str(calc["token_source"])
            tier = str(calc.get("pricing_tier") or "standard")
            is_exact = bool(calc.get("is_exact"))

            total_calls += 1
            total_s += dur
            total_in += in_tok
            total_hit += hit_tok
            total_miss += miss_tok
            total_out += out_tok
            if is_exact:
                exact_calls += 1
                exact_in += in_tok
                exact_hit += hit_tok
                exact_miss += miss_tok
                exact_out += out_tok
            else:
                est_calls += 1

            if billing == "api":
                if is_exact:
                    api_cost_cny += cost
                    if tier == "peak":
                        api_peak_cost_cny += cost
                    elif tier == "off_peak":
                        api_offpeak_cost_cny += cost
                else:
                    est_cli_cost_cny += cost
                    est_cli_calls += 1
            elif billing == "subscription":
                sub_calls += 1
                sub_duration_s += dur
                if is_exact:
                    sub_ref_cost_cny += cost

            # 1. 按 AI 引擎/模型聚合
            eng_key = raw_model or calc["engine"]
            es = engine_stats.setdefault(eng_key, {
                "model": eng_key,
                "engine": calc["engine"],
                "billing": billing,
                "unit": calc["unit"],
                "calls": 0,
                "duration_s": 0.0,
                "input_tokens": 0,
                "cache_hit_tokens": 0,
                "cache_miss_tokens": 0,
                "output_tokens": 0,
                "total_tokens": 0,
                "cost_cny": 0.0,
                "exact_cost_cny": 0.0,
                "est_cost_cny": 0.0,
                "peak_calls": 0,
                "offpeak_calls": 0,
                "peak_cost_cny": 0.0,
                "offpeak_cost_cny": 0.0,
                "exact_calls": 0,
                "est_calls": 0,
            })
            es["calls"] += 1
            es["duration_s"] = round(es["duration_s"] + dur, 1)
            es["input_tokens"] += in_tok
            es["cache_hit_tokens"] += hit_tok
            es["cache_miss_tokens"] += miss_tok
            es["output_tokens"] += out_tok
            es["total_tokens"] += tot_tok
            es["cost_cny"] = round(es["cost_cny"] + cost, 4)
            if is_exact:
                es["exact_calls"] += 1
                es["exact_cost_cny"] = round(es["exact_cost_cny"] + cost, 4)
            else:
                es["est_calls"] += 1
                es["est_cost_cny"] = round(es["est_cost_cny"] + cost, 4)
            if tier == "peak":
                es["peak_calls"] += 1
                es["peak_cost_cny"] = round(es["peak_cost_cny"] + cost, 4)
            elif tier == "off_peak":
                es["offpeak_calls"] += 1
                es["offpeak_cost_cny"] = round(es["offpeak_cost_cny"] + cost, 4)

            # 2. 按角色聚合（仅计精确 API 花费，避免粗估污染）
            st = role_stats.setdefault(role, {
                "calls": 0, "duration_s": 0.0, "in_chars": 0, "out_chars": 0,
                "input_tokens": 0, "output_tokens": 0, "total_tokens": 0, "cost_cny": 0.0,
                "exact_calls": 0,
            })
            st["calls"] += 1
            st["duration_s"] = round(st["duration_s"] + dur, 1)
            st["in_chars"] += p_chars
            st["out_chars"] += o_chars
            st["input_tokens"] += in_tok
            st["output_tokens"] += out_tok
            st["total_tokens"] += tot_tok
            if is_exact:
                st["exact_calls"] += 1
                if billing == "api":
                    st["cost_cny"] = round(st["cost_cny"] + cost, 4)

            # 3. 按任务聚合
            if task_id and task_id != "-":
                ts_stat = by_task.setdefault(task_id, {
                    "task_id": task_id,
                    "calls": 0,
                    "duration_s": 0.0,
                    "input_tokens": 0,
                    "output_tokens": 0,
                    "total_tokens": 0,
                    "api_cost_cny": 0.0,
                    "est_cli_cost_cny": 0.0,
                    "ref_cost_cny": 0.0,
                    "models": [],
                    "exact_calls": 0,
                })
                ts_stat["calls"] += 1
                ts_stat["duration_s"] = round(ts_stat["duration_s"] + dur, 1)
                ts_stat["input_tokens"] += in_tok
                ts_stat["output_tokens"] += out_tok
                ts_stat["total_tokens"] += tot_tok
                if billing == "api":
                    if is_exact:
                        ts_stat["api_cost_cny"] = round(ts_stat["api_cost_cny"] + cost, 4)
                    else:
                        ts_stat["est_cli_cost_cny"] = round(ts_stat["est_cli_cost_cny"] + cost, 4)
                elif billing == "subscription" and is_exact:
                    ts_stat["ref_cost_cny"] = round(ts_stat["ref_cost_cny"] + cost, 4)
                if is_exact:
                    ts_stat["exact_calls"] += 1
                if eng_key and eng_key not in ts_stat["models"]:
                    ts_stat["models"].append(eng_key)

            # 兼容保留 l3_by_task
            if role.upper().startswith("L3") and task_id and task_id != "-":
                l3s = l3_by_task.setdefault(task_id, {
                    "calls": 0, "prompt_chars": 0, "output_chars": 0, "est_tokens": 0,
                    "api_calls": 0, "models": [], "cost_cny": 0.0,
                })
                l3s["calls"] += 1
                l3s["prompt_chars"] += p_chars
                l3s["output_chars"] += o_chars
                l3s["est_tokens"] += tot_tok
                if billing == "api" and is_exact:
                    l3s["cost_cny"] = round(l3s["cost_cny"] + cost, 4)
                if is_exact:
                    l3s["api_calls"] += 1
                if eng_key and eng_key not in l3s["models"]:
                    l3s["models"].append(eng_key)

            recent_calls.append({
                "ts": str(ev.get("ts") or "")[:19].replace("T", " "),
                "task_id": task_id,
                "role": role,
                "model": eng_key,
                "billing": billing,
                "steps": steps,
                "duration_s": round(dur, 1),
                "input_tokens": in_tok,
                "cache_hit_tokens": hit_tok,
                "output_tokens": out_tok,
                "total_tokens": tot_tok,
                "cost_cny": round(cost, 4),
                "token_source": src,
                "is_exact": is_exact,
                "pricing_tier": tier,
            })

    by_engine_list = sorted(
        engine_stats.values(),
        key=lambda x: (x["exact_calls"] == 0, x["billing"] != "api", -x["exact_cost_cny"], -x["total_tokens"]),
    )
    by_task_list = sorted(
        by_task.values(),
        key=lambda x: (-x["api_cost_cny"], -x["total_tokens"]),
    )

    return {
        "total_calls": total_calls,
        "total_duration_s": round(total_s, 1),
        "est_tokens": total_in + total_out,
        "input_tokens": total_in,
        "cache_hit_tokens": total_hit,
        "cache_miss_tokens": total_miss,
        "output_tokens": total_out,
        "exact_input_tokens": exact_in,
        "exact_cache_hit_tokens": exact_hit,
        "exact_cache_miss_tokens": exact_miss,
        "exact_output_tokens": exact_out,
        "exact_total_tokens": exact_in + exact_out,
        "api_cost_cny": round(api_cost_cny, 3),
        "api_peak_cost_cny": round(api_peak_cost_cny, 3),
        "api_offpeak_cost_cny": round(api_offpeak_cost_cny, 3),
        "est_cli_cost_cny": round(est_cli_cost_cny, 3),
        "est_cli_calls": est_cli_calls,
        "sub_ref_cost_cny": round(sub_ref_cost_cny, 3),
        "sub_calls": sub_calls,
        "sub_duration_s": round(sub_duration_s, 1),
        "exact_calls": exact_calls,
        "est_calls": est_calls,
        "by_engine": by_engine_list,
        "by_task": by_task_list[:40],
        "recent_calls": list(reversed(recent_calls[-25:])),
        "roles": role_stats,
        "l3_by_task": l3_by_task,
        "l3_total_tokens": sum(int(v["est_tokens"]) for v in l3_by_task.values()),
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
            summary = "连续多次未通过已熔断，由 Kimi 诊断并等待人工介入"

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


def _legacy_title_field(title: str, name: str) -> str:
    marker = f"{name}="
    if marker not in title:
        return ""
    return title.split(marker, 1)[1].split(" | ", 1)[0].strip()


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

        if title.startswith(("CLI_START L3-code", "CLI_START L3-fix", "CLI_START L3-kimi", "CLI_START L2-fix")):
            if cur_round is None or cur_round.get("outcome") != "running" or any(s["stage"] == "l3_code" for s in cur_round["steps"]):
                if cur_round is not None and cur_round.get("outcome") == "running":
                    cur_round["outcome"] = "rejected" if cur_round.get("reject_reason") else "stopped"
                round_counter += 1
                cur_round = {"round": round_counter, "started_at": ts, "steps": [], "outcome": "running"}
                flow["rounds"].append(cur_round)
            end_ln = next((ln for ln in reversed(lines) if "CLI_END " in ln), "")
            dur = 0.0
            for part in end_ln.split("|"):
                part = part.strip()
                if part.endswith("s") and part[:-1].replace(".", "", 1).isdigit():
                    dur = float(part[:-1])
            bin_name = _legacy_title_field(title, "bin") or "deepseek"
            display_name = _legacy_title_field(title, "display") or Path(bin_name).name
            upsert_step(cur_round, {
                "stage": "l3_code",
                "label": "L2 接管修复" if "L2-fix" in title else "L3 编码",
                "model": display_name,
                "status": "warn" if "[STALL_TIMEOUT]" in blk else ("ok" if "code=0" in end_ln else "running"),
                "duration_s": round(dur, 1),
                "ts": ts,
                "summary": "编码完成" if "code=0" in end_ln else ("检测到静默断联" if "[STALL_TIMEOUT]" in blk else "运行中/异常"),
                "detail": "\n".join(ln for ln in lines if ln.startswith("[STDOUT]") or ln.startswith("[STDERR]"))[-2000:],
            })

        elif title.startswith("GATE_BOUNDARY") or title.startswith("QUICK_BOUNDARY"):
            rd = ensure_round(ts, r_match)
            if "changed=[]" in body:
                upsert_step(rd, {"stage": "boundary", "label": "边界检查", "model": "local", "status": "reject", "duration_s": 0.0, "ts": ts, "summary": "零改动拦截", "detail": body})
                rd["outcome"] = "rejected"
                rd["reject_by"] = "零改动门禁"
                rd["reject_reason"] = "未修改任何文件（changed=[]）"
            elif "illegal=[]" in body or title.startswith("QUICK_BOUNDARY"):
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

        elif title.startswith("GATE_VERIFY") or title.startswith("QUICK_VERIFY"):
            rd = ensure_round(ts, r_match)
            ok = "code=0" in title
            upsert_step(rd, {"stage": "verify", "label": "单元测试", "model": "local", "status": "ok" if ok else "reject", "duration_s": 0.0, "ts": ts, "summary": "全部测试通过" if ok else "测试未通过", "detail": body[:1800]})
            if not ok:
                rd["outcome"] = "rejected"
                rd["reject_by"] = "单元测试"
                rd["reject_reason"] = body[-500:]

        elif title.startswith("GATE_R_REVIEW") or title.startswith("QUICK_R_REVIEW"):
            rd = ensure_round(ts, r_match)
            ok = "approved=True" in title
            r_display = _legacy_title_field(title, "display") or "未记录模型"
            upsert_step(rd, {"stage": "r_review", "label": "R 代码检查", "model": r_display, "status": "ok" if ok else "reject", "duration_s": 0.0, "ts": ts, "summary": "代码检查通过" if ok else "代码检查打回", "detail": body[:2000]})
            if not ok:
                rd["outcome"] = "rejected"
                rd["reject_by"] = "R 代码检查"
                rd["reject_reason"] = body[:1000]

        elif title.startswith("GATE_L2_REVIEW") or title.startswith("GATE_KIMI_REVIEW"):
            rd = ensure_round(ts, r_match)
            ok = "approved=True" in title
            is_final = title.startswith("GATE_KIMI_REVIEW")
            label = "Kimi 独立终审" if is_final else "L2 内容验收"
            reason_ln = next((ln[7:].strip() for ln in body.splitlines() if ln.startswith("reason=")), body[:500])
            upsert_step(rd, {"stage": "l2_review", "label": label, "model": "kimi", "status": "ok" if ok else "reject", "duration_s": 0.0, "ts": ts, "summary": "终审通过" if ok and is_final else ("终审打回" if is_final else ("内容与效果通过" if ok else "内容/效果打回")), "detail": body[:2000]})
            if ok:
                rd["outcome"] = "passed"
                flow["status"] = "done"
            else:
                rd["outcome"] = "rejected"
                rd["reject_by"] = label
                rd["reject_reason"] = reason_ln[:1000]

        elif title.startswith("TASK_BLOCKED"):
            flow["status"] = "blocked"
            flow["escalation"] = {"ts": ts, "advice": body[:2000]}

    return flow


def _normalize_flow_rounds(root: Path, task_id: str, flow: dict[str, Any]) -> dict[str, Any]:
    """强约束：任何任务最多只有最后一轮（且该任务确实在运行中）允许显示 outcome='running'，历史前序轮次绝不允许并存多个进行中。"""
    rounds = flow.get("rounds") or []
    for idx, rd in enumerate(rounds):
        if rd.get("outcome") == "passed" or any(s.get("stage") == "commit" and s.get("status") == "ok" for s in rd.get("steps", [])):
            rounds = rounds[: idx + 1]
            rd["outcome"] = "passed"
            break
    live = read_live_state(root)
    is_this_live = (live.get("status") in ("running", "reconnecting")) and (live.get("task_id") == task_id)
    for i, rd in enumerate(rounds):
        is_last = (i == len(rounds) - 1)
        if rd.get("outcome") == "running" and (not is_last or not is_this_live):
            rd["outcome"] = "rejected" if rd.get("reject_reason") else "stopped"
            for st in rd.get("steps", []):
                if st.get("status") == "running":
                    st["status"] = "warn"
    flow["rounds"] = rounds
    return flow


def load_task_flow(root: Path, task_id: str, log_path: Optional[Path]) -> dict[str, Any]:
    if task_id and task_id not in ("-", "system"):
        flow_file = core.ai_paths(root)["tasks_dir"] / core._safe_task_id(task_id) / "flow.json"
        if flow_file.exists():
            try:
                flow = json.loads(flow_file.read_text(encoding="utf-8"))
                return _normalize_flow_rounds(root, task_id, flow)
            except Exception:
                pass
    if log_path and log_path.exists():
        flow = build_flow_from_legacy_log(task_id or log_path.stem, log_path.read_text(encoding="utf-8", errors="replace"))
        return _normalize_flow_rounds(root, task_id or log_path.stem, flow)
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

    cfg = core.load_config(root) if paths["config"].exists() else core.apply_global_defaults_to_config(core.DEFAULT_CONFIG)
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
    gh_status = core.get_github_status(root, cfg, check_gh_auth=False) if is_git else {
        "branch": "", "branches": [], "is_protected": False, "has_remote": False, "remote_url": "",
        "web_base": "", "compare_url": "", "ahead": 0, "behind": 0,
        "dirty_count": 0, "dirty_total": 0, "dirty_summary": {"added": 0, "modified": 0, "deleted": 0},
        "dirty_files": [], "last_commit": {}, "recent_commits": [],
        "gh_installed": False, "gh_authed": None, "auto_push": True, "auto_pr": False, "last_push": {},
    }
    if is_git:
        dirty_count = int(gh_status.get("dirty_count", dirty_count))
    role_bins = {
        "l1": _detect_role_engine(cfg.get("l1_cmd") or [], "agy"),
        "l2": _detect_role_engine(cfg.get("l2_cmd") or [], "kimi"),
        "r": _detect_role_engine(cfg.get("r_cmd") or [], "deepseek"),
        "l3": _detect_role_engine(cfg.get("l3_cmd") or cfg.get("l3a_cmd") or [], "deepseek"),
        "ui_polish": _detect_role_engine(cfg.get("ui_polish_cmd") or [], "same") if cfg.get("ui_polish_cmd") else "same",
        "l3_retry": _detect_role_engine(cfg.get("l3_retry_cmd") or [], "same") if cfg.get("l3_retry_cmd") else "same",
        "l3_kimi": _detect_role_engine(cfg.get("l3_kimi_cmd") or core.DEFAULT_CONFIG["l3_kimi_cmd"], "kimi"),
        "final_review": _detect_role_engine(cfg.get("final_review_cmd") or core.DEFAULT_CONFIG["final_review_cmd"], "kimi"),
    }
    role_models = dict(core.DEFAULT_CONFIG.get("role_models", {}))
    role_models.update(cfg.get("role_models") or {})
    if not role_models.get("l3") and role_models.get("l3a"):
        role_models["l3"] = role_models["l3a"]
    role_models.pop("l3a", None)
    role_models.pop("l3b", None)

    return {
        "dir": str(root),
        "name": root.name,
        "is_git": is_git,
        "branch": branch,
        "dirty_count": dirty_count,
        "recent_projects": load_recent_projects(root),
        "config": cfg,
        "models": {"bins": role_bins, "models": role_models, "ollama_models": _list_ollama_models(core.get_configured_ollama_base_url(cfg))},
        "github": gh_status,
        "spec": spec,
        "blueprint_summary": core.load_blueprint_summary(root),
        "tasks": tasks,
        "memory": memory,
        "lessons": core.parse_project_lessons(memory),
        "lessons_max": core.MAX_PROJECT_LESSONS,
        "memory_has_legacy_handoff": "## Handoff Notes" in memory or "## Product North Star" in memory,
        "discovery": discovery,
        "logs_list": logs_list,
        "report": build_report_data(root),
        "job": JOBS.snapshot(),
        "run_guide": core.load_run_guide(root),
        "app_runner": APPS.snapshot(str(root)),
        "live": read_live_state(root),
        "checkpoint": core.load_checkpoint(root),
        "central_error_count": core.load_central_errors(limit=1)["total"],
        "spec_diff": core.get_spec_history_and_diff(root),
        "server_stale": max(Path(__file__).stat().st_mtime, RUN_PY.stat().st_mtime) > SERVER_BOOT_MTIME + 0.5,
    }


def _detect_role_engine(cmd: list[str], default_bin: str) -> str:
    if not cmd:
        return default_bin
    joined = " ".join(str(x) for x in cmd).lower()
    if "11434" in joined or "--api-key ollama" in joined:
        return "ollama"
    return Path(cmd[0]).name


def _list_ollama_models(base_url: str = "") -> list[str]:
    ok, models, _ = core.list_ollama_models_http(base_url, timeout=1.2)
    if ok and models:
        return models
    oll_bin = core.resolve_cli_binary("ollama")
    if not oll_bin:
        return []
    try:
        res = subprocess.run([oll_bin, "list"], capture_output=True, text=True, timeout=2.5)
        if res.returncode != 0:
            return []
        found: list[str] = []
        for ln in res.stdout.splitlines()[1:]:
            parts = ln.strip().split()
            if parts:
                found.append(parts[0])
        return found
    except Exception:
        return []


def _canonical_cmd_for_bin(bin_name: str, role_key: str, ollama_base_url: str = "") -> list[str]:
    b = (bin_name or "").strip().lower()
    if b == "ollama":
        eff_url = core.normalize_ollama_base_url(ollama_base_url) if ollama_base_url else core.get_configured_ollama_base_url()
        base = ["deepseek", "--base-url", eff_url, "--api-key", "ollama", "--workspace", ".", "--no-global"]
        if role_key == "r":
            base.append("--read-only")
        base += ["--quiet", "--max-steps", "{max_steps}", "--prompt", "{prompt}"]
        return base
    if b == "deepseek":
        base = ["deepseek", "--workspace", ".", "--no-global"]
        if role_key == "r":
            base.append("--read-only")
        base += ["--quiet", "--max-steps", "{max_steps}", "--prompt", "{prompt}"]
        return base
    if b == "kimi":
        return ["kimi", "-p", "{prompt}"]
    if b == "claude":
        return ["claude", "-p", "{prompt}"]
    if b == "codex":
        return ["codex", "exec", "{prompt}"]
    return [bin_name.strip() or "agy", "-p", "{prompt}"]


def make_handler(default_root: Path):
    class AITeamHandler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:
            return  # 保持终端安静

        def _send_json(self, data: Any, status: int = HTTPStatus.OK) -> None:
            raw = json.dumps(data, ensure_ascii=False).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Cache-Control", "no-store, no-cache, must-revalidate")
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
                    self.send_header("Cache-Control", "no-store, no-cache, must-revalidate")
                    self.send_header("Content-Length", str(len(html)))
                    self.end_headers()
                    self.wfile.write(html)
                    return

                if parsed.path == "/api/state":
                    root = self._resolve_dir(qs.get("dir", [None])[0])
                    self._send_json(collect_project_state(root))
                    return

                if parsed.path == "/api/github/status":
                    root = self._resolve_dir(qs.get("dir", [None])[0])
                    cfg = core.load_config(root)
                    self._send_json({"ok": True, "github": core.get_github_status(root, cfg, check_gh_auth=True)})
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

                if parsed.path == "/api/spec/diff":
                    root = self._resolve_dir(qs.get("dir", [None])[0])
                    base_ver = qs.get("base", [""])[0] or None
                    self._send_json(core.get_spec_history_and_diff(root, base_ver=base_ver))
                    return

                if parsed.path == "/api/errors":
                    project = qs.get("project", [""])[0]
                    limit = int(qs.get("limit", ["80"])[0])
                    self._send_json(core.load_central_errors(project=project, limit=limit))
                    return

                if parsed.path == "/api/app/status":
                    root = self._resolve_dir(qs.get("dir", [None])[0])
                    self._send_json({
                        "ok": True,
                        "guide": core.load_run_guide(root),
                        "runner": APPS.snapshot(str(root)),
                    })
                    return

                if parsed.path == "/api/config/providers":
                    root = self._resolve_dir(qs.get("dir", [None])[0])
                    cfg = core.load_config(root) if core.ai_paths(root)["config"].exists() else core.apply_global_defaults_to_config(core.DEFAULT_CONFIG)
                    self._send_json({"ok": True, **core.probe_providers_environment(root, cfg)})
                    return

                if parsed.path == "/api/billing/deepseek-balance":
                    root = self._resolve_dir(qs.get("dir", [None])[0])
                    cfg = core.load_config(root) if core.ai_paths(root)["config"].exists() else core.apply_global_defaults_to_config(core.DEFAULT_CONFIG)
                    self._send_json(core.fetch_deepseek_balance(cfg))
                    return

                if parsed.path == "/api/artifact":
                    root = self._resolve_dir(qs.get("dir", [None])[0])
                    rel = str(qs.get("path", [""])[0] or "").strip().lstrip("/")
                    target = (root / rel).resolve()
                    ai_root = (root / ".ai").resolve()
                    if not rel or ai_root not in target.parents or not target.is_file():
                        self._send_json({"error": "Not Found"}, status=HTTPStatus.NOT_FOUND)
                        return
                    data = target.read_bytes()
                    ext_low = target.suffix.lower()
                    ctype = core.ALLOWED_IMAGE_EXTS.get(ext_low) or ("application/json; charset=utf-8" if ext_low == ".json" else "application/octet-stream")
                    self.send_response(HTTPStatus.OK)
                    self.send_header("Content-Type", ctype)
                    self.send_header("Cache-Control", "no-store, no-cache, must-revalidate")
                    self.send_header("Content-Length", str(len(data)))
                    self.end_headers()
                    self.wfile.write(data)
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

                if parsed.path == "/api/uploads/image":
                    saved = core.save_uploaded_image(
                        root,
                        data_url=str(payload.get("data_url") or payload.get("data") or ""),
                        filename=str(payload.get("filename") or "pasted.png"),
                    )
                    cfg = core.load_config(root) if core.ai_paths(root)["config"].exists() else core.apply_global_defaults_to_config(core.DEFAULT_CONFIG)
                    rm = cfg.get("role_models") or {}
                    l1_vis = core.is_vision_capable_cmd(cfg.get("l1_cmd") or [], str(rm.get("l1") or ""))
                    l2_vis = core.is_vision_capable_cmd(cfg.get("l2_cmd") or [], str(rm.get("l2") or ""))
                    up_cmd = cfg.get("ui_polish_cmd") or []
                    up_vis = core.is_vision_capable_cmd(up_cmd, str(rm.get("ui_polish") or "")) if up_cmd else (l2_vis or l1_vis)
                    from urllib.parse import quote
                    saved["url"] = f"/api/artifact?dir={quote(str(root))}&path={quote(saved['path'])}"
                    saved["l1_vision_ok"] = l1_vis
                    saved["l2_vision_ok"] = l2_vis
                    saved["ui_polish_vision_ok"] = up_vis
                    self._send_json({"ok": True, "image": saved})
                    return

                if parsed.path == "/api/l1/discover":
                    goal = str(payload.get("goal", "")).strip()
                    qa_history = payload.get("qa_history") or []
                    images = [str(x).strip() for x in (payload.get("images") or []) if str(x).strip()]
                    round_no = int(payload.get("round_no", len(qa_history) + 1))
                    if not goal:
                        raise ValueError("请输入你的项目想法")
                    cfg = core.preflight_check_models(root, core.ensure_initialized(root), ["l1"])
                    turn = core.l1_discovery_turn(root, cfg, goal, qa_history, round_no, images=images or None)
                    paths = core.ai_paths(root)
                    paths["discovery"].write_text(
                        json.dumps({"goal": goal, "qa_history": qa_history, "images": images, "last_turn": turn}, ensure_ascii=False, indent=2),
                        encoding="utf-8",
                    )
                    self._send_json({"ok": True, "turn": turn})
                    return

                if parsed.path == "/api/l1/draft":
                    goal = str(payload.get("goal", "")).strip()
                    qa_history = payload.get("qa_history") or []
                    north_star = payload.get("north_star") or []
                    images = [str(x).strip() for x in (payload.get("images") or []) if str(x).strip()]
                    if not goal:
                        raise ValueError("缺少项目目标")
                    cfg = core.preflight_check_models(root, core.ensure_initialized(root), ["l1"])
                    spec_path = core.ai_paths(root)["spec"]
                    old_spec = spec_path.read_text(encoding="utf-8") if spec_path.exists() else ""
                    old_sum = core.load_blueprint_summary(root) if old_spec.strip() else None
                    spec_text = core.l1_generate_blueprint(root, cfg, goal, qa_history=qa_history, images=images or None)
                    spec_path.write_text(spec_text, encoding="utf-8")
                    new_sum = core.load_blueprint_summary(root)
                    core.save_spec_snapshot(root, old_spec, spec_text, note=f"L1 生成蓝图：{goal[:60]}", old_summary=old_sum, new_summary=new_sum)
                    core.append_north_star(root, north_star)
                    self._send_json({
                        "ok": True,
                        "spec": spec_text,
                        "blueprint_summary": new_sum,
                        "spec_diff": core.get_spec_history_and_diff(root),
                    })
                    return

                if parsed.path == "/api/l1/refine":
                    note = str(payload.get("note", "")).strip()
                    images = [str(x).strip() for x in (payload.get("images") or []) if str(x).strip()]
                    if not note:
                        raise ValueError("请输入修订意见")
                    cfg = core.preflight_check_models(root, core.ensure_initialized(root), ["l1"])
                    spec_text = core.l1_refine_spec(root, cfg, note, images=images or None)
                    self._send_json({
                        "ok": True,
                        "spec": spec_text,
                        "blueprint_summary": core.load_blueprint_summary(root),
                        "spec_diff": core.get_spec_history_and_diff(root),
                    })
                    return

                if parsed.path == "/api/l1/refine-chat":
                    message = str(payload.get("message", "")).strip()
                    chat_history = payload.get("chat_history") or []
                    images = [str(x).strip() for x in (payload.get("images") or []) if str(x).strip()]
                    if not message and not images:
                        raise ValueError("请先输入你想调整蓝图的想法或附带参考图片")
                    cfg = core.preflight_check_models(root, core.ensure_initialized(root), ["l1"])
                    turn = core.l1_refine_chat_turn(root, cfg, message or "请结合我附带的参考图片评估并建议蓝图调整方案", chat_history=chat_history, images=images or None)
                    self._send_json({"ok": True, "turn": turn})
                    return

                if parsed.path == "/api/l1/task-chat":
                    message = str(payload.get("message", "")).strip()
                    chat_history = payload.get("chat_history") or []
                    images = [str(x).strip() for x in (payload.get("images") or []) if str(x).strip()]
                    if not message and not images:
                        raise ValueError("请先输入你想咨询或调整任务的问题或附带图片")
                    cfg = core.preflight_check_models(root, core.ensure_initialized(root), ["l1"])
                    turn = core.l1_task_chat_turn(root, cfg, message or "请结合我附带的界面截图分析需要调整或补充哪些任务", chat_history=chat_history, images=images or None)
                    self._send_json({"ok": True, "turn": turn})
                    return

                if parsed.path == "/api/l1/summarize":
                    cfg = core.preflight_check_models(root, core.ensure_initialized(root), ["l1"])
                    summary = core.l1_distill_blueprint_summary(root, cfg)
                    self._send_json({
                        "ok": True,
                        "blueprint_summary": summary,
                        "spec_diff": core.get_spec_history_and_diff(root),
                    })
                    return

                if parsed.path == "/api/spec/save":
                    core.ensure_initialized(root)
                    spec_path = core.ai_paths(root)["spec"]
                    old_spec = spec_path.read_text(encoding="utf-8") if spec_path.exists() else ""
                    old_sum = core.load_blueprint_summary(root) if old_spec.strip() else None
                    spec_text = str(payload.get("spec", ""))
                    spec_path.write_text(spec_text, encoding="utf-8")
                    new_sum = core.save_blueprint_summary(root, core.extract_blueprint_summary_from_spec(spec_text, fallback_name=root.name))
                    core.save_spec_snapshot(root, old_spec, spec_text, note="手动编辑保存", old_summary=old_sum, new_summary=new_sum)
                    self._send_json({
                        "ok": True,
                        "blueprint_summary": new_sum,
                        "spec_diff": core.get_spec_history_and_diff(root),
                    })
                    return

                if parsed.path == "/api/tasks/save":
                    core.ensure_initialized(root)
                    tasks = payload.get("tasks")
                    if not isinstance(tasks, list):
                        raise ValueError("tasks 必须是 JSON 数组")
                    core.save_tasks(root, tasks)
                    if payload.get("reset_task_id"):
                        core.clear_checkpoint(root, only_task=str(payload["reset_task_id"]))
                    self._send_json({"ok": True})
                    return

                if parsed.path == "/api/tasks/delete":
                    core.ensure_initialized(root)
                    del_tid = str(payload.get("task_id") or "").strip()
                    if not del_tid:
                        raise ValueError("缺少 task_id")
                    tasks_p = core.ai_paths(root)["tasks"]
                    if not tasks_p.exists():
                        raise ValueError("当前项目尚无 tasks.json")
                    cur_tasks = json.loads(tasks_p.read_text(encoding="utf-8"))
                    target = next((x for x in cur_tasks if str(x.get("id") or "") == del_tid), None)
                    if target is None:
                        raise ValueError(f"未找到任务 {del_tid}")
                    if target.get("status") == "done":
                        raise ValueError(f"已完成任务 {del_tid} 已锁定，禁止删除")
                    kept = []
                    for x in cur_tasks:
                        if str(x.get("id") or "") == del_tid:
                            continue
                        if isinstance(x.get("depends_on"), list):
                            x["depends_on"] = [d for d in x["depends_on"] if str(d) != del_tid]
                        kept.append(x)
                    core.save_tasks(root, kept)
                    core.clear_checkpoint(root, only_task=del_tid)
                    self._send_json({"ok": True, "deleted": del_tid, "state": collect_project_state(root)})
                    return

                if parsed.path == "/api/tasks/retry-with-advice":
                    core.ensure_initialized(root)
                    tid = str(payload.get("task_id") or "").strip()
                    advice_note = str(payload.get("advice") or "").strip()
                    files_override = [str(f).strip() for f in (payload.get("files") or []) if str(f).strip()]
                    verify_override = str(payload.get("verify_cmd") or "").strip()
                    if not tid:
                        raise ValueError("缺少 task_id")
                    tasks_p = core.ai_paths(root)["tasks"]
                    if not tasks_p.exists():
                        raise ValueError("当前项目尚无 tasks.json")
                    cur_tasks = json.loads(tasks_p.read_text(encoding="utf-8"))
                    target = next((x for x in cur_tasks if str(x.get("id") or "") == tid), None)
                    if target is None:
                        raise ValueError(f"未找到任务 {tid}")
                    target["status"] = "todo"
                    target["retries"] = 0
                    target["esc_stage"] = "escalation_resume" if advice_note else "l3_normal"
                    target["l2_guide_rounds"] = 0
                    target["attempt_history"] = []
                    target.pop("escalation_auto_resumed", None)
                    if advice_note:
                        target["escalation_advice"] = advice_note[:2500]
                        target["last_feedback"] = advice_note[:2500]
                    if files_override:
                        target["files"] = files_override
                    if verify_override:
                        target["verify_cmd"] = verify_override
                    core.save_tasks(root, cur_tasks)
                    core.clear_checkpoint(root, only_task=tid)
                    args = ["exec", "-C", str(root), "--task", tid, "--allow-dirty"]
                    ok, msg = JOBS.start("exec", root, args)
                    self._send_json(
                        {"ok": ok, "message": msg, "job": JOBS.snapshot(), "state": collect_project_state(root)},
                        status=HTTPStatus.OK if ok else HTTPStatus.CONFLICT,
                    )
                    return

                if parsed.path == "/api/memory/save":
                    core.ensure_initialized(root)
                    mem_text = str(payload.get("memory", ""))
                    lessons = core.parse_project_lessons(mem_text)
                    final_list = core.save_project_lessons(root, lessons)
                    self._send_json({"ok": True, "lessons": final_list, "state": collect_project_state(root)})
                    return

                if parsed.path == "/api/lessons/add":
                    core.ensure_initialized(root)
                    rule = str(payload.get("rule", "")).strip()
                    if len(rule) < 4:
                        raise ValueError("请输入具体的避坑铁律（至少 4 个字）")
                    mem_file = core.ai_paths(root)["memory"]
                    cur = core.parse_project_lessons(mem_file.read_text(encoding="utf-8")) if mem_file.exists() else []
                    cur.append(rule)
                    final_list = core.save_project_lessons(root, cur)
                    self._send_json({"ok": True, "lessons": final_list, "state": collect_project_state(root)})
                    return

                if parsed.path == "/api/lessons/delete":
                    core.ensure_initialized(root)
                    idx = payload.get("index")
                    mem_file = core.ai_paths(root)["memory"]
                    cur = core.parse_project_lessons(mem_file.read_text(encoding="utf-8")) if mem_file.exists() else []
                    if isinstance(idx, int) and 0 <= idx < len(cur):
                        cur.pop(idx)
                    final_list = core.save_project_lessons(root, cur)
                    self._send_json({"ok": True, "lessons": final_list, "state": collect_project_state(root)})
                    return

                if parsed.path == "/api/lessons/clean":
                    core.ensure_initialized(root)
                    mem_file = core.ai_paths(root)["memory"]
                    cur = core.parse_project_lessons(mem_file.read_text(encoding="utf-8")) if mem_file.exists() else []
                    final_list = core.save_project_lessons(root, cur)
                    self._send_json({"ok": True, "lessons": final_list, "state": collect_project_state(root)})
                    return

                if parsed.path == "/api/run/sync-blueprint":
                    core.ensure_initialized(root)
                    scope = core.build_blueprint_sync_scope(root)
                    args = ["plan", "-C", str(root), "--", scope]
                    ok, msg = JOBS.start("plan", root, args)
                    self._send_json({"ok": ok, "message": msg, "job": JOBS.snapshot()}, status=HTTPStatus.OK if ok else HTTPStatus.CONFLICT)
                    return

                if parsed.path == "/api/run/plan":
                    scope = str(payload.get("scope", "")).strip()
                    if not scope:
                        raise ValueError("请输入要新增、修改或删除的任务需求")
                    args = ["plan", "-C", str(root)]
                    if payload.get("fresh"):
                        args.append("--fresh")
                    elif payload.get("replan"):
                        args.append("--replan")
                    elif payload.get("append"):
                        args.append("--append")
                    args.extend(["--", scope])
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
                    ok, msg = JOBS.start("exec", root, args)
                    self._send_json({"ok": ok, "message": msg, "job": JOBS.snapshot()}, status=HTTPStatus.OK if ok else HTTPStatus.CONFLICT)
                    return

                if parsed.path == "/api/run/quick":
                    goal = str(payload.get("goal", "")).strip()
                    images = [str(x).strip() for x in (payload.get("images") or []) if str(x).strip()]
                    if not goal and not images:
                        raise ValueError("请输入要快速修复的问题描述或附带截图")
                    if not goal:
                        goal = "请根据我附带的截图定位并修复界面排版/交互/报错问题"
                    args = ["quick", "-C", str(root)]
                    files = [f.strip() for f in (payload.get("files") or []) if str(f).strip()]
                    if files:
                        args.extend(["--files", *files])
                    if payload.get("verify_cmd") is not None and str(payload.get("verify_cmd")).strip():
                        args.extend(["--verify", str(payload["verify_cmd"]).strip()])
                    if payload.get("for_task") and str(payload.get("for_task")).strip():
                        args.extend(["--for-task", str(payload["for_task"]).strip()])
                    for im in images[:4]:
                        args.extend(["--image", im])
                    if payload.get("no_review"):
                        args.append("--no-review")
                    if payload.get("no_commit"):
                        args.append("--no-commit")
                    if payload.get("allow_dirty"):
                        args.append("--allow-dirty")
                    args.extend(["--", goal])
                    ok, msg = JOBS.start("quick", root, args)
                    self._send_json({"ok": ok, "message": msg, "job": JOBS.snapshot()}, status=HTTPStatus.OK if ok else HTTPStatus.CONFLICT)
                    return

                if parsed.path == "/api/run/ui-polish":
                    note = str(payload.get("note", "")).strip()
                    images = [str(x).strip() for x in (payload.get("images") or []) if str(x).strip()]
                    engine = str(payload.get("engine") or "").strip()
                    model = str(payload.get("model") or "").strip()
                    args = ["polish", "-C", str(root)]
                    for im in images[:4]:
                        args.extend(["--image", im])
                    if engine and engine.lower() not in ("auto", "same"):
                        args.extend(["--engine", engine])
                    if model:
                        args.extend(["--model", model])
                    if payload.get("auto_capture") is False:
                        args.append("--no-capture")
                    if payload.get("no_commit"):
                        args.append("--no-commit")
                    if payload.get("allow_dirty", True):
                        args.append("--allow-dirty")
                    if note:
                        args.extend(["--", note])
                    ok, msg = JOBS.start("polish", root, args)
                    self._send_json({"ok": ok, "message": msg, "job": JOBS.snapshot()}, status=HTTPStatus.OK if ok else HTTPStatus.CONFLICT)
                    return

                if parsed.path == "/api/run/compact":
                    ok, msg = JOBS.start("compact", root, ["memory", "-C", str(root), "--compact"])
                    self._send_json({"ok": ok, "message": msg, "job": JOBS.snapshot()}, status=HTTPStatus.OK if ok else HTTPStatus.CONFLICT)
                    return

                if parsed.path == "/api/config/models":
                    is_git_code, is_git_out, _ = core.sh(["git", "rev-parse", "--is-inside-work-tree"], cwd=root)
                    is_git_dir = is_git_code == 0 and is_git_out == "true"
                    cfg = core.ensure_initialized(root) if is_git_dir else core.apply_global_defaults_to_config(core.DEFAULT_CONFIG)
                    new_models = dict(payload.get("models") or {})
                    new_bins = dict(payload.get("bins") or {})
                    if "l3" not in new_models and "l3a" in new_models:
                        new_models["l3"] = new_models["l3a"]
                    if "l3" not in new_bins and "l3a" in new_bins:
                        new_bins["l3"] = new_bins["l3a"]
                    explicit_l3_mode = str(payload.get("l3_mode") or "").strip().lower()
                    if explicit_l3_mode and explicit_l3_mode not in core.L3_MODES:
                        raise ValueError(f"不支持的 L3 模式：{explicit_l3_mode}")
                    role_models = dict(core.DEFAULT_CONFIG.get("role_models", {}))
                    role_models.update(cfg.get("role_models") or {})
                    oll_url = core.get_configured_ollama_base_url(cfg)
                    for rk in ("l1", "l2", "r", "l3", "ui_polish", "l3_retry", "l3_kimi", "final_review"):
                        if rk in new_models:
                            role_models[rk] = str(new_models.get(rk) or "").strip()
                        if rk == "ui_polish" and rk in new_bins:
                            u_bin = str(new_bins.get("ui_polish") or "").strip().lower()
                            if not u_bin or u_bin in ("same", "auto"):
                                cfg["ui_polish_cmd"] = []
                                role_models["ui_polish"] = ""
                            else:
                                cur_cmd = cfg.get("ui_polish_cmd") or []
                                cur_bin = _detect_role_engine(cur_cmd, "") if cur_cmd else ""
                                if cur_bin != u_bin or not cur_cmd:
                                    cfg["ui_polish_cmd"] = _canonical_cmd_for_bin(u_bin, "ui_polish", ollama_base_url=oll_url)
                            continue
                        if rk == "l3_retry" and str(new_bins.get(rk) or "").strip() == "same":
                            cfg.pop("l3_retry_cmd", None)
                            role_models["l3_retry"] = ""
                            continue
                        if rk in new_bins and str(new_bins.get(rk) or "").strip():
                            target_bin = str(new_bins[rk]).strip()
                            cur_cmd = cfg.get(f"{rk}_cmd") or []
                            cur_bin = _detect_role_engine(cur_cmd, "")
                            if cur_bin != target_bin or f"{rk}_cmd" not in cfg:
                                cfg[f"{rk}_cmd"] = _canonical_cmd_for_bin(target_bin, rk, ollama_base_url=oll_url)

                    # 极简 5 卡联动规则（Option A）：未单独配置的次级角色自动跟随对应核心角色
                    if "l3_retry" not in new_bins:
                        cfg["l3_retry_cmd"] = list(cfg.get("l3_cmd") or core.DEFAULT_CONFIG["l3_cmd"])
                        role_models["l3_retry"] = role_models.get("l3", "")
                    if "l3_kimi" not in new_bins:
                        cfg["l3_kimi_cmd"] = list(cfg.get("l2_cmd") or core.DEFAULT_CONFIG["l2_cmd"])
                        role_models["l3_kimi"] = role_models.get("l2", "")
                    if "final_review" not in new_bins:
                        # 独立终审自动使用 L2 同款引擎与模型，但每次调用均新开独立干净会话，杜绝自写自审
                        cfg["final_review_cmd"] = list(cfg.get("l2_cmd") or core.DEFAULT_CONFIG["l2_cmd"])
                        role_models["final_review"] = role_models.get("l2", "")

                    # 根据 L3 引擎自动推导本地/云端标识；任何自定义/非默认组合标记 l3_custom=True 防止 normalize 覆盖
                    l3_cmd = cfg.get("l3_cmd") or []
                    l3_local = core.is_local_l3_cmd(l3_cmd)
                    l3_bin = _detect_role_engine(l3_cmd, "")
                    retry_cmd = cfg.get("l3_retry_cmd") or []
                    retry_bin = _detect_role_engine(retry_cmd, "") if retry_cmd else "same"

                    if l3_local:
                        cfg["l3_local_cmd"] = list(l3_cmd)
                        role_models["l3_local"] = role_models.get("l3", "")
                    elif l3_bin == "deepseek":
                        cfg["l3_deepseek_cmd"] = list(l3_cmd)
                        role_models["l3_deepseek"] = role_models.get("l3", "")
                    if retry_cmd and not core.is_local_l3_cmd(retry_cmd) and retry_bin == "deepseek":
                        cfg["l3_deepseek_cmd"] = list(retry_cmd)
                        if role_models.get("l3_retry"):
                            role_models["l3_deepseek"] = role_models["l3_retry"]

                    l3_mode = explicit_l3_mode or ("local" if l3_local else "cloud")
                    inferred_mode = (l3_mode if l3_mode in ("local", "hybrid") else "local") if l3_local else "cloud"
                    explicit_custom = (
                        l3_bin not in ("ollama", "deepseek")
                        or (l3_local and "l3_retry" not in new_bins)
                        or (bool(retry_cmd) and retry_bin not in ("deepseek", "same"))
                        or (bool(role_models.get("l3_retry")) and role_models.get("l3_retry") != role_models.get("l3_deepseek"))
                        or str(new_bins.get("l3_retry") or "").strip() == "same"
                    )
                    if explicit_custom:
                        cfg["l3_custom"] = True
                        cfg["l3_mode"] = inferred_mode
                        cfg["role_models"] = role_models
                        cfg = core.normalize_l3_config(cfg)
                    else:
                        cfg.pop("l3_custom", None)
                        cfg["l3_mode"] = inferred_mode
                        cfg["role_models"] = role_models
                        cfg = core.normalize_l3_config(cfg)
                    if "enable_l1_assist" in payload:
                        cfg["enable_l1_assist"] = bool(payload.get("enable_l1_assist"))
                    if "auto_resume_after_escalation" in payload:
                        cfg["auto_resume_after_escalation"] = bool(payload.get("auto_resume_after_escalation"))
                    saved_global = bool(payload.get("save_as_global_default")) or (not is_git_dir)
                    if is_git_dir:
                        core.save_config(root, cfg)
                    if saved_global:
                        core.save_global_credentials({"default_profile": cfg})
                    self._send_json({
                        "ok": True,
                        "saved_global_default": saved_global,
                        "saved_global_only": not is_git_dir,
                        "state": collect_project_state(root),
                    })
                    return

                if parsed.path == "/api/config/settings":
                    cfg = core.ensure_initialized(root)
                    cfg.pop("parallel_l3_split", None)
                    if "enable_l1_assist" in payload:
                        cfg["enable_l1_assist"] = bool(payload.get("enable_l1_assist"))
                    if "auto_resume_after_escalation" in payload:
                        cfg["auto_resume_after_escalation"] = bool(payload.get("auto_resume_after_escalation"))
                    if "l3_max_steps" in payload and payload.get("l3_max_steps") is not None:
                        cfg["l3_max_steps"] = max(10, min(int(payload["l3_max_steps"]), 300))
                    core.save_config(root, cfg)
                    self._send_json({"ok": True, "state": collect_project_state(root)})
                    return

                if parsed.path == "/api/config/credentials":
                    core.save_global_credentials({
                        "api_keys": payload.get("api_keys") if isinstance(payload.get("api_keys"), dict) else None,
                        "cli_paths": payload.get("cli_paths") if isinstance(payload.get("cli_paths"), dict) else None,
                        "ollama": payload.get("ollama") if isinstance(payload.get("ollama"), dict) else None,
                    })
                    cfg = core.load_config(root) if core.ai_paths(root)["config"].exists() else core.apply_global_defaults_to_config(core.DEFAULT_CONFIG)
                    self._send_json({"ok": True, "providers": core.probe_providers_environment(root, cfg)})
                    return

                if parsed.path == "/api/config/ollama":
                    oll_global: dict[str, Any] = {}
                    norm_u: Optional[str] = None
                    if "base_url" in payload:
                        raw_u = str(payload.get("base_url") or "").strip()
                        norm_u = core.normalize_ollama_base_url(raw_u) if raw_u else core.DEFAULT_OLLAMA_BASE_URL
                        oll_global["base_url"] = norm_u
                    if payload.get("num_ctx") is not None and str(payload.get("num_ctx")).strip() != "":
                        oll_global["num_ctx"] = max(4096, min(int(payload["num_ctx"]), 131072))
                    if payload.get("num_predict") is not None and str(payload.get("num_predict")).strip() != "":
                        oll_global["num_predict"] = max(256, min(int(payload["num_predict"]), 16384))
                    if "keep_alive" in payload and str(payload.get("keep_alive") or "").strip():
                        oll_global["keep_alive"] = str(payload["keep_alive"]).strip()
                    if payload.get("idle_timeout_s") is not None and str(payload.get("idle_timeout_s")).strip() != "":
                        oll_global["idle_timeout_s"] = max(30, min(int(payload["idle_timeout_s"]), 1800))
                    if "default_model" in payload and str(payload.get("default_model") or "").strip():
                        oll_global["default_model"] = str(payload["default_model"]).strip()
                    if oll_global:
                        core.save_global_credentials({"ollama": oll_global})

                    is_git_code, is_git_out, _ = core.sh(["git", "rev-parse", "--is-inside-work-tree"], cwd=root)
                    is_git_dir = is_git_code == 0 and is_git_out == "true"
                    cfg = core.ensure_initialized(root) if is_git_dir else core.apply_global_defaults_to_config(core.DEFAULT_CONFIG)
                    if norm_u is not None:
                        cfg["ollama_base_url"] = norm_u
                        for cmd_key in ("l3_local_cmd", "l3_cmd", "l3_retry_cmd", "r_cmd", "l1_cmd", "l2_cmd", "final_review_cmd", "l3_kimi_cmd", "ui_polish_cmd"):
                            cmd_val = cfg.get(cmd_key)
                            if isinstance(cmd_val, list) and core.is_local_l3_cmd(cmd_val):
                                cfg[cmd_key] = core.apply_ollama_base_url_to_cmd(cmd_val, norm_u)
                    if "num_ctx" in oll_global:
                        cfg["ollama_num_ctx"] = oll_global["num_ctx"]
                    if "num_predict" in oll_global:
                        cfg["ollama_num_predict"] = oll_global["num_predict"]
                    if "keep_alive" in oll_global:
                        cfg["ollama_keep_alive"] = oll_global["keep_alive"]
                    if "idle_timeout_s" in oll_global:
                        cfg["ollama_idle_timeout_s"] = oll_global["idle_timeout_s"]
                    role_models = dict(core.DEFAULT_CONFIG.get("role_models") or {})
                    role_models.update(cfg.get("role_models") or {})
                    if "default_model" in oll_global:
                        dm = oll_global["default_model"]
                        role_models["l3_local"] = dm
                        if core.is_local_l3_cmd(cfg.get("l3_cmd") or []):
                            role_models["l3"] = dm
                    cfg["role_models"] = role_models
                    if payload.get("l3_mode") in core.L3_MODES:
                        cfg.pop("l3_custom", None)
                        cfg["l3_mode"] = str(payload["l3_mode"])
                        if not isinstance(cfg.get("l3_local_cmd"), list) or not core.is_local_l3_cmd(cfg.get("l3_local_cmd") or []):
                            cfg["l3_local_cmd"] = _canonical_cmd_for_bin("ollama", "l3", ollama_base_url=core.get_configured_ollama_base_url(cfg))
                        cfg = core.normalize_l3_config(cfg)
                    if is_git_dir:
                        core.save_config(root, cfg)
                    elif payload.get("l3_mode") in core.L3_MODES:
                        core.save_global_credentials({"default_profile": cfg})
                    self._send_json({
                        "ok": True,
                        "saved_global_only": not is_git_dir,
                        "state": collect_project_state(root),
                        "providers": core.probe_providers_environment(root, cfg),
                    })
                    return

                if parsed.path == "/api/config/test-provider":
                    cfg = core.load_config(root) if core.ai_paths(root)["config"].exists() else core.apply_global_defaults_to_config(core.DEFAULT_CONFIG)
                    res = core.test_provider_connection(
                        provider=str(payload.get("provider") or ""),
                        api_key=str(payload.get("api_key") or ""),
                        base_url=str(payload.get("base_url") or ""),
                        cfg=cfg,
                    )
                    self._send_json(res)
                    return

                if parsed.path == "/api/config/browser-inspect":
                    cfg = core.ensure_initialized(root)
                    bi = dict(core.DEFAULT_CONFIG["browser_inspect"])
                    bi.update(cfg.get("browser_inspect") or {})
                    if "enabled" in payload:
                        bi["enabled"] = bool(payload["enabled"])
                    if "only_frontend_tasks" in payload:
                        bi["only_frontend_tasks"] = bool(payload["only_frontend_tasks"])
                    if "visual_inspect_mode" in payload:
                        vm = str(payload.get("visual_inspect_mode") or "final_ui_only").strip().lower()
                        if vm in ("final_ui_only", "every_frontend", "manual"):
                            bi["visual_inspect_mode"] = vm
                    if "block_on_runtime_error" in payload:
                        bi["block_on_runtime_error"] = bool(payload["block_on_runtime_error"])
                    if "url" in payload:
                        bi["url"] = str(payload.get("url") or "").strip()
                    if "routes" in payload:
                        raw_r = payload.get("routes")
                        if isinstance(raw_r, list):
                            bi["routes"] = [str(x).strip() for x in raw_r if str(x).strip()] or ["/"]
                        else:
                            bi["routes"] = [x.strip() for x in str(raw_r or "").split(",") if x.strip()] or ["/"]
                    if "frontend_cmd" in payload:
                        bi["frontend_cmd"] = str(payload.get("frontend_cmd") or "").strip()
                    if "backend_cmd" in payload:
                        bi["backend_cmd"] = str(payload.get("backend_cmd") or "").strip()
                    if "backend_health_url" in payload:
                        bi["backend_health_url"] = str(payload.get("backend_health_url") or "").strip()
                    if "startup_timeout_s" in payload and payload.get("startup_timeout_s") is not None:
                        bi["startup_timeout_s"] = max(5, min(int(payload["startup_timeout_s"]), 120))
                    if "timeout_s" in payload and payload.get("timeout_s") is not None:
                        bi["timeout_s"] = max(10, min(int(payload["timeout_s"]), 120))
                    cfg["browser_inspect"] = bi
                    core.save_config(root, cfg)
                    self._send_json({"ok": True, "state": collect_project_state(root)})
                    return

                if parsed.path == "/api/run/browser-inspect":
                    cfg = core.ensure_initialized(root)
                    res = core.run_browser_inspect(root, cfg, task=None, round_no=1, force=True)
                    self._send_json({"ok": True, "result": res})
                    return

                if parsed.path == "/api/github/link":
                    ok, msg = core.github_link_remote(root, str(payload.get("url", "")))
                    self._send_json({"ok": ok, "message": msg, "github": core.get_github_status(root)}, status=HTTPStatus.OK if ok else HTTPStatus.BAD_REQUEST)
                    return

                if parsed.path == "/api/github/create":
                    ok, remote_url, msg = core.github_create_repo(
                        root,
                        str(payload.get("name", "")),
                        private=bool(payload.get("private", True)),
                        description=str(payload.get("description", "")),
                    )
                    self._send_json({"ok": ok, "remote_url": remote_url, "message": msg, "github": core.get_github_status(root)}, status=HTTPStatus.OK if ok else HTTPStatus.BAD_REQUEST)
                    return

                if parsed.path == "/api/github/branch":
                    cfg = core.ensure_initialized(root)
                    ok, br, msg = core.github_create_branch(
                        root, str(payload.get("branch", "")), cfg,
                        allow_protected=bool(payload.get("allow_protected", False)),
                    )
                    self._send_json({"ok": ok, "branch": br, "message": msg, "github": core.get_github_status(root, cfg)}, status=HTTPStatus.OK if ok else HTTPStatus.BAD_REQUEST)
                    return

                if parsed.path == "/api/github/commit":
                    cfg = core.ensure_initialized(root)
                    ok, committed_count, commit_hash, msg = core.github_commit_changes(
                        root, str(payload.get("commit_message") or "")
                    )
                    self._send_json(
                        {
                            "ok": ok,
                            "committed_count": committed_count,
                            "commit_hash": commit_hash,
                            "message": msg,
                            "github": core.get_github_status(root, cfg),
                        },
                        status=HTTPStatus.OK if ok else HTTPStatus.BAD_REQUEST,
                    )
                    return

                if parsed.path == "/api/github/pull":
                    cfg = core.ensure_initialized(root)
                    ok, msg = core.github_pull_branch(root)
                    self._send_json(
                        {"ok": ok, "message": msg, "github": core.get_github_status(root, cfg)},
                        status=HTTPStatus.OK if ok else HTTPStatus.BAD_REQUEST,
                    )
                    return

                if parsed.path == "/api/github/push":
                    cfg = core.ensure_initialized(root)
                    committed_msg = ""
                    committed_count = 0
                    commit_hash = ""
                    if payload.get("auto_commit"):
                        c_ok, c_cnt, c_hash, c_msg = core.github_commit_changes(
                            root, str(payload.get("commit_message") or "")
                        )
                        if c_ok:
                            committed_count = c_cnt
                            commit_hash = c_hash
                            committed_msg = f"已提交 {committed_count} 个改动 ({commit_hash}) 并"
                    ok, compare_url, msg = core.github_push_branch(
                        root, cfg, allow_protected=bool(payload.get("allow_protected", False))
                    )
                    self._send_json(
                        {
                            "ok": ok,
                            "compare_url": compare_url,
                            "committed_count": committed_count,
                            "commit_hash": commit_hash,
                            "message": f"{committed_msg}{msg}",
                            "github": core.get_github_status(root, cfg),
                        },
                        status=HTTPStatus.OK if ok else HTTPStatus.BAD_REQUEST,
                    )
                    return

                if parsed.path == "/api/github/pr":
                    cfg = core.ensure_initialized(root)
                    ok, pr_url, msg = core.github_create_pr(
                        root, cfg,
                        title=str(payload.get("title", "")),
                        body=str(payload.get("body", "")),
                        base=str(payload.get("base", "")),
                    )
                    self._send_json({"ok": ok, "pr_url": pr_url, "message": msg, "github": core.get_github_status(root, cfg)}, status=HTTPStatus.OK if ok else HTTPStatus.BAD_REQUEST)
                    return

                if parsed.path == "/api/github/settings":
                    cfg = core.ensure_initialized(root)
                    if "auto_push" in payload:
                        cfg["github_auto_push"] = bool(payload["auto_push"])
                    if "auto_pr" in payload:
                        cfg["github_auto_pr"] = bool(payload["auto_pr"])
                    core.save_config(root, cfg)
                    self._send_json({"ok": True, "github": core.get_github_status(root, cfg)})
                    return

                if parsed.path == "/api/errors/clear":
                    project = str(payload.get("project", "") or "").strip()
                    removed = core.clear_central_errors(project=project)
                    self._send_json({"ok": True, "removed": removed, "errors": core.load_central_errors(limit=80)})
                    return

                if parsed.path == "/api/run/stop":
                    stopped = JOBS.stop()
                    self._send_json({"ok": stopped, "job": JOBS.snapshot()})
                    return

                if parsed.path == "/api/app/start":
                    mode = str(payload.get("mode") or "run").strip().lower()
                    if mode not in ("run", "install", "build"):
                        mode = "run"
                    guide = core.load_run_guide(root)
                    explicit_cmd = str(payload.get("cmd") or "").strip()
                    cmd_key = {"run": "run_cmd", "install": "install_cmd", "build": "build_cmd"}[mode]
                    base_cmd = explicit_cmd or str(guide.get(cmd_key) or "").strip()
                    if not base_cmd:
                        raise ValueError("尚未识别到可执行命令，请在下方填写或点击「让 AI 识别启动方式」。")
                    target_cmd = base_cmd
                    extra_env: Optional[dict[str, str]] = None
                    banner_note = ""
                    alt_port_raw = payload.get("alt_port")
                    conflict_port_raw = payload.get("conflict_port")
                    if mode == "run" and alt_port_raw:
                        req_port = int(alt_port_raw)
                        chosen_port = req_port if _is_port_free(req_port) else _find_free_port(req_port)
                        old_port = int(conflict_port_raw or (req_port - 1))
                        target_cmd, extra_env = _build_alt_port_launch(root, base_cmd, old_port, chosen_port)
                        banner_note = f"检测到原端口 {old_port} 被占用，已自动改用空闲端口 {chosen_port} 启动（未修改项目代码，未影响其他进程）"
                    ok, msg = APPS.start(
                        root,
                        target_cmd,
                        mode=mode,
                        extra_env=extra_env,
                        base_cmd=base_cmd,
                        expected_url=str(guide.get("expected_url") or ""),
                        banner_note=banner_note,
                    )
                    self._send_json(
                        {"ok": ok, "message": msg, "runner": APPS.snapshot(str(root)), "guide": guide},
                        status=HTTPStatus.OK if ok else HTTPStatus.BAD_REQUEST,
                    )
                    return

                if parsed.path == "/api/app/stop":
                    stopped = APPS.stop()
                    self._send_json({"ok": True, "stopped": stopped, "runner": APPS.snapshot(str(root))})
                    return

                if parsed.path == "/api/app/guide/save":
                    saved = core.save_run_guide(root, payload, source="manual")
                    self._send_json({"ok": True, "guide": saved, "state": collect_project_state(root)})
                    return

                if parsed.path == "/api/app/guide/detect":
                    use_ai = bool(payload.get("use_ai"))
                    sync_rd = bool(payload.get("sync_readme"))
                    rd_msg = ""
                    if use_ai:
                        cfg = core.load_config(root)
                        saved, rd_msg = core.ai_generate_run_guide(root, cfg, sync_readme=sync_rd)
                    else:
                        gp = core.ai_paths(root)["run_guide"]
                        try:
                            if gp.is_file():
                                gp.unlink()
                        except Exception:
                            pass
                        fresh = core.detect_run_guide(root)
                        saved = core.save_run_guide(root, fresh, source="auto") if (fresh.get("run_cmd") or fresh.get("install_cmd")) else fresh
                        if sync_rd:
                            _, rd_msg = core.sync_readme_run_section(root, saved, force=True)
                    self._send_json({"ok": True, "guide": saved, "readme_msg": rd_msg, "state": collect_project_state(root)})
                    return

                if parsed.path == "/api/app/readme/sync":
                    guide = core.load_run_guide(root)
                    changed, msg = core.sync_readme_run_section(root, guide, force=True)
                    self._send_json({"ok": True, "changed": changed, "message": msg, "guide": core.load_run_guide(root)})
                    return

                if parsed.path == "/api/app/open-folder":
                    if sys.platform == "darwin":
                        subprocess.Popen(["open", str(root)])
                    elif os.name == "nt":
                        os.startfile(str(root))  # type: ignore[attr-defined]
                    else:
                        subprocess.Popen(["xdg-open", str(root)])
                    self._send_json({"ok": True, "dir": str(root)})
                    return

                if parsed.path == "/api/server/restart":
                    force_restart = bool(payload.get("force"))
                    if JOBS.is_running() and not force_restart:
                        self._send_json(
                            {
                                "ok": False,
                                "busy": True,
                                "action": JOBS.action,
                                "error": f"当前仍有 AI 任务（{JOBS.action or 'exec'}）正在后台运行。请先停止任务再重启，或确认强制中止并重启，避免双进程同时修改同一仓库。",
                            },
                            status=HTTPStatus.CONFLICT,
                        )
                        return
                    self._send_json({"ok": True, "message": "正在热重启后端服务..."})
                    srv = self.server

                    def _do_restart() -> None:
                        time.sleep(0.35)
                        JOBS.stop()
                        APPS.stop()
                        os.environ["AITEAM_NO_OPEN_BROWSER"] = "1"
                        try:
                            srv.server_close()
                        except Exception:
                            pass
                        os.execv(sys.executable, [sys.executable, *sys.argv])

                    threading.Thread(target=_do_restart, daemon=True).start()
                    return

                self._send_json({"error": "Not Found"}, status=HTTPStatus.NOT_FOUND)
            except SystemExit as exc:
                self._send_json({"error": str(exc)}, status=HTTPStatus.BAD_REQUEST)
            except Exception as exc:
                self._send_json({"error": str(exc)}, status=HTTPStatus.BAD_REQUEST)

    return AITeamHandler


class _ReusableHTTPServer(ThreadingHTTPServer):
    allow_reuse_address = True


def serve(root: Path, host: str = "127.0.0.1", port: int = 8765, open_browser: bool = True) -> None:
    root = root.expanduser().resolve()
    remember_project(root)
    handler = make_handler(root)
    server = None
    actual_port = port
    for candidate in range(port, port + 10):
        try:
            server = _ReusableHTTPServer((host, candidate), handler)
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
    display_host = "127.0.0.1" if host in ("0.0.0.0", "::") else host
    url = f"http://{display_host}:{actual_port}"
    print(f"AI Team 可视化控制台已启动：{url}")
    print(f"当前项目：{root}（按 Ctrl+C 退出，完全不影响终端 CLI 使用）", flush=True)
    if open_browser and not os.environ.get("AITEAM_NO_OPEN_BROWSER"):
        threading.Timer(0.5, lambda: webbrowser.open(url)).start()
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\n已停止 AI Team 可视化控制台。")
    finally:
        JOBS.stop()
        APPS.stop()
        server.server_close()


if __name__ == "__main__":
    target = Path(sys.argv[1]) if len(sys.argv) > 1 else Path.cwd()
    serve(target)
