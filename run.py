#!/usr/bin/env python3
from __future__ import annotations

import argparse
import ast
import base64
import difflib
import fnmatch
import hashlib
import json
import os
import re
import secrets
import shlex
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
import traceback
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Optional

AI_TEAM_HOME = Path(__file__).resolve().parent
PLAYBOOKS_DIR = AI_TEAM_HOME / "playbooks"
CENTRAL_ERRORS_DIR = AI_TEAM_HOME / ".ai" / "errors"

DEFAULT_LOCAL_L3_CMD: list[str] = [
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
]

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
    # 🎨 UI 视觉精修专用命令（留空 [] 表示自动跟随 L2 视觉引擎）
    "ui_polish_cmd": [],
    "max_retries": 3,
    "max_total_attempts": 6,
    "l3_max_steps": 60,
    "l3_retry_max_steps": 40,
    "quick_max_steps": 40,
    "r_max_steps": 3,
    "cli_timeout_s": 600,
    "cli_idle_timeout_s": 90,
    "lint_timeout_s": 120,
    "verify_timeout_s": 180,
    "ollama_base_url": "",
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
    # 熔断后默认自动带着精简熔断诊断续跑（最多 3 轮便宜 L3 极简纯修错：1 轮带诊断定点修 + 最多 2 轮新问题常规修；同错立停、绝不重复调 Kimi）。
    "auto_resume_after_escalation": True,
    "escalation_resume_max_rounds": 3,
    # 默认全云端流程：local=本地起步(失败2次升云端)；hybrid=首轮本地失败即升云端；cloud=全云端 DeepSeek。
    "l3_mode": "cloud",
    "use_native_deepseek_agent": True,
    "role_models": {
        "l1": "",
        "l2": "",
        "final_review": "",
        "r": "deepseek-chat",
        "l3": "deepseek-chat",
        "l3_retry": "deepseek-chat",
        "l3_local": "qwen2.5-coder:14b",
        "l3_deepseek": "deepseek-chat",
        "l3_kimi": "",
        "ui_polish": "",
    },
    "github_auto_push": True,
    "github_auto_pr": False,
    "protected_branches": ["main", "master"],
    "memory_max_chars": 1200,
    "diff_max_chars": 12000,
    "r_review_chunk_chars": 45000,
    "spec_hard_rules_max_chars": 900,
    "lint_cmd": "",
    "verify_cmd": "",
    "browser_inspect": {
        "enabled": False,
        "only_frontend_tasks": True,
        "visual_inspect_mode": "final_ui_only",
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


def _atomic_write_text(path: Path, text: str, *, mode: Optional[int] = None) -> None:
    """进程/线程安全的原子写文件：先写入同目录唯一临时文件，再用 os.replace 瞬间替换目标，
    彻底避免强退、热重启或并发读写导致 tasks.json / config.json 等关键状态文件写坏或变空。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.parent / f".{path.name}.{os.getpid()}.{threading.get_ident()}.tmp"
    try:
        tmp.write_text(text, encoding="utf-8")
        if mode is not None:
            try:
                os.chmod(tmp, mode)
            except OSError:
                pass
        os.replace(tmp, path)
        if mode is not None:
            try:
                os.chmod(path, mode)
            except OSError:
                pass
    except Exception:
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def save_config(root: Path, cfg: dict[str, Any]) -> None:
    """原子保存项目 .ai/config.json。"""
    with _STATE_LOCK:
        _atomic_write_text(
            ai_paths(root)["config"],
            json.dumps(cfg, ensure_ascii=False, indent=2),
        )


DEFAULT_OLLAMA_BASE_URL = "http://127.0.0.1:11434/v1"

PROVIDER_SPECS: dict[str, dict[str, Any]] = {
    "deepseek": {
        "label": "DeepSeek",
        "env_keys": ["DEEPSEEK_API_KEY"],
        "env_base_urls": ["DEEPSEEK_BASE_URL"],
        "default_base_url": "https://api.deepseek.com/v1",
        "supports_native_direct": True,
    },
    "kimi": {
        "label": "Kimi / Moonshot",
        "env_keys": ["KIMI_API_KEY", "MOONSHOT_API_KEY"],
        "env_base_urls": ["KIMI_BASE_URL", "MOONSHOT_BASE_URL"],
        "default_base_url": "https://api.moonshot.cn/v1",
        "supports_native_direct": False,
    },
    "anthropic": {
        "label": "Anthropic (Claude)",
        "env_keys": ["ANTHROPIC_API_KEY"],
        "env_base_urls": ["ANTHROPIC_BASE_URL"],
        "default_base_url": "https://api.anthropic.com",
        "supports_native_direct": False,
    },
    "openai": {
        "label": "OpenAI (Codex)",
        "env_keys": ["OPENAI_API_KEY"],
        "env_base_urls": ["OPENAI_BASE_URL"],
        "default_base_url": "https://api.openai.com/v1",
        "supports_native_direct": False,
    },
}

CLI_TOOL_SPECS: list[dict[str, Any]] = [
    {
        "name": "agy",
        "label": "Antigravity CLI (agy)",
        "used_by": "L1 产品蓝图与任务规划",
        "customizable": True,
        "install_hint": "请先安装 Antigravity 并启用 `agy` 命令行工具",
    },
    {
        "name": "kimi",
        "label": "Kimi CLI (kimi)",
        "used_by": "L2 验收、终审与深度排错",
        "customizable": True,
        "install_hint": "uv tool install kimi-cli 或 pip install kimi-cli",
    },
    {
        "name": "deepseek",
        "label": "DeepSeek (原生直连 / CLI)",
        "used_by": "L3 编码与 R 代码审查",
        "customizable": True,
        "install_hint": "填写上方 DeepSeek API Key 即可原生直连（无需装 CLI）",
    },
    {
        "name": "ollama",
        "label": "Ollama (本地大模型)",
        "used_by": "L3 本地 0 元离线编码/自检",
        "customizable": True,
        "install_hint": "brew install ollama && ollama serve && ollama pull qwen2.5-coder:14b",
    },
    {
        "name": "claude",
        "label": "Claude Code CLI (claude)",
        "used_by": "可选角色引擎（任意角色可切换）",
        "customizable": True,
        "install_hint": "npm install -g @anthropic-ai/claude-code",
    },
    {
        "name": "codex",
        "label": "Codex CLI (codex)",
        "used_by": "可选角色引擎（任意角色可切换）",
        "customizable": True,
        "install_hint": "npm install -g @openai/codex",
    },
    {
        "name": "git",
        "label": "Git 版本管理 (git)",
        "used_by": "自动存档、分支隔离与失败回滚",
        "customizable": False,
        "install_hint": "xcode-select --install 或 brew install git",
    },
    {
        "name": "gh",
        "label": "GitHub CLI (gh)",
        "used_by": "可选：一键建库与自动创建 PR",
        "customizable": False,
        "install_hint": "brew install gh && gh auth login",
    },
]


def credentials_file_path() -> Path:
    override = str(os.environ.get("AITEAM_CREDENTIALS_PATH") or "").strip()
    if override:
        return Path(override).expanduser()
    return Path.home() / ".aiteam" / "credentials.json"


def mask_secret(secret: str) -> str:
    s = (secret or "").strip()
    if not s:
        return ""
    if len(s) <= 8:
        return s[:2] + "*" * max(4, len(s) - 2)
    return f"{s[:4]}****{s[-4:]}"


def normalize_ollama_base_url(url: str) -> str:
    u = (url or "").strip()
    if not u:
        return DEFAULT_OLLAMA_BASE_URL
    if "://" not in u:
        u = "http://" + u
    u = u.rstrip("/")
    if u.endswith("/api/tags"):
        u = u[: -len("/api/tags")]
    elif u.endswith("/api/chat"):
        u = u[: -len("/api/chat")]
    if not u.endswith("/v1"):
        u = f"{u}/v1"
    return u


def ollama_native_root(base_url: str) -> str:
    u = normalize_ollama_base_url(base_url)
    return u[:-3] if u.endswith("/v1") else u


def _empty_global_credentials() -> dict[str, Any]:
    return {
        "api_keys": {k: {"api_key": "", "base_url": ""} for k in PROVIDER_SPECS},
        "cli_paths": {spec["name"]: "" for spec in CLI_TOOL_SPECS if spec.get("customizable")},
        "ollama": {
            "base_url": DEFAULT_OLLAMA_BASE_URL,
            "num_ctx": int(DEFAULT_CONFIG["ollama_num_ctx"]),
            "num_predict": int(DEFAULT_CONFIG["ollama_num_predict"]),
            "keep_alive": str(DEFAULT_CONFIG["ollama_keep_alive"]),
            "idle_timeout_s": int(DEFAULT_CONFIG["ollama_idle_timeout_s"]),
            "default_model": str(DEFAULT_CONFIG["role_models"]["l3_local"]),
        },
        "default_profile": {},
    }


def load_global_credentials() -> dict[str, Any]:
    """读取用户本机全局凭据与 CLI/Ollama/默认配队配置（保存在 ~/.aiteam/credentials.json，绝不写入项目仓库）。"""
    base = _empty_global_credentials()
    path = credentials_file_path()
    if not path.is_file():
        return base
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(raw, dict):
            return base
    except Exception:
        return base
    raw_keys = raw.get("api_keys")
    if isinstance(raw_keys, dict):
        for prov in PROVIDER_SPECS:
            entry = raw_keys.get(prov)
            if isinstance(entry, dict):
                base["api_keys"][prov] = {
                    "api_key": str(entry.get("api_key") or "").strip(),
                    "base_url": str(entry.get("base_url") or "").strip(),
                }
    raw_cli = raw.get("cli_paths")
    if isinstance(raw_cli, dict):
        for k in list(base["cli_paths"].keys()):
            if k in raw_cli:
                base["cli_paths"][k] = str(raw_cli.get(k) or "").strip()
    raw_ollama = raw.get("ollama")
    if isinstance(raw_ollama, dict):
        if str(raw_ollama.get("base_url") or "").strip():
            base["ollama"]["base_url"] = normalize_ollama_base_url(str(raw_ollama.get("base_url") or ""))
        if raw_ollama.get("num_ctx") is not None:
            try:
                base["ollama"]["num_ctx"] = max(4096, min(int(raw_ollama["num_ctx"]), 131072))
            except Exception:
                pass
        if raw_ollama.get("num_predict") is not None:
            try:
                base["ollama"]["num_predict"] = max(256, min(int(raw_ollama["num_predict"]), 16384))
            except Exception:
                pass
        if str(raw_ollama.get("keep_alive") or "").strip():
            base["ollama"]["keep_alive"] = str(raw_ollama.get("keep_alive") or "").strip()
        if raw_ollama.get("idle_timeout_s") is not None:
            try:
                base["ollama"]["idle_timeout_s"] = max(30, min(int(raw_ollama["idle_timeout_s"]), 1800))
            except Exception:
                pass
        if str(raw_ollama.get("default_model") or "").strip():
            base["ollama"]["default_model"] = str(raw_ollama.get("default_model") or "").strip()
    raw_prof = raw.get("default_profile")
    if isinstance(raw_prof, dict):
        base["default_profile"] = dict(raw_prof)
    return base


_GLOBAL_PROFILE_KEYS = (
    "l1_cmd",
    "l2_cmd",
    "final_review_cmd",
    "r_cmd",
    "l3_cmd",
    "l3_retry_cmd",
    "l3_local_cmd",
    "l3_deepseek_cmd",
    "l3_kimi_cmd",
    "ui_polish_cmd",
    "l3_mode",
    "l3_custom",
    "role_models",
    "enable_l1_assist",
    "auto_resume_after_escalation",
)


def extract_profile_from_config(cfg: dict[str, Any]) -> dict[str, Any]:
    prof: dict[str, Any] = {}
    for k in _GLOBAL_PROFILE_KEYS:
        if k in cfg:
            prof[k] = json.loads(json.dumps(cfg[k]))
    return prof


def _auto_adapt_default_roles_for_host(out: dict[str, Any]) -> None:
    """当用户尚未显式保存全局默认配队时，按本机真实已安装的 CLI / API Key 自动补齐缺失角色，
    避免新项目 `aiteam init` 后因本机未安装默认 `kimi` 而在第一步直接自检失败。"""
    strong_candidates: list[tuple[str, list[str]]] = [
        ("agy", ["agy", "-p", "{prompt}"]),
        ("claude", ["claude", "-p", "{prompt}"]),
        ("kimi", ["kimi", "-p", "{prompt}"]),
        ("codex", ["codex", "exec", "{prompt}"]),
    ]
    installed_strong: Optional[list[str]] = None
    for bin_name, tmpl in strong_candidates:
        if resolve_cli_binary(bin_name):
            installed_strong = list(tmpl)
            break

    has_ds_key = bool(_resolve_provider_effective_credentials("deepseek")[0])
    ds_readonly_cmd = [
        "deepseek", "--workspace", ".", "--no-global", "--read-only", "--quiet",
        "--max-steps", "{max_steps}", "--prompt", "{prompt}",
    ]
    ds_code_cmd = list(DEFAULT_CONFIG["l3_cmd"])

    for key, is_coder in (
        ("l1_cmd", False),
        ("l2_cmd", False),
        ("final_review_cmd", False),
        ("l3_kimi_cmd", True),
    ):
        cur = out.get(key)
        if not isinstance(cur, list) or not cur or is_local_l3_cmd(cur):
            continue
        bin_name = str(cur[0]).strip()
        if resolve_cli_binary(bin_name):
            continue
        if installed_strong is not None:
            out[key] = list(installed_strong)
        elif has_ds_key:
            out[key] = list(ds_code_cmd if is_coder else ds_readonly_cmd)


def apply_global_defaults_to_config(cfg: dict[str, Any]) -> dict[str, Any]:
    """将用户本机 ~/.aiteam/credentials.json 中的全局默认配队与 Ollama 参数应用到新项目配置。"""
    out = json.loads(json.dumps(cfg))
    g = load_global_credentials()
    prof = g.get("default_profile") or {}
    if isinstance(prof, dict) and prof:
        for k in _GLOBAL_PROFILE_KEYS:
            if k not in prof:
                continue
            if k == "role_models" and isinstance(prof[k], dict):
                rm = dict(out.get("role_models") or {})
                rm.update(prof[k])
                out["role_models"] = rm
            else:
                out[k] = json.loads(json.dumps(prof[k]))
    else:
        _auto_adapt_default_roles_for_host(out)

    oll = g.get("ollama") or {}
    oll_url = str(oll.get("base_url") or DEFAULT_OLLAMA_BASE_URL)
    if oll_url != DEFAULT_OLLAMA_BASE_URL:
        out["ollama_base_url"] = oll_url
    if oll.get("num_ctx"):
        out["ollama_num_ctx"] = int(oll["num_ctx"])
    if oll.get("num_predict"):
        out["ollama_num_predict"] = int(oll["num_predict"])
    if oll.get("keep_alive"):
        out["ollama_keep_alive"] = str(oll["keep_alive"])
    if oll.get("idle_timeout_s"):
        out["ollama_idle_timeout_s"] = int(oll["idle_timeout_s"])
    if oll.get("default_model"):
        rm = dict(out.get("role_models") or {})
        if not prof.get("role_models", {}).get("l3_local"):
            rm["l3_local"] = str(oll["default_model"])
            if is_local_l3_cmd(out.get("l3_cmd") or []) and not prof.get("role_models", {}).get("l3"):
                rm["l3"] = str(oll["default_model"])
        out["role_models"] = rm
    for cmd_key in ("l3_local_cmd", "l3_cmd", "l3_retry_cmd", "r_cmd", "l1_cmd", "l2_cmd", "final_review_cmd", "l3_kimi_cmd", "ui_polish_cmd"):
        cv = out.get(cmd_key)
        if isinstance(cv, list) and is_local_l3_cmd(cv):
            out[cmd_key] = apply_ollama_base_url_to_cmd(cv, oll_url)
    return normalize_l3_config(out)


def save_global_credentials(updates: dict[str, Any]) -> dict[str, Any]:
    """合并保存 API Key、自定义 CLI 路径、全局 Ollama 参数与全局默认配队，并以 0o600 权限写入 ~/.aiteam/credentials.json。"""
    cur = load_global_credentials()
    if isinstance(updates.get("api_keys"), dict):
        for prov, entry in updates["api_keys"].items():
            if prov not in PROVIDER_SPECS or not isinstance(entry, dict):
                continue
            target = dict(cur["api_keys"].get(prov) or {"api_key": "", "base_url": ""})
            if entry.get("clear"):
                target["api_key"] = ""
            elif "api_key" in entry:
                new_key = str(entry.get("api_key") or "").strip()
                if new_key:
                    target["api_key"] = new_key
            if "base_url" in entry:
                target["base_url"] = str(entry.get("base_url") or "").strip()
            cur["api_keys"][prov] = target

    if isinstance(updates.get("cli_paths"), dict):
        for name, val in updates["cli_paths"].items():
            if name in cur["cli_paths"] and val is not None:
                cur["cli_paths"][name] = str(val).strip()

    if isinstance(updates.get("ollama"), dict):
        oll_in = updates["ollama"]
        if "base_url" in oll_in:
            raw_u = str(oll_in.get("base_url") or "").strip()
            cur["ollama"]["base_url"] = normalize_ollama_base_url(raw_u) if raw_u else DEFAULT_OLLAMA_BASE_URL
        if oll_in.get("num_ctx") is not None and str(oll_in.get("num_ctx")).strip() != "":
            cur["ollama"]["num_ctx"] = max(4096, min(int(oll_in["num_ctx"]), 131072))
        if oll_in.get("num_predict") is not None and str(oll_in.get("num_predict")).strip() != "":
            cur["ollama"]["num_predict"] = max(256, min(int(oll_in["num_predict"]), 16384))
        if "keep_alive" in oll_in and str(oll_in.get("keep_alive") or "").strip():
            cur["ollama"]["keep_alive"] = str(oll_in["keep_alive"]).strip()
        if oll_in.get("idle_timeout_s") is not None and str(oll_in.get("idle_timeout_s")).strip() != "":
            cur["ollama"]["idle_timeout_s"] = max(30, min(int(oll_in["idle_timeout_s"]), 1800))
        if "default_model" in oll_in and str(oll_in.get("default_model") or "").strip():
            cur["ollama"]["default_model"] = str(oll_in["default_model"]).strip()

    if "default_profile" in updates:
        dp = updates["default_profile"]
        if dp is None or dp == {}:
            cur["default_profile"] = {}
        elif isinstance(dp, dict):
            cur["default_profile"] = extract_profile_from_config(dp)

    path = credentials_file_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(path.parent, 0o700)
    except OSError:
        pass
    _atomic_write_text(path, json.dumps(cur, ensure_ascii=False, indent=2), mode=0o600)
    return cur


def _read_deepseek_cli_config_file() -> tuple[str, str]:
    """兜底读取 deepseek-cli 常见本地配置文件（纯标准库解析 JSON / 简单 TOML）。"""
    home = Path.home()
    candidates = [
        home / ".config" / "deepseek-cli" / "config.json",
        home / ".config" / "deepseek-cli" / "config.toml",
        home / ".deepseek" / "config.json",
        home / ".deepseek" / "config.toml",
    ]
    api_key = ""
    base_url = ""
    for cp in candidates:
        try:
            if not cp.is_file():
                continue
            raw = cp.read_text(encoding="utf-8", errors="replace")
            if cp.suffix == ".json":
                data = json.loads(raw)
                if isinstance(data, dict):
                    api_key = str(data.get("api_key") or data.get("deepseek_api_key") or data.get("DEEPSEEK_API_KEY") or "").strip()
                    if not base_url:
                        base_url = str(data.get("base_url") or data.get("deepseek_base_url") or data.get("DEEPSEEK_BASE_URL") or "").strip()
            else:
                m_k = re.search(r'(?m)^\s*(?:api_key|deepseek_api_key|DEEPSEEK_API_KEY)\s*=\s*["\']?([^"\'\n#]+)["\']?', raw)
                if m_k:
                    api_key = m_k.group(1).strip()
                if not base_url:
                    m_u = re.search(r'(?m)^\s*(?:base_url|deepseek_base_url|DEEPSEEK_BASE_URL)\s*=\s*["\']?([^"\'\n#]+)["\']?', raw)
                    if m_u:
                        base_url = m_u.group(1).strip()
            if api_key:
                break
        except Exception:
            continue
    return api_key, base_url


def detect_kimi_cli_auth() -> dict[str, Any]:
    """安全只读探测本机 Kimi CLI 认证方式（区分 Kimi Code 会员 OAuth 订阅 vs 开放平台按量 API Key，绝不返回明文密钥）。"""
    candidates = [
        Path.home() / ".kimi-code" / "config.toml",
        Path.home() / ".kimi" / "config.toml",
    ]
    for cfg_path in candidates:
        try:
            if not cfg_path.is_file():
                continue
            text = cfg_path.read_text(encoding="utf-8", errors="replace")
        except Exception:
            continue
        m_def = re.search(r'(?m)^\s*default_model\s*=\s*"([^"]+)"', text)
        def_model = m_def.group(1).strip() if m_def else ""
        disp_name = ""
        if def_model:
            sec_pat = re.escape(f'[models."{def_model}"]')
            m_sec = re.search(sec_pat + r"(.*?)(?=\n\[|\Z)", text, re.S)
            if m_sec:
                m_dn = re.search(r'(?m)^\s*display_name\s*=\s*"([^"]+)"', m_sec.group(1))
                if m_dn:
                    disp_name = m_dn.group(1).strip()
        has_oauth = bool(
            re.search(r'\[providers\."[^"]*kimi[^"]*"\.oauth\]', text, re.I)
            or re.search(r'(?m)^\s*key\s*=\s*"oauth/kimi', text, re.I)
            or ("managed:kimi-code" in text and "oauth" in text.lower())
        )
        m_key = re.search(r'(?m)^\s*api_key\s*=\s*"([^"]+)"', text)
        has_api_key = bool(m_key and m_key.group(1).strip())
        m_url = re.search(r'(?m)^\s*base_url\s*=\s*"([^"]+)"', text)
        base_url = m_url.group(1).strip() if m_url else ""
        if has_oauth and not has_api_key:
            return {
                "mode": "subscription",
                "source": "kimi_code_oauth",
                "config_path": str(cfg_path),
                "default_model": def_model,
                "display_name": disp_name or def_model,
                "base_url": base_url or "https://api.kimi.com/coding/v1",
            }
        if has_api_key:
            return {
                "mode": "api_key",
                "source": "cli_config",
                "config_path": str(cfg_path),
                "api_key": m_key.group(1).strip(),
                "default_model": def_model,
                "display_name": disp_name or def_model,
                "base_url": base_url or "https://api.moonshot.cn/v1",
            }
    return {"mode": "none", "source": "none", "config_path": "", "default_model": "", "display_name": "", "base_url": ""}


def _is_kimi_subscription_active() -> bool:
    """当本机未配置按量 KIMI/MOONSHOT API Key 且 Kimi CLI 已通过 Kimi Code OAuth 会员登录时返回 True。"""
    eff_key, _, _ = _resolve_provider_effective_credentials("kimi")
    if eff_key:
        return False
    return detect_kimi_cli_auth().get("mode") == "subscription"


def _resolve_provider_effective_credentials(provider: str) -> tuple[str, str, str]:
    """返回 (api_key, base_url, source)，source ∈ {'studio', 'env', 'cli_config', 'none'}。"""
    spec = PROVIDER_SPECS.get(provider)
    if not spec:
        return "", "", "none"
    g = load_global_credentials()
    entry = g["api_keys"].get(provider) or {}
    studio_key = str(entry.get("api_key") or "").strip()
    studio_url = str(entry.get("base_url") or "").strip()

    env_key = ""
    for ek in spec["env_keys"]:
        val = str(os.environ.get(ek) or "").strip()
        if val:
            env_key = val
            break
    env_url = ""
    for eu in spec["env_base_urls"]:
        val = str(os.environ.get(eu) or "").strip()
        if val:
            env_url = val
            break

    cli_key, cli_url = ("", "")
    if provider == "deepseek" and not studio_key and not env_key:
        cli_key, cli_url = _read_deepseek_cli_config_file()
    elif provider == "kimi" and not studio_key and not env_key:
        k_auth = detect_kimi_cli_auth()
        if k_auth.get("mode") == "api_key" and k_auth.get("api_key"):
            cli_key = str(k_auth["api_key"])
            cli_url = str(k_auth.get("base_url") or "")

    if studio_key:
        eff_key, source = studio_key, "studio"
    elif env_key:
        eff_key, source = env_key, "env"
    elif cli_key:
        eff_key, source = cli_key, "cli_config"
    else:
        eff_key, source = "", "none"

    eff_url = studio_url or env_url or cli_url or str(spec["default_base_url"])
    return eff_key, eff_url, source


def get_configured_ollama_base_url(cfg: Optional[dict[str, Any]] = None) -> str:
    if isinstance(cfg, dict):
        proj_u = str(cfg.get("ollama_base_url") or "").strip()
        if proj_u:
            return normalize_ollama_base_url(proj_u)
    g = load_global_credentials()
    glob_u = str((g.get("ollama") or {}).get("base_url") or "").strip()
    if glob_u and glob_u != DEFAULT_OLLAMA_BASE_URL:
        return normalize_ollama_base_url(glob_u)
    env_u = str(os.environ.get("OLLAMA_HOST") or "").strip()
    if env_u:
        return normalize_ollama_base_url(env_u)
    return normalize_ollama_base_url(glob_u or DEFAULT_OLLAMA_BASE_URL)


def apply_ollama_base_url_to_cmd(cmd: list[str], base_url: str) -> list[str]:
    """将已有 Ollama 命令模板中的 --base-url 更新为指定地址。"""
    norm = normalize_ollama_base_url(base_url)
    out = list(cmd or [])
    if not out:
        return out
    for i, tok in enumerate(out):
        if tok == "--base-url" and i + 1 < len(out):
            out[i + 1] = norm
            return out
        if str(tok).startswith("--base-url="):
            out[i] = f"--base-url={norm}"
            return out
    return out


def resolve_cli_binary(binary: str) -> Optional[str]:
    """按「显式路径 -> 设置里自定义的 CLI 路径 -> PATH」解析可执行文件。"""
    b = (binary or "").strip()
    if not b:
        return None
    if "/" in b or "\\" in b:
        p = Path(b).expanduser()
        if p.is_file() and os.access(p, os.X_OK):
            return str(p)
        return shutil.which(str(p))
    name_low = Path(b).name.lower()
    custom = str((load_global_credentials().get("cli_paths") or {}).get(name_low) or "").strip()
    if custom:
        cp = Path(custom).expanduser()
        if cp.is_file() and os.access(cp, os.X_OK):
            return str(cp)
        found_custom = shutil.which(str(cp))
        if found_custom:
            return found_custom
    return shutil.which(b)


def _build_cli_subprocess_env(cfg: Optional[dict[str, Any]] = None) -> dict[str, str]:
    """构造 CLI 子进程环境变量：将 ~/.aiteam/credentials.json 中保存的 API Key 与自定义 Ollama 地址安全注入子进程。"""
    env = os.environ.copy()
    g = load_global_credentials()
    keys = g.get("api_keys") or {}

    ds = keys.get("deepseek") or {}
    if ds.get("api_key"):
        env["DEEPSEEK_API_KEY"] = ds["api_key"]
    if ds.get("base_url"):
        env["DEEPSEEK_BASE_URL"] = ds["base_url"]

    km = keys.get("kimi") or {}
    if km.get("api_key"):
        env["KIMI_API_KEY"] = km["api_key"]
        env["MOONSHOT_API_KEY"] = km["api_key"]
    if km.get("base_url"):
        env["KIMI_BASE_URL"] = km["base_url"]
        env["MOONSHOT_BASE_URL"] = km["base_url"]

    an = keys.get("anthropic") or {}
    if an.get("api_key"):
        env["ANTHROPIC_API_KEY"] = an["api_key"]
    if an.get("base_url"):
        env["ANTHROPIC_BASE_URL"] = an["base_url"]

    oa = keys.get("openai") or {}
    if oa.get("api_key"):
        env["OPENAI_API_KEY"] = oa["api_key"]
    if oa.get("base_url"):
        env["OPENAI_BASE_URL"] = oa["base_url"]

    oll_url = get_configured_ollama_base_url(cfg)
    if oll_url and oll_url != DEFAULT_OLLAMA_BASE_URL:
        env["OLLAMA_HOST"] = ollama_native_root(oll_url)
    return env


def get_credentials_status() -> dict[str, Any]:
    """返回脱敏后的凭据状态（绝不返回明文 API Key）。"""
    g = load_global_credentials()
    providers: dict[str, Any] = {}
    for prov, spec in PROVIDER_SPECS.items():
        eff_key, eff_url, source = _resolve_provider_effective_credentials(prov)
        studio_entry = g["api_keys"].get(prov) or {}
        auth_mode = "api_key" if eff_key else "none"
        configured = bool(eff_key)
        masked = mask_secret(eff_key) if eff_key else ""
        sub_label = ""
        if prov == "kimi" and not eff_key:
            k_auth = detect_kimi_cli_auth()
            if k_auth.get("mode") == "subscription":
                configured = True
                auth_mode = "subscription"
                source = "kimi_code_oauth"
                sub_label = str(k_auth.get("display_name") or k_auth.get("default_model") or "Kimi Code")
                masked = f"Kimi Code 会员 ({sub_label})" if sub_label else "Kimi Code 会员 (OAuth)"
                if not eff_url or eff_url == spec["default_base_url"]:
                    eff_url = str(k_auth.get("base_url") or eff_url)
        providers[prov] = {
            "label": spec["label"],
            "configured": configured,
            "auth_mode": auth_mode,
            "subscription_label": sub_label,
            "masked": masked,
            "source": source,
            "has_studio_key": bool(studio_entry.get("api_key")),
            "base_url": str(studio_entry.get("base_url") or ""),
            "effective_base_url": eff_url,
            "default_base_url": spec["default_base_url"],
            "supports_native_direct": bool(spec.get("supports_native_direct")),
        }
    return {
        "credentials_file": str(credentials_file_path()),
        "providers": providers,
        "cli_paths": dict(g.get("cli_paths") or {}),
        "ollama_base_url": str((g.get("ollama") or {}).get("base_url") or DEFAULT_OLLAMA_BASE_URL),
        "has_default_profile": bool(g.get("default_profile")),
    }


def list_ollama_models_http(base_url: str = "", timeout: float = 2.5) -> tuple[bool, list[str], str]:
    """通过 Ollama HTTP API (/api/tags) 探测服务连通性与已拉取模型列表（纯标准库，0 Token）。"""
    import urllib.request
    import urllib.error

    native_root = ollama_native_root(base_url or get_configured_ollama_base_url())
    endpoint = f"{native_root}/api/tags"
    try:
        req = urllib.request.Request(endpoint, method="GET")
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
        data = json.loads(raw)
        models: list[str] = []
        for item in (data.get("models") or []):
            if isinstance(item, dict) and item.get("name"):
                models.append(str(item["name"]))
        return True, models, ""
    except urllib.error.URLError as exc:
        return False, [], f"无法连接 {native_root}（{exc.reason}）"
    except Exception as exc:
        return False, [], f"连接异常：{exc}"


def probe_providers_environment(root: Path, cfg: Optional[dict[str, Any]] = None) -> dict[str, Any]:
    """汇总当前机器的 API Key 状态、本地 Ollama 状态与全部 CLI 工具检测结果，供设置面板实时展示。"""
    eff_cfg = cfg if isinstance(cfg, dict) else (load_config(root) if (root / ".ai" / "config.json").exists() else dict(DEFAULT_CONFIG))
    creds_status = get_credentials_status()
    ollama_url = get_configured_ollama_base_url(eff_cfg)
    oll_ok, oll_models, oll_err = list_ollama_models_http(ollama_url, timeout=2.0)

    # 若 HTTP 未命中但本机有 ollama CLI，也尝试兜底列出（兼容自定义环境）
    oll_bin = resolve_cli_binary("ollama")
    if not oll_models and oll_bin and not oll_ok:
        try:
            res = subprocess.run([oll_bin, "list"], capture_output=True, text=True, timeout=2.5)
            if res.returncode == 0:
                for ln in res.stdout.splitlines()[1:]:
                    parts = ln.strip().split()
                    if parts:
                        oll_models.append(parts[0])
                if oll_models:
                    oll_ok = True
                    oll_err = ""
        except Exception:
            pass

    ds_configured = bool((creds_status["providers"].get("deepseek") or {}).get("configured"))
    cli_paths = creds_status.get("cli_paths") or {}
    clis: list[dict[str, Any]] = []
    for spec in CLI_TOOL_SPECS:
        name = spec["name"]
        custom_path = str(cli_paths.get(name) or "")
        resolved = resolve_cli_binary(name)
        installed = bool(resolved)
        ready = installed
        mode = "cli" if installed else "missing"
        note = ""
        if name == "deepseek":
            if ds_configured and installed:
                ready = True
                mode = "native_api"
                note = "原生 API 直连已就绪（同时检测到 CLI）"
            elif ds_configured:
                ready = True
                mode = "native_api"
                note = "原生 API 直连已就绪（无需安装外部 CLI）"
            elif installed:
                ready = True
                mode = "cli"
                note = "已安装 CLI（建议配置上方 API Key 启用原生直连更省 Token）"
            else:
                ready = False
                mode = "missing"
                note = "未配置 DeepSeek API Key，且未安装 deepseek CLI"
        elif name == "ollama":
            if oll_ok:
                ready = True
                mode = "http_api"
                note = f"本地服务运行中 · 已安装 {len(oll_models)} 个模型"
            elif installed:
                ready = False
                mode = "stopped"
                note = "已安装 ollama 命令，但本地服务未启动（可运行 ollama serve）"
            else:
                ready = False
                mode = "missing"
                note = "未安装 Ollama（仅在需要本地 0 元离线模型时安装）"
        elif name == "kimi":
            k_auth = detect_kimi_cli_auth()
            if installed and k_auth.get("mode") == "subscription":
                dn = k_auth.get("display_name") or k_auth.get("default_model") or "Kimi Code"
                note = f"Kimi Code 会员已登录（OAuth · 默认 {dn}，不扣按量 API 余额）"
            elif installed:
                note = "已就绪"
            elif custom_path:
                note = f"自定义路径不可执行：{custom_path}"
            else:
                note = "未在 PATH 中检测到"
        else:
            if installed:
                note = "已就绪"
            elif custom_path:
                note = f"自定义路径不可执行：{custom_path}"
            else:
                note = "未在 PATH 中检测到"
        clis.append({
            "name": name,
            "label": spec["label"],
            "used_by": spec["used_by"],
            "customizable": bool(spec.get("customizable")),
            "install_hint": spec["install_hint"],
            "installed": installed,
            "ready": ready,
            "mode": mode,
            "path": resolved or "",
            "custom_path": custom_path,
            "note": note,
        })

    role_models = dict(DEFAULT_CONFIG.get("role_models") or {})
    role_models.update(eff_cfg.get("role_models") or {})
    return {
        "credentials": creds_status,
        "ollama": {
            "base_url": ollama_url,
            "reachable": oll_ok,
            "error": oll_err,
            "models": oll_models,
            "num_ctx": int(eff_cfg.get("ollama_num_ctx", DEFAULT_CONFIG["ollama_num_ctx"])),
            "num_predict": int(eff_cfg.get("ollama_num_predict", DEFAULT_CONFIG["ollama_num_predict"])),
            "keep_alive": str(eff_cfg.get("ollama_keep_alive", DEFAULT_CONFIG["ollama_keep_alive"]) or "30m"),
            "idle_timeout_s": int(eff_cfg.get("ollama_idle_timeout_s", DEFAULT_CONFIG["ollama_idle_timeout_s"])),
            "default_model": str(role_models.get("l3_local") or DEFAULT_CONFIG["role_models"]["l3_local"]),
            "l3_mode": str(eff_cfg.get("l3_mode") or DEFAULT_CONFIG["l3_mode"]),
        },
        "clis": clis,
    }


def fetch_deepseek_balance(cfg: Optional[dict[str, Any]] = None) -> dict[str, Any]:
    """0-Token 查询 DeepSeek 官方账户实时余额（GET /user/balance）。"""
    import urllib.request
    import urllib.error

    key, url, src = _resolve_provider_effective_credentials("deepseek")
    if not key:
        return {"ok": False, "error": "尚未配置 DeepSeek API Key，请先在「⚙ 设置 → API / CLI / 本地模型」填写。"}
    base = (url or "https://api.deepseek.com").strip().rstrip("/")
    if base.endswith("/v1"):
        base = base[:-3].rstrip("/")
    endpoint = f"{base}/user/balance"
    req = urllib.request.Request(
        endpoint,
        headers={"Accept": "application/json", "Authorization": f"Bearer {key}"},
        method="GET",
    )
    try:
        with urllib.request.urlopen(req, timeout=6.0) as resp:
            data = json.loads(resp.read().decode("utf-8", errors="replace"))
        infos = data.get("balance_infos") if isinstance(data, dict) else None
        if not isinstance(infos, list) or not infos:
            return {"ok": False, "error": "接口未返回 balance_infos（如使用第三方中转站可能不支持官方余额查询）。"}
        cny = next((x for x in infos if str(x.get("currency") or "").upper() == "CNY"), infos[0])
        return {
            "ok": True,
            "is_available": bool(data.get("is_available", True)),
            "currency": str(cny.get("currency") or "CNY").upper(),
            "total_balance": str(cny.get("total_balance") or "0.00"),
            "granted_balance": str(cny.get("granted_balance") or "0.00"),
            "topped_up_balance": str(cny.get("topped_up_balance") or "0.00"),
            "balance_infos": infos,
            "source": src,
            "endpoint": endpoint,
        }
    except urllib.error.HTTPError as exc:
        body = ""
        try:
            body = exc.read().decode("utf-8", errors="replace")[:200]
        except Exception:
            pass
        if exc.code == 404:
            return {"ok": False, "error": f"当前接口地址 ({base}) 不支持 /user/balance（仅 DeepSeek 官方接口支持）。"}
        return {"ok": False, "error": f"HTTP {exc.code}: {body or exc.reason}"}
    except Exception as exc:
        return {"ok": False, "error": f"查询失败：{exc}"}


def test_provider_connection(
    provider: str,
    api_key: str = "",
    base_url: str = "",
    cfg: Optional[dict[str, Any]] = None,
) -> dict[str, Any]:
    """零 Token 测试云端 API Key 或本地 Ollama 连通性（仅调用 GET /models 或 GET /api/tags）。"""
    import urllib.request
    import urllib.error

    prov = (provider or "").strip().lower()
    t0 = time.monotonic()
    if prov == "ollama":
        target_url = normalize_ollama_base_url(base_url) if base_url.strip() else get_configured_ollama_base_url(cfg)
        ok, models, err = list_ollama_models_http(target_url, timeout=4.0)
        ms = int((time.monotonic() - t0) * 1000)
        if ok:
            msg = f"连接成功（{ms}ms），检测到 {len(models)} 个本地模型" if models else f"服务已连通（{ms}ms），暂未拉取模型（可运行 ollama pull qwen2.5-coder:14b）"
            return {"ok": True, "provider": "ollama", "base_url": target_url, "models": models, "latency_ms": ms, "message": msg}
        return {"ok": False, "provider": "ollama", "base_url": target_url, "models": [], "latency_ms": ms, "message": err or "无法连接 Ollama 服务"}

    if prov not in PROVIDER_SPECS:
        return {"ok": False, "provider": prov, "message": f"不支持的服务商：{prov}"}

    eff_key, eff_url, _ = _resolve_provider_effective_credentials(prov)
    key = (api_key or "").strip() or eff_key
    url = (base_url or "").strip() or eff_url
    if not key:
        if prov == "kimi":
            k_auth = detect_kimi_cli_auth()
            if k_auth.get("mode") == "subscription":
                dn = k_auth.get("display_name") or k_auth.get("default_model") or "Kimi Code"
                return {
                    "ok": True,
                    "provider": "kimi",
                    "auth_mode": "subscription",
                    "message": f"已检测到本机 Kimi Code 会员订阅登录（OAuth · 默认模型 {dn}），kimi CLI 可直接使用，无需填写按量 API Key",
                }
        return {"ok": False, "provider": prov, "message": f"尚未配置 {PROVIDER_SPECS[prov]['label']} API Key，请先输入后再测试"}

    url = url.rstrip("/")
    headers = {"Accept": "application/json"}
    if prov == "anthropic":
        endpoint = f"{url}/models" if url.endswith("/v1") else f"{url}/v1/models"
        headers["x-api-key"] = key
        headers["anthropic-version"] = "2023-06-01"
    else:
        if not url.endswith("/v1") and not url.endswith("/models"):
            url = f"{url}/v1"
        endpoint = url if url.endswith("/models") else f"{url}/models"
        headers["Authorization"] = f"Bearer {key}"

    try:
        req = urllib.request.Request(endpoint, headers=headers, method="GET")
        with urllib.request.urlopen(req, timeout=8.0) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
        ms = int((time.monotonic() - t0) * 1000)
        models_found: list[str] = []
        try:
            data = json.loads(raw)
            items = data.get("data") if isinstance(data, dict) else None
            if isinstance(items, list):
                models_found = [str(x.get("id")) for x in items if isinstance(x, dict) and x.get("id")][:12]
        except Exception:
            pass
        sample = f"（可用模型如：{', '.join(models_found[:4])}）" if models_found else ""
        return {
            "ok": True,
            "provider": prov,
            "models": models_found,
            "latency_ms": ms,
            "message": f"连通成功（{ms}ms）{sample}",
        }
    except urllib.error.HTTPError as exc:
        ms = int((time.monotonic() - t0) * 1000)
        if exc.code in (401, 403):
            msg = f"认证失败 (HTTP {exc.code})：API Key 无效、已过期或无权限"
        elif exc.code == 404:
            msg = f"接口地址不存在 (HTTP 404)：请检查 Base URL（当前请求：{endpoint}）"
        else:
            msg = f"服务端返回 HTTP {exc.code}"
        return {"ok": False, "provider": prov, "latency_ms": ms, "message": msg}
    except urllib.error.URLError as exc:
        ms = int((time.monotonic() - t0) * 1000)
        return {"ok": False, "provider": prov, "latency_ms": ms, "message": f"网络连接失败：{exc.reason}"}
    except Exception as exc:
        ms = int((time.monotonic() - t0) * 1000)
        return {"ok": False, "provider": prov, "latency_ms": ms, "message": f"测试失败：{exc}"}


ALLOWED_IMAGE_EXTS: dict[str, str] = {
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".webp": "image/webp",
    ".gif": "image/gif",
}
_MIME_TO_EXT: dict[str, str] = {
    "image/png": ".png",
    "image/jpeg": ".jpg",
    "image/jpg": ".jpg",
    "image/webp": ".webp",
    "image/gif": ".gif",
}
MAX_UPLOAD_IMAGE_BYTES = 12 * 1024 * 1024


def save_uploaded_image(root: Path, data_url: str, filename: str = "image.png") -> dict[str, Any]:
    """将网页粘贴/拖拽/上传的图片安全保存到 <project>/.ai/uploads/（已被 .git/info/exclude 忽略，绝不污染 Git）。"""
    raw_in = (data_url or "").strip()
    if not raw_in:
        raise ValueError("图片数据为空")
    mime = ""
    b64_part = raw_in
    if raw_in.startswith("data:"):
        m = re.match(r"^data:([^;,]+);base64,(.*)$", raw_in, re.S)
        if not m:
            raise ValueError("不支持的图片 Data URL 格式")
        mime = m.group(1).strip().lower()
        b64_part = m.group(2).strip()
    try:
        blob = base64.b64decode(b64_part, validate=False)
    except Exception as exc:
        raise ValueError(f"图片 Base64 解码失败：{exc}") from exc
    if not blob:
        raise ValueError("解码后的图片内容为空")
    if len(blob) > MAX_UPLOAD_IMAGE_BYTES:
        raise ValueError(f"单张图片不能超过 {MAX_UPLOAD_IMAGE_BYTES // (1024 * 1024)} MB")

    orig_name = Path(filename or "image.png").name
    ext = Path(orig_name).suffix.lower()
    if ext not in ALLOWED_IMAGE_EXTS:
        ext = _MIME_TO_EXT.get(mime, "")
    if not ext:
        if blob.startswith(b"\x89PNG\r\n\x1a\n"):
            ext = ".png"
        elif blob.startswith(b"\xff\xd8\xff"):
            ext = ".jpg"
        elif blob.startswith(b"RIFF") and blob[8:12] == b"WEBP":
            ext = ".webp"
        elif blob.startswith((b"GIF87a", b"GIF89a")):
            ext = ".gif"
        else:
            raise ValueError("仅支持 PNG / JPG / WEBP / GIF 格式图片")
    mime = ALLOWED_IMAGE_EXTS[ext]

    safe_stem = re.sub(r"[^A-Za-z0-9_\-\u4e00-\u9fff]+", "_", Path(orig_name).stem).strip("_")[:36] or "img"
    ts = datetime.now().strftime("%Y%m%d_%H%M%S")
    rand_tag = secrets.token_hex(3)
    uploads_dir = ai_paths(root)["dir"] / "uploads"
    uploads_dir.mkdir(parents=True, exist_ok=True)
    target = uploads_dir / f"{ts}_{rand_tag}_{safe_stem}{ext}"
    target.write_bytes(blob)
    rel = target.resolve().relative_to(root.resolve()).as_posix()
    return {
        "path": rel,
        "abs_path": str(target.resolve()),
        "name": orig_name,
        "mime": mime,
        "size": len(blob),
    }


def resolve_attached_images(root: Path, images: Optional[list[str]], max_images: int = 4) -> list[Path]:
    """安全校验并解析附带图片路径（限定在当前项目工作区内，最多返回 4 张）。"""
    if not images:
        return []
    root_res = root.resolve()
    out: list[Path] = []
    seen: set[str] = set()
    for item in images:
        raw = str(item or "").strip()
        if not raw:
            continue
        p = Path(raw).expanduser()
        cand = p.resolve() if p.is_absolute() else (root_res / raw.lstrip("/")).resolve()
        if cand != root_res and root_res not in cand.parents:
            continue
        if not cand.is_file() or cand.suffix.lower() not in ALLOWED_IMAGE_EXTS:
            continue
        key = str(cand)
        if key in seen:
            continue
        seen.add(key)
        out.append(cand)
        if len(out) >= max_images:
            break
    return out


def is_vision_capable_cmd(cmd_template: list[str], model: str = "") -> bool:
    """判断给定 CLI/模型组合是否具备原生看图（多模态视觉）能力。"""
    if not cmd_template:
        return False
    m_low = (model or "").strip().lower()
    if is_local_l3_cmd(cmd_template):
        return any(k in m_low for k in ("vl", "vision", "llava", "gemma3", "pixtral", "minicpm-v", "moondream", "bakllava"))
    bin_low = Path(str(cmd_template[0])).name.lower()
    if bin_low in ("agy", "claude", "kimi", "codex"):
        return True
    if bin_low == "deepseek":
        if not m_low or m_low.startswith("deepseek-"):
            return False
        return any(k in m_low for k in ("gpt-4o", "gpt-4.1", "gpt-5", "claude", "gemini", "vl", "vision", "kimi", "o1", "o3", "o4"))
    return False


def format_images_prompt_block(root: Path, image_paths: list[Path], purpose: str = "reference") -> str:
    """为视觉模型生成精准的附带图片路径与读图要求块。"""
    if not image_paths:
        return ""
    lines: list[str] = []
    root_res = root.resolve()
    for idx, p in enumerate(image_paths, 1):
        try:
            rel = p.resolve().relative_to(root_res).as_posix()
        except Exception:
            rel = str(p)
        lines.append(f"  {idx}. `{rel}`（绝对路径：`{p}`）")
    if purpose == "visual_audit":
        head = (
            "\n[👁 真实渲染截图（请务必直接查看以下图片做「肉眼 UI 审美与排版验收」）]\n"
            "请重点检查：是否有指标/文字黏连（如 `0/00%`）、按钮或标签异常折行、表单霸占首屏、"
            "大片无意义死留白/悬浮原生滚动条、白底套白框缺乏层次、或视觉严重偏离蓝图风格。\n"
            "若发现明显视觉或排版硬伤，请果断打回并逐条指出具体视觉位置和改法：\n"
        )
    elif purpose == "polish":
        head = (
            "\n[👁 当前项目真实运行截图（请先仔细查看以下图片，逐项定位视觉与排版硬伤后再动手精修）]\n"
        )
    elif purpose == "bug":
        head = (
            "\n[🖼 用户附带的现场截图 / 报错图（请先直接查看以下图片，准确结合图中界面状态与报错细节进行定位）]\n"
        )
    else:
        head = (
            "\n[🖼 用户附带的参考图片 / UI 设计稿（请先直接查看以下图片，精准提取其中的配色、布局结构、组件风格或需求要点）]\n"
        )
    return head + "\n".join(lines) + "\n"


def _encode_image_b64_and_mime(path: Path) -> tuple[str, str]:
    mime = ALLOWED_IMAGE_EXTS.get(path.suffix.lower(), "image/png")
    return base64.b64encode(path.read_bytes()).decode("ascii"), mime


def describe_images_for_text_model(
    root: Path,
    cfg: dict[str, Any],
    image_paths: list[Path],
    user_intent: str = "",
) -> str:
    """当下游执行者是纯文本模型（如官方 deepseek-chat）但用户上传了截图时，
    自动借用具备视觉能力的 L2 / L1 角色做 1 次极简看图提炼，把图片内容转成可执行视觉说明。
    """
    if not image_paths:
        return ""
    vision_cmd: Optional[list[str]] = None
    vision_role = "L2-vision"
    for rk, role_tag in (("l2", "L2-vision"), ("l1", "L1-vision"), ("final_review", "L2-vision")):
        cand = cfg.get(f"{rk}_cmd") or []
        cand_model = str((cfg.get("role_models") or {}).get(rk) or "")
        if cand and is_vision_capable_cmd(cand, cand_model):
            vision_cmd = cand
            vision_role = role_tag
            break
    if not vision_cmd:
        return ""
    img_block = format_images_prompt_block(root, image_paths, purpose="bug")
    prompt = (
        "你是视觉诊断助手。请直接查看下方附带的图片，用 5~10 条极其精炼的中文要点描述你在图中看到的：\n"
        "1. 界面当前状态、文字内容、明显报错信息或排版/样式缺陷（如文字粘连、折行错位、颜色/留白问题）；\n"
        "2. 结合用户意图，指出应该修改哪一块视觉或交互细节。\n"
        "严禁改写任何代码文件，只输出纯文本要点（≤400 字）。\n"
        f"用户意图：{user_intent[:300]}\n"
        f"{img_block}"
    )
    code, out, _ = run_cli(vision_cmd, prompt, cwd=root, role=vision_role, task_id="vision", detail="正在看图提炼视觉要点供 L3 执行", images=image_paths)
    return (out or "").strip()[:1200] if code == 0 and (out or "").strip() else ""


_GENERIC_CSS_IGNORE_CLASSES: set[str] = {
    "no-drag", "drag", "dragging", "active", "open", "closed", "hidden", "visible",
    "disabled", "selected", "checked", "loading", "error", "warning", "success", "info",
    "sr-only", "visually-hidden", "clearfix", "dark", "light", "primary", "secondary",
    "ghost", "danger", "muted", "row", "col", "card", "badge", "modal", "toast",
}
_UI_COMPONENT_EXTS = {".tsx", ".jsx", ".vue", ".svelte", ".html", ".htm"}
_UI_STYLE_EXTS = {".css", ".scss", ".less"}


def _project_uses_utility_css(root: Path, css_texts: list[str]) -> bool:
    """检测项目是否使用 Tailwind / UnoCSS / WindiCSS 等原子化 CSS 工具，若是则自动跳过类名存在性拦截，做到零误杀。"""
    pkg = root / "package.json"
    if pkg.is_file():
        try:
            raw = json.loads(pkg.read_text(encoding="utf-8", errors="replace"))
            deps: dict[str, Any] = {}
            for k in ("dependencies", "devDependencies", "peerDependencies"):
                if isinstance(raw.get(k), dict):
                    deps.update(raw[k])
            for name in deps:
                low = str(name).lower()
                if low in ("tailwindcss", "unocss", "windicss", "@unocss/vite", "@tailwindcss/vite", "@tailwindcss/postcss") or low.startswith("@tailwindcss/"):
                    return True
        except Exception:
            pass
    for txt in css_texts:
        if re.search(r"@tailwind\b|@import\s+['\"]tailwindcss['\"]|@unocss\b", txt):
            return True
    return False


def _extract_component_class_refs(text: str) -> tuple[set[str], set[str]]:
    """从 TSX / JSX / Vue / HTML 中提取静态类名与模板字符串动态类前缀（跳过 CSS Modules styles.xxx）。
    返回 (exact_classes, dynamic_prefixes)：
    - 如 `className={`reminder-card reminder-card--${tone}`}` 会拆出 exact={'reminder-card'} 与 dynamic_prefix={'reminder-card--'}，
      杜绝把 `--${...}` 误切为不存在的静态类 `.reminder-card--` 造成误打回！
    """
    exact: set[str] = set()
    dynamic_prefixes: set[str] = set()
    _DYN_SENTINEL = "\x00DYN\x00"

    # className="a b" or class="a b"
    for m in re.finditer(r'(?:className|class)\s*=\s*["\']([^"\']+)["\']', text):
        for tok in m.group(1).split():
            if re.match(r"^[a-zA-Z_][a-zA-Z0-9_-]*$", tok):
                exact.add(tok)

    # className={`a b--${tone} ${cond ? 'c' : 'd'}`}
    for m in re.finditer(r'className\s*=\s*\{`([^`]+)`\}', text):
        raw = m.group(1)
        # 用占位符而非空格替换 ${...}，防止 `card--${tone}` 被切碎成 `card--` 静态类
        marked = re.sub(r"\$\{[^}]*\}", _DYN_SENTINEL, raw)
        for tok in marked.split():
            if _DYN_SENTINEL in tok:
                prefix = tok.split(_DYN_SENTINEL, 1)[0]
                if prefix and re.match(r"^[a-zA-Z_][a-zA-Z0-9_-]*[-_]$", prefix):
                    dynamic_prefixes.add(prefix)
            elif re.match(r"^[a-zA-Z_][a-zA-Z0-9_-]*$", tok):
                exact.add(tok)
        # 提取 ${...} 内部条件分支里的字面量类名（如 cond ? 'btn--active' : 'btn--idle'）
        for expr in re.findall(r"\$\{([^}]*)\}", raw):
            for lit in re.findall(r"['\"]([a-zA-Z_][a-zA-Z0-9_\s-]+)['\"]", expr):
                for tok in lit.split():
                    if re.match(r"^[a-zA-Z_][a-zA-Z0-9_-]*$", tok):
                        if tok.endswith(("-", "_")):
                            dynamic_prefixes.add(tok)
                        else:
                            exact.add(tok)
    return exact, dynamic_prefixes


def _extract_component_class_names(text: str) -> set[str]:
    """向后兼容封装：返回从组件源码提取出的静态类名集合。"""
    exact, _ = _extract_component_class_refs(text)
    return exact


def audit_frontend_css_contracts(
    root: Path,
    cfg: Optional[dict[str, Any]] = None,
    focus_files: Optional[list[str]] = None,
) -> dict[str, Any]:
    """【0-Token 静态 TSX/HTML ↔ CSS 契约体检（耗时 <0.05s，零误杀）】
    - 自动跳过 Tailwind / UnoCSS / WindiCSS 与纯 CSS Modules 文件；
    - 跨全仓合并全部 .css/.scss/.less 选择器（含 tokens.css 等公共变量表）；
    - 精准识别 BEM（__ / --）或项目自有连字符前缀的自定义组件类名缺失，彻底杜绝“TSX 改名、CSS 漏写导致按钮 0px 隐身或文字粘连”。
    """
    ignore = set((cfg or {}).get("ignore_dirs") or []) | RUNTIME_NOISE_DIRS
    css_files: list[Path] = []
    comp_files: list[Path] = []
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = sorted(d for d in dirnames if d not in ignore and not d.startswith("."))
        for fn in sorted(filenames):
            p = Path(dirpath) / fn
            suf = p.suffix.lower()
            low = fn.lower()
            if ".test." in low or ".spec." in low:
                continue
            if suf in _UI_STYLE_EXTS:
                css_files.append(p)
            elif suf in _UI_COMPONENT_EXTS:
                comp_files.append(p)

    if not css_files or not comp_files:
        return {"skipped": True, "reason": "no_frontend_pairs", "missing_by_file": {}, "total_missing": 0, "bloat_notes": [], "summary_text": ""}

    all_css_classes: set[str] = set()
    css_texts: list[str] = []
    bloat_notes: list[str] = []
    norm_focus_set = {_norm_rel(f) for f in (focus_files or []) if f}
    focus_dir_set = {Path(f).parent.as_posix() for f in norm_focus_set}
    for cf in css_files:
        try:
            raw_css = cf.read_text(encoding="utf-8", errors="replace")
        except Exception:
            continue
        css_texts.append(raw_css)
        stripped = re.sub(r"/\*.*?\*/", "", raw_css, flags=re.S)
        for m in re.finditer(r"(?<![A-Za-z0-9_-])\.([a-zA-Z_][a-zA-Z0-9_-]+)", stripped):
            all_css_classes.add(m.group(1))
        line_cnt = len(raw_css.splitlines())
        if line_cnt >= 900:
            rel_c = cf.relative_to(root).as_posix()
            # 指定了 focus_files 时，仅提示当前任务相关目录的样式膨胀，不在无关模块里刷屏干扰
            if not norm_focus_set or rel_c in norm_focus_set or Path(rel_c).parent.as_posix() in focus_dir_set:
                bloat_notes.append(f"`{rel_c}` 已膨胀至 {line_cnt} 行（可能存在大量历史废弃样式残留或旧 max-width 冲突）")

    if _project_uses_utility_css(root, css_texts):
        return {"skipped": True, "reason": "utility_css", "missing_by_file": {}, "total_missing": 0, "bloat_notes": [], "summary_text": ""}

    # 提取项目自有 CSS 连字符命名空间前缀（如 panel- / task- / settings-）
    css_prefixes: set[str] = set()
    for cls in all_css_classes:
        if "-" in cls:
            pref = cls.split("-", 1)[0]
            if len(pref) >= 2:
                css_prefixes.add(pref + "-")

    # 若指定了 focus_files（本次任务改动文件），精确收窄检查范围：
    # - 改了组件文件 -> 查该组件文件；
    # - 改了 CSS 文件 -> 同时查同目录及直接 import 了该 CSS 的全部组件文件（防 T14f3 漏写同目录 PanelApp.tsx）！
    target_comps = comp_files
    if focus_files:
        norm_focus = {_norm_rel(f) for f in focus_files if f}
        focus_dirs: set[Path] = set()
        focus_css_names: set[str] = set()
        picked: list[Path] = []
        picked_set: set[Path] = set()
        for f in norm_focus:
            fp = (root / f).resolve()
            if fp.suffix.lower() in _UI_STYLE_EXTS:
                focus_dirs.add(fp.parent)
                focus_css_names.add(fp.name)
            elif fp.suffix.lower() in _UI_COMPONENT_EXTS and fp.is_file():
                picked.append(fp)
                picked_set.add(fp)
        if focus_dirs or focus_css_names:
            for cp in comp_files:
                cpr = cp.resolve()
                if cpr in picked_set:
                    continue
                if cpr.parent in focus_dirs:
                    picked.append(cpr)
                    picked_set.add(cpr)
                    continue
                if focus_css_names:
                    try:
                        head = cpr.read_text(encoding="utf-8", errors="replace")[:2000]
                        if any(cn in head for cn in focus_css_names):
                            picked.append(cpr)
                            picked_set.add(cpr)
                    except Exception:
                        pass
        target_comps = picked

    missing_by_file: dict[str, list[str]] = {}
    for cp in target_comps:
        try:
            txt = cp.read_text(encoding="utf-8", errors="replace")
        except Exception:
            continue
        # 跳过纯 CSS Modules 文件（如 import styles from './X.module.css'）
        if re.search(r"\.module\.(?:css|scss|less)['\"]", txt):
            continue
        used_classes, dyn_prefixes = _extract_component_class_refs(txt)
        if not used_classes and not dyn_prefixes:
            continue
        missing: list[str] = []
        for cls in sorted(used_classes):
            if cls in all_css_classes or cls in _GENERIC_CSS_IGNORE_CLASSES:
                continue
            is_bem = ("__" in cls) or ("--" in cls)
            has_proj_prefix = any(cls.startswith(p) for p in css_prefixes)
            if is_bem or has_proj_prefix:
                missing.append(cls)
        # 动态模板前缀（如 reminder-card--${tone}）：只要全仓 CSS 存在以该前缀开头的定义（如 .reminder-card--slate）即通过，真正漏写修饰符组才拦截
        for pref in sorted(dyn_prefixes):
            is_bem = ("__" in pref) or ("--" in pref)
            has_proj_prefix = any(pref.startswith(p) for p in css_prefixes)
            if not (is_bem or has_proj_prefix):
                continue
            if not any(c.startswith(pref) for c in all_css_classes):
                missing.append(f"{pref}*")
        if missing:
            rel = cp.resolve().relative_to(root.resolve()).as_posix()
            missing_by_file[rel] = missing

    total_missing = sum(len(v) for v in missing_by_file.values())
    lines: list[str] = []
    for rel, mlist in sorted(missing_by_file.items()):
        sample = ", ".join(f".{c}" for c in mlist[:12])
        more = f" 等共 {len(mlist)} 个" if len(mlist) > 12 else f"（共 {len(mlist)} 个）"
        lines.append(f"- `{rel}` 引用了但全仓 CSS 均未定义的类名：{sample}{more}")
    for bn in bloat_notes[:3]:
        lines.append(f"- ⚠️ 样式膨胀提醒：{bn}")
    return {
        "skipped": False,
        "reason": "",
        "missing_by_file": missing_by_file,
        "total_missing": total_missing,
        "bloat_notes": bloat_notes,
        "summary_text": "\n".join(lines),
    }


def _task_has_pending_downstream_css(
    task: dict[str, Any],
    all_tasks: Optional[list[dict[str, Any]]],
    touched_rels: Optional[list[str]] = None,
) -> bool:
    """判断本任务是否属于「仅改前端组件、白名单不含 .css，且任务表中存在后续待办 CSS 任务」的分工模式。
    作为 CSS 契约门禁与 L3 Prompt 技能规范的唯一事实来源：
    - 仅当下游确实存在待办 CSS 任务时才返回 True（绝不因漏配 CSS 任务而放过样式断链）。
    """
    task_files = [str(f).strip() for f in (task.get("files") or []) if str(f).strip()]
    task_files_low = [f.lower() for f in task_files]
    if not task_files_low:
        return False
    if any(f == "*" or f.endswith((".css", ".scss", ".less")) for f in task_files_low):
        return False
    comp_rels = [
        r for r in (touched_rels or task_files)
        if Path(str(r)).suffix.lower() in _UI_COMPONENT_EXTS
    ]
    if not comp_rels:
        return False
    cur_id = str(task.get("id") or "")
    touched_dirs = {Path(_norm_rel(str(r))).parent.as_posix() for r in comp_rels}
    for ot in (all_tasks or []):
        if not isinstance(ot, dict) or str(ot.get("id") or "") == cur_id or str(ot.get("status") or "") == "done":
            continue
        for of in (ot.get("files") or []):
            of_low = str(of).lower()
            if of_low.endswith((".css", ".scss", ".less")):
                of_dir = Path(_norm_rel(str(of))).parent.as_posix()
                if of_dir in touched_dirs or of_dir == "." or any(d.startswith(of_dir + "/") for d in touched_dirs):
                    return True
    return False


def check_task_css_contract_gate(
    root: Path,
    cfg: dict[str, Any],
    task: dict[str, Any],
    all_tasks: list[dict[str, Any]],
    changed_rels: list[str],
) -> tuple[bool, str]:
    """【执行期 0-Token TSX/HTML ↔ CSS 断链硬门禁】
    仅在本次改动涉及前端组件/样式文件时运行；
    - 检测到 ≥3 个未定义自定义/BEM 类名时触发；
    - 防白名单死锁：若本任务白名单不含 .css 且任务表中仍有后续待办任务明确负责同目录 .css，则暂缓拦截，交由该 CSS 收口任务统一把关；否则立即 0-Token 打回 L3 补齐样式！
    """
    ui_changed = [r for r in changed_rels if Path(r).suffix.lower() in (_UI_COMPONENT_EXTS | _UI_STYLE_EXTS)]
    if not ui_changed:
        return True, ""
    audit = audit_frontend_css_contracts(root, cfg, focus_files=ui_changed)
    if audit.get("skipped") or int(audit.get("total_missing") or 0) < 3:
        return True, ""

    if _task_has_pending_downstream_css(task, all_tasks, touched_rels=ui_changed):
        print(
            f"  ℹ️ [样式契约暂缓] 本任务未含 CSS 白名单且后续存在待办 CSS 任务，发现 {audit['total_missing']} 个新类名将在收口 CSS 任务中强制核验。",
            flush=True,
        )
        return True, ""

    msg = (
        f"检测到严重的【前端 TSX/HTML ↔ CSS 样式断链】（共 {audit['total_missing']} 个自定义/BEM 类名在全仓 CSS 中完全未定义，"
        f"会导致按钮 0px 隐身、文字粘连或布局崩坏）：\n{audit['summary_text']}\n"
        "请立即在对应 .css 文件中补齐上述全部缺失类名的真实样式（无文本 SVG 图标按钮必须显式设宽高），并原地清理被替换的旧类名/过时 max-width！"
    )
    return False, msg


def audit_project_code_health(root: Path, cfg: dict[str, Any]) -> str:
    """为 L1 任务规划助手（对照蓝图查漏）与 UI 精修提供 0-Token 真实代码健康体检摘要（无问题时返回空串，绝不浪费 Token）。"""
    audit = audit_frontend_css_contracts(root, cfg)
    if audit.get("skipped"):
        return ""
    if int(audit.get("total_missing") or 0) == 0 and not audit.get("bloat_notes"):
        return ""
    parts: list[str] = []
    if int(audit.get("total_missing") or 0) > 0:
        parts.append(f"发现 {audit['total_missing']} 个前端组件 className 在全仓 CSS 中完全未定义（极易导致按钮隐身、指标粘连、布局错位）：")
    if audit.get("summary_text"):
        parts.append(audit["summary_text"])
    return "\n".join(parts)[:1800]


def sh(
    cmd: list[str] | str,
    cwd: Path,
    shell: bool = False,
    timeout: Optional[int] = None,
    env: Optional[dict[str, str]] = None,
) -> tuple[int, str, str]:
    res = subprocess.run(
        cmd,
        cwd=str(cwd),
        shell=shell,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=timeout,
        env=env,
    )
    return res.returncode, res.stdout.strip(), res.stderr.strip()


_ANSI_ESCAPE_RE = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]|\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)")


def strip_ansi(text: str) -> str:
    """剥离终端 ANSI 颜色/光标转义码，防止 vitest/jest/chalk 等彩色日志占满截断预算并挤掉关键报错断言。"""
    if not text or "\x1b" not in text:
        return text or ""
    return _ANSI_ESCAPE_RE.sub("", text)


def full_failure_log(stdout: str, stderr: str) -> str:
    """传给下一轮执行层的完整错误；截断文本只能用于界面摘要。"""
    return "\n".join(part for part in [stdout, stderr] if part).strip()


def trim_failure_log(stdout: str, stderr: str, max_chars: int = 2200) -> str:
    combined = strip_ansi(full_failure_log(stdout, stderr))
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
        "blueprint_summary": ai_dir / "blueprint_summary.json",
        "tasks": ai_dir / "tasks.json",
        "tasks_dir": ai_dir / "tasks",
        "memory": ai_dir / "memory.md",
        "discovery": ai_dir / "discovery.md",
        "history": ai_dir / "history.jsonl",
        "live": ai_dir / "live.json",
        "logs_dir": ai_dir / "logs",
        "run_guide": ai_dir / "run_guide.json",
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
    if os.environ.get("AITEAM_DISABLE_CENTRAL_ERROR_LOG") == "1":
        return
    clean_summary = " ".join(str(summary or "").split())[:260]
    clean_detail = str(detail or "").strip()[:3000]
    if not clean_summary and not clean_detail:
        return
    if not clean_summary:
        clean_summary = " ".join(clean_detail.splitlines()[:2])[:260]
    try:
        resolved_root = Path(project_root).expanduser().resolve()
        # 避免单元测试临时目录（/tmp、/var/folders 等）污染真实的「🚨 流程报错」面板；
        # 若测试显式重定向了 CENTRAL_ERRORS_DIR 或设置了 AITEAM_FORCE_CENTRAL_ERROR_LOG=1 则放行。
        default_central = (AI_TEAM_HOME / ".ai" / "errors").resolve()
        if (
            os.environ.get("AITEAM_FORCE_CENTRAL_ERROR_LOG") != "1"
            and CENTRAL_ERRORS_DIR.resolve() == default_central
        ):
            temp_roots = {Path(tempfile.gettempdir()).resolve(), Path("/tmp").resolve()}
            if any(resolved_root == tr or tr in resolved_root.parents for tr in temp_roots):
                return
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

            _atomic_write_text(
                jsonl_path,
                "\n".join(json.dumps(e, ensure_ascii=False) for e in entries) + "\n",
            )
            _atomic_write_text(
                CENTRAL_ERRORS_DIR / "latest.md",
                _render_central_errors_md(entries, "AI Team 跨项目流程报错汇总（最新在前）"),
            )
            proj_entries = [e for e in entries if e.get("project_root") == str(resolved_root)]
            _atomic_write_text(
                CENTRAL_ERRORS_DIR / f"{slug}.md",
                _render_central_errors_md(proj_entries, f"{proj_name} 流程报错日志（最新在前）"),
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
            if stage == "l3_code" and status == "running":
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

        _atomic_write_text(flow_file, json.dumps(flow, ensure_ascii=False, indent=2))
        _atomic_write_text(folder / "flow.md", _render_flow_markdown(flow))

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


_RUN_GUIDE_README_START = "<!-- AITEAM_RUN_GUIDE_START -->"
_RUN_GUIDE_README_END = "<!-- AITEAM_RUN_GUIDE_END -->"


def _parse_env_file_keys(path: Path) -> dict[str, str]:
    result: dict[str, str] = {}
    if not path.is_file():
        return result
    try:
        for raw in path.read_text(encoding="utf-8", errors="replace").splitlines():
            line = raw.strip()
            if not line or line.startswith("#"):
                continue
            if line.startswith("export "):
                line = line[7:].strip()
            if "=" not in line:
                continue
            k, v = line.split("=", 1)
            k = k.strip()
            v = v.strip().strip('"').strip("'")
            if k and re.match(r"^[A-Za-z_][A-Za-z0-9_]*$", k):
                result[k] = v
    except Exception:
        pass
    return result


def _detect_env_checks(root: Path) -> tuple[list[dict[str, Any]], list[str]]:
    """0-Token 检查 .env.example / .env.sample 与 .env 密钥就绪状态。"""
    checks: list[dict[str, Any]] = []
    missing_keys: list[str] = []
    example_file = next((p for p in (root / ".env.example", root / ".env.sample", root / ".env.template") if p.is_file()), None)
    if not example_file:
        return checks, missing_keys
    req_map = _parse_env_file_keys(example_file)
    if not req_map:
        return checks, missing_keys
    actual_map = _parse_env_file_keys(root / ".env")
    placeholder_tokens = ("your_", "replace_", "changeme", "xxx", "todo", "<", "sk-your", "example")
    for k in req_map:
        val = actual_map.get(k, "")
        low = val.lower()
        if not val or any(tok in low for tok in placeholder_tokens):
            missing_keys.append(k)
    if not (root / ".env").is_file():
        checks.append({
            "id": "env",
            "status": "warn",
            "label": f"缺少 .env 配置文件（参考 {example_file.name}）",
            "detail": f"涉及变量：{', '.join(list(req_map.keys())[:6])}",
        })
    elif missing_keys:
        checks.append({
            "id": "env",
            "status": "warn",
            "label": f".env 中有 {len(missing_keys)} 项配置待填写",
            "detail": ", ".join(missing_keys[:6]),
        })
    else:
        checks.append({
            "id": "env",
            "status": "ok",
            "label": ".env 环境变量已配置",
            "detail": f"共检测到 {len(actual_map)} 项",
        })
    return checks, missing_keys


def _extract_project_display_title(root: Path) -> str:
    bp_file = ai_paths(root)["blueprint_summary"]
    if bp_file.is_file():
        try:
            bp = json.loads(bp_file.read_text(encoding="utf-8"))
            title = str(bp.get("product_name") or bp.get("title") or "").strip()
            if title:
                return title
        except Exception:
            pass
    spec_file = ai_paths(root)["spec"]
    if spec_file.is_file():
        try:
            for ln in spec_file.read_text(encoding="utf-8", errors="replace").splitlines()[:15]:
                m = re.match(r"^#\s+(.+)$", ln.strip())
                if m:
                    t = re.sub(r"[`*#]", "", m.group(1)).strip()
                    if t and len(t) <= 60:
                        return t
        except Exception:
            pass
    pkg_file = root / "package.json"
    if pkg_file.is_file():
        try:
            pkg = json.loads(pkg_file.read_text(encoding="utf-8"))
            name = str(pkg.get("productName") or pkg.get("name") or "").strip()
            if name:
                return name
        except Exception:
            pass
    return root.name


def _build_standalone_cmds(root: Path, install_cmd: str, run_cmd: str, needs_install: bool) -> str:
    quoted = shlex.quote(str(root))
    lines = [f"cd {quoted}"]
    if install_cmd:
        comment = "# 首次运行先安装依赖" if needs_install else "# 首次运行或依赖更新时执行"
        lines.append(f"{install_cmd}  {comment}")
    if run_cmd:
        lines.append(run_cmd)
    return "\n".join(lines)


def detect_run_guide(root: Path) -> dict[str, Any]:
    """0-Token 确定性探测项目启动与交付方式（不调用任何大模型，毫秒级返回）。"""
    title = _extract_project_display_title(root)
    checks: list[dict[str, Any]] = []
    notes: list[str] = []
    app_type = "unknown"
    app_type_label = "通用项目"
    icon = "📦"
    install_cmd = ""
    run_cmd = ""
    build_cmd = ""
    expected_url = ""
    summary = ""
    needs_install = False

    pkg_file = root / "package.json"
    fe_pkg_file = root / "frontend" / "package.json" if (root / "frontend" / "package.json").is_file() else None

    if pkg_file.is_file():
        try:
            pkg = json.loads(pkg_file.read_text(encoding="utf-8"))
        except Exception:
            pkg = {}
        scripts = pkg.get("scripts") if isinstance(pkg.get("scripts"), dict) else {}
        deps = {}
        for sec in ("dependencies", "devDependencies"):
            if isinstance(pkg.get(sec), dict):
                deps.update(pkg[sec])
        dep_names = {str(k).lower() for k in deps.keys()}
        scripts_blob = " ".join(str(v) for v in scripts.values()).lower()

        pm = (
            "pnpm" if (root / "pnpm-lock.yaml").is_file()
            else "yarn" if (root / "yarn.lock").is_file()
            else "bun" if ((root / "bun.lockb").is_file() or (root / "bun.lock").is_file())
            else "npm"
        )
        run_prefix = f"{pm} run" if pm in ("npm", "pnpm", "bun") else pm
        install_cmd = f"{pm} install"

        has_node = bool(shutil.which("node"))
        checks.append({
            "id": "node",
            "status": "ok" if has_node else "error",
            "label": "Node.js 环境已就绪" if has_node else "未检测到 Node.js（请先安装 Node 18+）",
            "detail": shutil.which("node") or "",
        })
        nm_dir = root / "node_modules"
        nm_ready = nm_dir.is_dir() and any(nm_dir.iterdir())
        needs_install = not nm_ready
        checks.append({
            "id": "deps",
            "status": "ok" if nm_ready else "warn",
            "label": "依赖已安装 (node_modules)" if nm_ready else "尚未安装项目依赖 (node_modules)",
            "detail": install_cmd,
            "fix_action": "" if nm_ready else "install",
        })

        is_electron = ("electron" in dep_names) or ("electron " in scripts_blob) or ("electron-builder" in dep_names)
        is_web = any(k in dep_names for k in ("vite", "next", "nuxt", "react-scripts", "astro", "svelte", "vue", "react", "@angular/core"))
        is_server = any(k in dep_names for k in ("express", "fastify", "koa", "hono", "@nestjs/core"))

        # 选择最佳启动命令
        for cand in ("dev", "start", "serve", "preview"):
            if cand in scripts:
                run_cmd = f"{pm} start" if cand == "start" else f"{run_prefix} {cand}"
                break
        if not run_cmd and pkg.get("main") and not is_electron:
            run_cmd = f"node {pkg['main']}"

        for cand in ("build", "package", "dist", "make"):
            if cand in scripts:
                build_cmd = f"{run_prefix} {cand}"
                break

        # 探测预期本地端口
        port_hint = ""
        for cfg_name in ("vite.config.ts", "vite.config.js", "vite.config.mjs"):
            cfg_p = root / cfg_name
            if cfg_p.is_file():
                try:
                    m_port = re.search(r"port\s*:\s*(\d{3,5})", cfg_p.read_text(encoding="utf-8", errors="replace"))
                    if m_port:
                        port_hint = m_port.group(1)
                        break
                except Exception:
                    pass
        if not port_hint:
            m_url = re.search(r"http://(?:localhost|127\.0\.0\.1):(\d{3,5})", scripts_blob)
            if m_url:
                port_hint = m_url.group(1)
            elif "vite" in dep_names:
                port_hint = "5173"
            elif "next" in dep_names or "react-scripts" in dep_names:
                port_hint = "3000"
            elif "astro" in dep_names:
                port_hint = "4321"

        if is_electron:
            app_type = "desktop"
            app_type_label = "桌面应用 (Electron)"
            icon = "🖥"
            summary = f"点击「一键启动项目」后将自动编译并弹出「{title}」桌面应用窗口（如含托盘/菜单栏应用，会在屏幕顶部菜单栏出现图标）。"
            notes.append("关闭窗口或点击此处「停止运行」即可退出本地预览进程。")
            if build_cmd:
                notes.append(f"如需正式构建产物，可执行 `{build_cmd}`。")
        elif is_web:
            app_type = "web"
            app_type_label = "网页应用 (Node / Web)"
            icon = "🌐"
            expected_url = f"http://localhost:{port_hint or '5173'}"
            summary = f"点击「一键启动项目」启动本地网页服务，就绪后点击「在浏览器打开」即可直接使用「{title}」。"
            notes.append(f"默认访问地址：{expected_url}（如端口被占用会自动顺延，以实际输出网址为准）。")
        elif is_server:
            app_type = "server"
            app_type_label = "后端服务 (Node)"
            icon = "⚙"
            expected_url = f"http://localhost:{port_hint or '3000'}"
            summary = f"点击「一键启动项目」拉起「{title}」后端服务，日志就绪后即可通过接口或浏览器访问。"
        elif pkg.get("bin"):
            app_type = "cli"
            app_type_label = "命令行工具 (Node CLI)"
            icon = "⌨️"
            summary = f"「{title}」是一个命令行工具，可在终端运行下方命令体验。"
        else:
            app_type = "web" if port_hint else "cli"
            app_type_label = "Node.js 项目"
            icon = "🟢"
            expected_url = f"http://localhost:{port_hint}" if port_hint else ""
            summary = f"点击「一键启动项目」运行「{title}」。"

    # Python 项目探测（若未命中 Node，或作为主入口）
    if not run_cmd and (
        (root / "pyproject.toml").is_file()
        or (root / "requirements.txt").is_file()
        or (root / "web" / "server.py").is_file()
        or (root / "app.py").is_file()
        or (root / "server.py").is_file()
        or (root / "main.py").is_file()
        or (root / "manage.py").is_file()
        or (root / "web.py").is_file()
    ):
        venv_py = (
            ".venv/bin/python" if (root / ".venv/bin/python").is_file()
            else "venv/bin/python" if (root / "venv/bin/python").is_file()
            else ""
        )
        py_bin = venv_py or "python3"
        has_py = bool(shutil.which("python3") or venv_py)
        checks.append({
            "id": "python",
            "status": "ok" if has_py else "error",
            "label": f"Python 已就绪 ({py_bin})" if has_py else "未检测到 python3",
            "detail": "",
        })
        if (root / "uv.lock").is_file() and shutil.which("uv"):
            install_cmd = "uv sync"
            if not venv_py:
                needs_install = True
        elif (root / "requirements.txt").is_file():
            install_cmd = (
                f"{venv_py} -m pip install -r requirements.txt"
                if venv_py
                else "python3 -m venv .venv && .venv/bin/pip install -r requirements.txt"
            )
            if not venv_py:
                needs_install = True
        elif (root / "pyproject.toml").is_file():
            install_cmd = (
                f"{venv_py} -m pip install -e ."
                if venv_py
                else "python3 -m venv .venv && .venv/bin/pip install -e ."
            )
            if not venv_py:
                needs_install = True

        if install_cmd:
            checks.append({
                "id": "deps",
                "status": "ok" if not needs_install else "warn",
                "label": "Python 虚拟环境已就绪" if not needs_install else "建议先创建虚拟环境并安装依赖",
                "detail": install_cmd,
                "fix_action": "" if not needs_install else "install",
            })

        req_blob = ""
        for rf in (root / "requirements.txt", root / "pyproject.toml"):
            if rf.is_file():
                try:
                    req_blob += "\n" + rf.read_text(encoding="utf-8", errors="replace").lower()
                except Exception:
                    pass

        entry_candidates = [
            root / "web" / "server.py",
            root / "web.py",
            root / "server.py",
            root / "app.py",
            root / "manage.py",
            root / "main.py",
            root / "run.py",
        ]
        entry = next((p for p in entry_candidates if p.is_file()), None)
        entry_rel = entry.relative_to(root).as_posix() if entry else ""
        entry_text = ""
        if entry:
            try:
                entry_text = entry.read_text(encoding="utf-8", errors="replace")[:8000]
            except Exception:
                pass

        m_py_port = re.search(r"port\s*[:=]\s*(?:int\([^)]*,\s*)?(\d{4,5})", entry_text)
        py_port = m_py_port.group(1) if m_py_port else ""

        if "streamlit" in req_blob and entry_rel:
            app_type = "web"
            app_type_label = "网页应用 (Streamlit)"
            icon = "🌐"
            run_cmd = f"{py_bin} -m streamlit run {entry_rel}"
            expected_url = f"http://localhost:{py_port or '8501'}"
        elif entry_rel == "manage.py":
            app_type = "web"
            app_type_label = "网页应用 (Django)"
            icon = "🌐"
            run_cmd = f"{py_bin} manage.py runserver"
            expected_url = f"http://127.0.0.1:{py_port or '8000'}"
        elif entry_rel:
            is_web_py = (
                any(k in entry_text.lower() for k in ("uvicorn", "fastapi", "flask", "httpserver", "gradio", "aiohttp", "tornado"))
                or entry_rel in ("web/server.py", "server.py", "web.py")
            )
            if is_web_py:
                app_type = "web"
                app_type_label = "网页 / Web 服务 (Python)"
                icon = "🌐"
                if "fastapi" in entry_text.lower() and "uvicorn.run" not in entry_text.lower() and "if __name__" not in entry_text:
                    mod = entry_rel[:-3].replace("/", ".")
                    run_cmd = f"{py_bin} -m uvicorn {mod}:app --reload --port {py_port or '8000'}"
                else:
                    run_cmd = f"{py_bin} {entry_rel}"
                expected_url = f"http://127.0.0.1:{py_port or '8000'}"
                summary = f"点击「一键启动项目」拉起「{title}」本地服务，启动后点击「在浏览器打开」即可使用。"
            else:
                app_type = "cli"
                app_type_label = "Python 应用 / 工具"
                icon = "🐍"
                run_cmd = f"{py_bin} {entry_rel}"
                summary = f"点击「一键启动项目」运行入口文件 `{entry_rel}`。"

        if fe_pkg_file is not None and not build_cmd:
            notes.append("检测到子目录 `frontend/`，如修改了前端页面可按需进入 `frontend/` 执行构建。")

    # 纯静态 HTML 兜底
    if not run_cmd:
        ext_manifest = next(
            (p for p in (root / "manifest.json", root / "extension" / "manifest.json") if p.is_file()),
            None,
        )
        ext_meta: dict[str, Any] = {}
        if ext_manifest is not None:
            try:
                parsed_m = json.loads(ext_manifest.read_text(encoding="utf-8"))
                if isinstance(parsed_m, dict) and parsed_m.get("manifest_version") in (2, 3):
                    ext_meta = parsed_m
            except Exception:
                ext_meta = {}
        static_html = next((p for p in (root / "index.html", root / "public" / "index.html", root / "dist" / "index.html") if p.is_file()), None)
        if ext_meta:
            mv = ext_meta.get("manifest_version", 3)
            ext_dir_rel = ext_manifest.parent.relative_to(root).as_posix() if ext_manifest is not None else "."
            load_dir_label = "项目根目录" if ext_dir_rel == "." else f"`{ext_dir_rel}/` 目录"
            app_type = "extension"
            app_type_label = f"Chrome 浏览器扩展 (Manifest V{mv})"
            icon = "🧩"
            expected_url = "chrome://extensions/"
            summary = f"在 Chrome 地址栏打开 `chrome://extensions/` → 开启右上角「开发者模式」→ 点击「加载已解压的扩展程序」并选择{load_dir_label}，即可使用「{title}」。"
            notes.append(f"加载目录：{load_dir_label}（含 `manifest.json`）。修改代码后在扩展管理页点击刷新图标即可生效。")
        elif static_html:
            app_type = "web"
            app_type_label = "静态网页应用 (HTML)"
            icon = "🌐"
            sub_dir = static_html.parent.relative_to(root).as_posix()
            run_cmd = f"python3 -m http.server 8000" if sub_dir == "." else f"python3 -m http.server 8000 --directory {shlex.quote(sub_dir)}"
            expected_url = "http://localhost:8000"
            summary = f"点击「一键启动项目」开启本地预览服务，然后点击「在浏览器打开」即可体验「{title}」。"
        elif (root / "go.mod").is_file():
            app_type = "cli"
            app_type_label = "Go 应用"
            icon = "🐹"
            run_cmd = "go run ."
            build_cmd = "go build ./..."
            summary = f"点击「一键启动项目」编译并运行「{title}」。"
        elif (root / "Cargo.toml").is_file():
            app_type = "cli"
            app_type_label = "Rust 应用"
            icon = "🦀"
            run_cmd = "cargo run"
            build_cmd = "cargo build --release"
            summary = f"点击「一键启动项目」编译并运行「{title}」。"

    # 若还没探测出 run_cmd，回退检查 .ai/config.json 里的 browser_inspect
    if not run_cmd and ai_paths(root)["config"].is_file():
        try:
            cfg_bi = (load_config(root).get("browser_inspect") or {})
            fe_c = str(cfg_bi.get("frontend_cmd") or "").strip()
            be_c = str(cfg_bi.get("backend_cmd") or "").strip()
            bi_url = str(cfg_bi.get("url") or "").strip()
            if fe_c or be_c:
                run_cmd = fe_c or be_c
                expected_url = expected_url or bi_url
                app_type = "web"
                app_type_label = "网页应用"
                icon = "🌐"
        except Exception:
            pass

    env_checks, missing_env_keys = _detect_env_checks(root)
    checks.extend(env_checks)
    if missing_env_keys:
        notes.append(f"启动前请在项目根目录 `.env` 中补齐：{', '.join(missing_env_keys[:6])}。")

    if not summary:
        if run_cmd:
            summary = f"点击「一键启动项目」即可运行「{title}」；也可复制下方命令在终端独立启动。"
        else:
            summary = "暂未自动识别到标准启动入口（可能尚未完成基础脚手架，或为自定义入口）。你可以点击「✨ 让 AI 识别启动方式」或手动填写启动命令。"

    return {
        "source": "auto",
        "project_title": title,
        "app_type": app_type,
        "app_type_label": app_type_label,
        "icon": icon,
        "summary": summary,
        "install_cmd": install_cmd,
        "run_cmd": run_cmd,
        "build_cmd": build_cmd,
        "expected_url": expected_url,
        "notes": notes,
        "checks": checks,
        "needs_install": needs_install,
        "missing_env_keys": missing_env_keys,
        "standalone_cmds": _build_standalone_cmds(root, install_cmd, run_cmd, needs_install),
        "has_readme": (root / "README.md").is_file(),
        "updated_at": now_iso(),
    }


def load_run_guide(root: Path) -> dict[str, Any]:
    """合并实时 0-Token 环境自检与已保存的 .ai/run_guide.json（AI 补充或用户自定义优先）。"""
    live = detect_run_guide(root)
    gp = ai_paths(root)["run_guide"]
    if not gp.is_file():
        return live
    try:
        saved = json.loads(gp.read_text(encoding="utf-8"))
        if not isinstance(saved, dict):
            return live
    except Exception:
        return live

    merged = dict(live)
    for k in ("source", "project_title", "app_type", "app_type_label", "icon", "summary", "install_cmd", "run_cmd", "build_cmd", "expected_url", "updated_at"):
        val = saved.get(k)
        if isinstance(val, str) and (val.strip() or k in ("install_cmd", "build_cmd", "expected_url") and k in saved and saved.get("source") in ("manual", "ai")):
            merged[k] = val.strip()
    if isinstance(saved.get("notes"), list) and saved.get("source") in ("manual", "ai"):
        merged["notes"] = [str(x).strip() for x in saved["notes"] if str(x).strip()][:8]
    # 始终刷新实时环境检查与独立复制命令
    merged["checks"] = live["checks"]
    merged["needs_install"] = live["needs_install"]
    merged["missing_env_keys"] = live["missing_env_keys"]
    merged["has_readme"] = live["has_readme"]
    merged["standalone_cmds"] = _build_standalone_cmds(
        root,
        str(merged.get("install_cmd") or ""),
        str(merged.get("run_cmd") or ""),
        bool(merged.get("needs_install")),
    )
    return merged


def save_run_guide(root: Path, data: dict[str, Any], source: str = "manual") -> dict[str, Any]:
    """保存用户自定义或 AI 生成的启动指南到 .ai/run_guide.json。"""
    base = load_run_guide(root)
    allowed_types = {
        "desktop": ("桌面应用", "🖥"),
        "web": ("网页应用", "🌐"),
        "server": ("后端服务", "⚙"),
        "cli": ("命令行工具", "⌨️"),
        "unknown": ("通用项目", "📦"),
    }
    app_type = str(data.get("app_type") or base.get("app_type") or "unknown").strip().lower()
    if app_type not in allowed_types:
        app_type = "unknown"
    def_lbl, def_icon = allowed_types[app_type]

    payload = {
        "source": source,
        "project_title": str(data.get("project_title") or base.get("project_title") or root.name).strip(),
        "app_type": app_type,
        "app_type_label": str(data.get("app_type_label") or base.get("app_type_label") or def_lbl).strip(),
        "icon": str(data.get("icon") or def_icon).strip() or def_icon,
        "summary": str(data.get("summary") if "summary" in data else base.get("summary", "")).strip(),
        "install_cmd": str(data.get("install_cmd") if "install_cmd" in data else base.get("install_cmd", "")).strip(),
        "run_cmd": str(data.get("run_cmd") if "run_cmd" in data else base.get("run_cmd", "")).strip(),
        "build_cmd": str(data.get("build_cmd") if "build_cmd" in data else base.get("build_cmd", "")).strip(),
        "expected_url": str(data.get("expected_url") if "expected_url" in data else base.get("expected_url", "")).strip(),
        "notes": [
            str(x).strip()
            for x in (data.get("notes") if isinstance(data.get("notes"), list) else base.get("notes", []))
            if str(x).strip()
        ][:8],
        "updated_at": now_iso(),
    }
    gp = ai_paths(root)["run_guide"]
    gp.parent.mkdir(parents=True, exist_ok=True)
    gp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    return load_run_guide(root)


def render_readme_run_section(root: Path, guide: dict[str, Any]) -> str:
    """渲染幂等可更新的 README 启动指南区块。"""
    lines = [
        _RUN_GUIDE_README_START,
        "## 🚀 如何运行本项目",
        "",
        f"- **项目类型**：{guide.get('icon', '📦')} {guide.get('app_type_label', '通用项目')}",
    ]
    if guide.get("summary"):
        lines.append(f"- **运行说明**：{guide['summary']}")
    if guide.get("expected_url"):
        lines.append(f"- **访问地址**：{guide['expected_url']}")

    step_no = 1
    if guide.get("missing_env_keys") or (root / ".env.example").is_file():
        lines.extend([
            "",
            f"### {step_no}. 配置环境变量（如有）",
            "```bash",
            "cp .env.example .env",
            "# 按注释填写 .env 中所需密钥或配置",
            "```",
        ])
        step_no += 1

    if guide.get("install_cmd"):
        lines.extend([
            "",
            f"### {step_no}. 安装依赖（首次运行）",
            "```bash",
            str(guide["install_cmd"]),
            "```",
        ])
        step_no += 1

    if guide.get("run_cmd"):
        lines.extend([
            "",
            f"### {step_no}. 启动运行",
            "```bash",
            str(guide["run_cmd"]),
            "```",
        ])
        step_no += 1

    if guide.get("build_cmd"):
        lines.extend([
            "",
            f"### {step_no}. 构建 / 打包（可选）",
            "```bash",
            str(guide["build_cmd"]),
            "```",
        ])

    notes = [str(n).strip() for n in (guide.get("notes") or []) if str(n).strip()]
    if notes:
        lines.extend(["", "### 使用提示"])
        for n in notes:
            lines.append(f"- {n}")

    lines.extend(["", _RUN_GUIDE_README_END])
    return "\n".join(lines)


def sync_readme_run_section(
    root: Path,
    guide: Optional[dict[str, Any]] = None,
    force: bool = False,
) -> tuple[bool, str]:
    """将启动运行指南幂等同步到项目 README.md（不破坏用户手写的其他章节）。
    返回 (changed, message)。"""
    g = guide or load_run_guide(root)
    if not g.get("run_cmd") and not g.get("install_cmd") and g.get("app_type") != "extension":
        return False, "尚未检测到可用的启动命令，跳过更新 README.md"

    section = render_readme_run_section(root, g)
    readme = root / "README.md"
    if not readme.is_file():
        title = g.get("project_title") or root.name
        intro = ""
        bp_file = ai_paths(root)["blueprint_summary"]
        if bp_file.is_file():
            try:
                bp = json.loads(bp_file.read_text(encoding="utf-8"))
                intro = str(bp.get("one_liner") or bp.get("tagline") or "").strip()
            except Exception:
                pass
        header_lines = [f"# {title}", ""]
        if intro:
            header_lines.extend([intro, ""])
        new_text = "\n".join(header_lines) + section + "\n"
        readme.write_text(new_text, encoding="utf-8")
        return True, "已新建 README.md 并写入「如何运行本项目」指南"

    old_text = readme.read_text(encoding="utf-8", errors="replace")
    if _RUN_GUIDE_README_START in old_text and _RUN_GUIDE_README_END in old_text:
        pattern = re.compile(
            re.escape(_RUN_GUIDE_README_START) + r".*?" + re.escape(_RUN_GUIDE_README_END),
            flags=re.DOTALL,
        )
        new_text = pattern.sub(lambda _: section, old_text, count=1)
        if new_text == old_text:
            return False, "README.md 中的运行指南已是最新"
        readme.write_text(new_text, encoding="utf-8")
        return True, "已更新 README.md 中的「如何运行本项目」指南"

    # 若已有手写 README 且未打标记：非强制模式下若已包含该 run_cmd 则不重复追加
    run_cmd_str = str(g.get("run_cmd") or "").strip()
    if not force and run_cmd_str and run_cmd_str in old_text:
        return False, "README.md 已包含当前启动命令，保持原样"

    sep = "\n\n" if old_text.strip() else ""
    new_text = old_text.rstrip() + sep + section + "\n"
    readme.write_text(new_text, encoding="utf-8")
    return True, "已在 README.md 末尾补充「如何运行本项目」指南"


def ai_generate_run_guide(root: Path, cfg: dict[str, Any], sync_readme: bool = False) -> tuple[dict[str, Any], str]:
    """按需调用轻量 AI（优先 DeepSeek JSON 直连，约 600~1000 Token）识别复杂/多服务项目的启动方式并落盘。"""
    baseline = detect_run_guide(root)
    repo_map = build_repo_map(root, cfg.get("ignore_dirs", DEFAULT_CONFIG["ignore_dirs"]), max_depth=2, max_entries=50)
    snippets: list[str] = []
    for rel in ("package.json", "frontend/package.json", "pyproject.toml", "requirements.txt", ".env.example", "README.md"):
        p = root / rel
        if p.is_file():
            try:
                txt = p.read_text(encoding="utf-8", errors="replace")[:1400]
                snippets.append(f"### {rel}\n{txt}")
            except Exception:
                pass
    spec_p = ai_paths(root)["spec"]
    if spec_p.is_file():
        try:
            snippets.append(f"### .ai/SPEC.md (前 900 字)\n{spec_p.read_text(encoding='utf-8', errors='replace')[:900]}")
        except Exception:
            pass

    prompt = (
        "你是项目交付助手。请根据下方仓库目录与关键配置文件，准确识别如何安装、启动和构建该项目，用通俗中文告诉非专业用户怎么运行它。\n"
        "严禁编造不存在的脚本或命令！必须严格基于真实文件。\n\n"
        f"[0-Token 初步探测结果]\n{json.dumps({k: baseline.get(k) for k in ('app_type', 'install_cmd', 'run_cmd', 'build_cmd', 'expected_url')}, ensure_ascii=False)}\n\n"
        f"[目录概览]\n{repo_map}\n\n"
        + "\n\n".join(snippets)
        + "\n\n请只输出一个 JSON 对象，格式严格如下：\n"
        '{\n'
        '  "app_type": "desktop | web | server | cli",\n'
        '  "app_type_label": "简短中文类型名，如 桌面应用 (Electron) / 网页应用 (React+FastAPI)",\n'
        '  "summary": "1~2 句人话说明：点启动后会发生什么、怎么打开使用",\n'
        '  "install_cmd": "首次安装依赖的单行 shell 命令（无需则留空字符串）",\n'
        '  "run_cmd": "日常启动项目的单行 shell 命令（多服务可用 concurrently 或 && / 提示）",\n'
        '  "build_cmd": "构建或打包命令（无则留空字符串）",\n'
        '  "expected_url": "Web/服务类预期的本地访问网址如 http://localhost:5173（桌面/CLI 留空）",\n'
        '  "notes": ["1~4 条简洁实用的中文提示，例如需要填写的 .env、托盘图标位置、关闭方式"]\n'
        '}'
    )

    raw_out = ""
    ds_cmd = cfg.get("r_cmd") or cfg.get("l3_deepseek_cmd") or DEFAULT_CONFIG["r_cmd"]
    direct = _deepseek_direct_json_chat(
        root,
        cfg,
        ds_cmd,
        prompt,
        role="RunGuide",
        task_id="-",
        detail="AI 识别项目启动方式",
        system_prompt="你是严谨的项目交付助手，只返回合法 JSON 对象，不输出多余解释。",
        expect_json="dict",
    )
    if direct is not None and direct[0] == 0:
        raw_out = direct[1]
    else:
        l2_cmd = cfg.get("l2_cmd") or DEFAULT_CONFIG["l2_cmd"]
        code, out, err = run_cli(
            l2_cmd, prompt, root, role="RunGuide", task_id="-", max_steps=1,
            state_root=root, detail="AI 识别项目启动方式",
        )
        if code != 0:
            raise RuntimeError(f"AI 识别启动方式失败：{(err or out)[-300:]}")
        raw_out = out

    parsed = extract_json(raw_out, expect="dict")
    if not isinstance(parsed, dict):
        raise RuntimeError("AI 未返回有效的 JSON 启动指南")

    saved = save_run_guide(root, parsed, source="ai")
    readme_msg = ""
    if sync_readme:
        _, readme_msg = sync_readme_run_section(root, saved, force=True)
    return saved, readme_msg


L3_MODES = {"local", "hybrid", "cloud"}


def is_local_l3_cmd(cmd_template: list[str]) -> bool:
    joined = " ".join(str(x) for x in (cmd_template or [])).lower()
    return "11434" in joined or "--api-key ollama" in joined


def infer_l3_mode(cfg: dict[str, Any]) -> str:
    """迁移旧配置：按原 L3 命令推断三种受支持模式。"""
    main_cmd = cfg.get("l3_cmd") or cfg.get("l3a_cmd") or []
    retry_cmd = cfg.get("l3_deepseek_cmd") or cfg.get("l3_retry_cmd") or cfg.get("l3b_cmd") or []
    if not main_cmd and not retry_cmd:
        return str(DEFAULT_CONFIG["l3_mode"])
    if is_local_l3_cmd(main_cmd):
        return "hybrid" if (retry_cmd and not is_local_l3_cmd(retry_cmd)) else "local"
    return "cloud"


def normalize_l3_config(cfg: dict[str, Any]) -> dict[str, Any]:
    """把 L3 配置收敛为三模式（cloud / hybrid / local），统一同步单 L3、Quick 与重试命令。
    若用户在模型管理中显式保存了自定义组合（l3_custom=True），严格保留用户选择，绝不静默覆盖回默认值。
    """
    cfg.pop("parallel_l3_split", None)
    if cfg.get("l3_custom"):
        role_models = dict(cfg.get("role_models") or {})
        if not cfg.get("l3_cmd") and cfg.get("l3a_cmd"):
            cfg["l3_cmd"] = list(cfg["l3a_cmd"])
        if not role_models.get("l3") and role_models.get("l3a"):
            role_models["l3"] = role_models["l3a"]
        cfg.pop("l3a_cmd", None)
        cfg.pop("l3b_cmd", None)
        role_models.pop("l3a", None)
        role_models.pop("l3b", None)
        cfg["role_models"] = role_models
        return cfg

    mode = str(cfg.get("l3_mode") or "").strip().lower()
    if mode not in L3_MODES:
        mode = infer_l3_mode(cfg)

    local_candidate = list(cfg.get("l3_local_cmd") or cfg.get("l3_cmd") or cfg.get("l3a_cmd") or [])
    cloud_candidate = list(cfg.get("l3_deepseek_cmd") or cfg.get("l3_retry_cmd") or cfg.get("l3b_cmd") or cfg.get("l3_cmd") or [])
    local_cmd = local_candidate if is_local_l3_cmd(local_candidate) else list(DEFAULT_LOCAL_L3_CMD)
    cloud_cmd = cloud_candidate if cloud_candidate and not is_local_l3_cmd(cloud_candidate) else list(DEFAULT_CONFIG["l3_cmd"])

    role_models = dict(cfg.get("role_models") or {})
    local_model = str(
        role_models.get("l3_local")
        or (role_models.get("l3") if is_local_l3_cmd(local_candidate) else "")
        or (role_models.get("l3a") if is_local_l3_cmd(local_candidate) else "")
        or DEFAULT_CONFIG["role_models"]["l3_local"]
    )
    cloud_model = str(
        role_models.get("l3_deepseek")
        or (role_models.get("l3") if cloud_candidate and not is_local_l3_cmd(cloud_candidate) else "")
        or (role_models.get("l3b") if cloud_candidate and not is_local_l3_cmd(cloud_candidate) else "")
        or DEFAULT_CONFIG["role_models"]["l3_deepseek"]
    )

    cfg["l3_mode"] = mode
    cfg["l3_local_cmd"] = local_cmd
    cfg["l3_deepseek_cmd"] = cloud_cmd
    role_models["l3_local"] = local_model
    role_models["l3_deepseek"] = cloud_model

    cfg["l3_retry_cmd"] = list(cloud_cmd)
    if mode == "cloud":
        cfg["l3_cmd"] = list(cloud_cmd)
        role_models.update({"l3": cloud_model, "l3_retry": cloud_model})
    else:
        cfg["l3_cmd"] = list(local_cmd)
        role_models.update({"l3": local_model, "l3_retry": cloud_model})

    cfg.pop("l3a_cmd", None)
    cfg.pop("l3b_cmd", None)
    role_models.pop("l3a", None)
    role_models.pop("l3b", None)
    cfg["role_models"] = role_models
    return cfg


def load_config(root: Path) -> dict[str, Any]:
    paths = ai_paths(root)
    cfg = json.loads(json.dumps(DEFAULT_CONFIG))
    if paths["config"].exists():
        user_cfg = json.loads(paths["config"].read_text(encoding="utf-8"))
        cfg.update(user_cfg)
        if "l3_mode" not in user_cfg:
            cfg["l3_mode"] = infer_l3_mode(user_cfg)
    # 自动升级旧项目 .ai/config.json 中遗留的过低步数（如老默认值 quick_max_steps=20 / l3_retry_max_steps=25），统一不低于 40 步
    if int(cfg.get("quick_max_steps") or 0) < 40:
        cfg["quick_max_steps"] = 40
    if int(cfg.get("l3_retry_max_steps") or 0) < 40:
        cfg["l3_retry_max_steps"] = 40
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
        cfg = apply_global_defaults_to_config(DEFAULT_CONFIG)
        cfg["stacks"] = detected["stacks"]
        cfg["verify_cmd"] = detected["verify_cmd"]
        cfg["lint_cmd"] = detected["lint_cmd"]
        save_config(root, cfg)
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
    defer_css_to_downstream: bool = False,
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
            body = pb.read_text(encoding="utf-8").strip()
            if defer_css_to_downstream and name == "frontend-design":
                # 下游已有明确 CSS 任务负责样式时，替换“必须同步改 .css”的矛盾条文，杜绝 L3 越界碰 CSS 后连续空转 grep
                rewritten_lines: list[str] = []
                for ln in body.splitlines():
                    if "TSX/HTML ↔ CSS 同改" in ln or ("必须同步在对应" in ln and ".css" in ln):
                        rewritten_lines.append(
                            "- **组件类名约定（样式由后续 CSS 任务负责）**：本任务白名单不含 `.css`，严禁尝试修改或反复 `grep` 排查 `.css` 文件；只需沿用项目 BEM 规范为组件写好语义化 `className` 即可。"
                        )
                    else:
                        rewritten_lines.append(ln)
                body = "\n".join(rewritten_lines)
            parts.append(f"[{name}]\n{body}")
    if role == "r" and touches_fe:
        # 前端任务动态补充通用 UI 守卫审查条目（非 UI 任务不灌入，既不丢关键防 Bug 原则又零噪音）
        parts.append(
            "[review-r-frontend]\n"
            "- 前端守卫核查：按钮禁用态与提示是否覆盖 handler 全部提前返回守卫；异步请求/资源错误态是否绑定当前标识（禁止用 `!prev.error` 永久锁死恢复）；"
            "列表空态是否区分加载中/失败/数据源为空/过滤为空；成功后的次级刷新是否与主操作错误隔离（如 `Promise.allSettled`）。"
        )
    joined = "\n\n".join(parts).strip()
    if len(joined) <= max_chars:
        return joined
    # 按完整行边界截断，杜绝把规范条文腰斩成半句话
    head = joined[:max_chars]
    cut_nl = head.rfind("\n")
    return head[:cut_nl].rstrip() if cut_nl >= int(max_chars * 0.65) else head.rstrip()


MAX_PROJECT_LESSONS = 15

# 参考计费单价表（人民币 元 / 百万 Token，对齐 2026 官方公开价目）
# DeepSeek 实行北京时间峰谷分时计费：工作日 9:00-12:00 / 14:00-18:00 为高峰原价，其余夜间/午休/周末全天享 5 折半价（off_peak_factor=0.5）
MODEL_PRICING_CNY: dict[str, dict[str, Any]] = {
    "ollama": {"engine": "Ollama (本地免费)", "billing": "free", "cache_hit": 0.0, "cache_miss": 0.0, "output": 0.0, "off_peak_factor": 1.0, "unit": "本地免费 ¥0"},
    "deepseek-v4-pro": {"engine": "DeepSeek Pro", "billing": "api", "cache_hit": 0.30, "cache_miss": 9.0, "output": 27.0, "off_peak_factor": 0.5, "unit": "峰¥9/¥27 · 闲5折¥4.5/¥13.5 (缓存¥0.15)"},
    "deepseek-reasoner": {"engine": "DeepSeek Reasoner", "billing": "api", "cache_hit": 0.30, "cache_miss": 9.0, "output": 27.0, "off_peak_factor": 0.5, "unit": "峰¥9/¥27 · 闲5折¥4.5/¥13.5 (缓存¥0.15)"},
    "deepseek-flash": {"engine": "DeepSeek", "billing": "api", "cache_hit": 0.04, "cache_miss": 2.0, "output": 8.0, "off_peak_factor": 0.5, "unit": "峰¥2/¥8 · 闲5折¥1/¥4 (缓存¥0.02)"},
    "deepseek": {"engine": "DeepSeek", "billing": "api", "cache_hit": 0.04, "cache_miss": 2.0, "output": 8.0, "off_peak_factor": 0.5, "unit": "峰¥2/¥8 · 闲5折¥1/¥4 (缓存¥0.02)"},
    "kimi": {"engine": "Kimi", "billing": "api", "cache_hit": 0.70, "cache_miss": 4.0, "output": 21.0, "off_peak_factor": 1.0, "unit": "按量 API · ¥4/¥21 每百万(缓存¥0.7)"},
    "kimi-subscription": {"engine": "Kimi Code (会员订阅)", "billing": "subscription", "cache_hit": 0.70, "cache_miss": 4.0, "output": 21.0, "off_peak_factor": 1.0, "unit": "Kimi Code 会员订阅（不扣按量余额）"},
    "agy": {"engine": "AGY (订阅额度)", "billing": "subscription", "cache_hit": 1.0, "cache_miss": 9.0, "output": 36.0, "off_peak_factor": 1.0, "unit": "订阅额度（不扣按量余额）"},
    "claude-opus": {"engine": "Claude Opus (订阅/API)", "billing": "subscription", "cache_hit": 1.45, "cache_miss": 29.0, "output": 145.0, "off_peak_factor": 1.0, "unit": "Opus 参考 $4/$20 每百万"},
    "claude-haiku": {"engine": "Claude Haiku (订阅/API)", "billing": "subscription", "cache_hit": 0.07, "cache_miss": 0.73, "output": 3.63, "off_peak_factor": 1.0, "unit": "Haiku 参考 $0.1/$0.5 每百万"},
    "claude": {"engine": "Claude (订阅/API)", "billing": "subscription", "cache_hit": 0.73, "cache_miss": 14.5, "output": 72.5, "off_peak_factor": 1.0, "unit": "Sonnet 参考 $2/$10 每百万"},
    "codex": {"engine": "Codex (订阅/API)", "billing": "subscription", "cache_hit": 0.73, "cache_miss": 14.5, "output": 72.5, "off_peak_factor": 1.0, "unit": "Codex 参考 $2/$10 每百万"},
}

USD_TO_CNY_REF = 7.25
_BEIJING_TZ = timezone(timedelta(hours=8))


def is_deepseek_peak_hour(ts_str: str = "") -> bool:
    """按 DeepSeek 官方峰谷时段规则判断某次调用是否处于高峰时段（北京时间周一至周五 9:00-12:00、14:00-18:00）。"""
    dt: Optional[datetime] = None
    raw = (ts_str or "").strip()
    if raw:
        try:
            dt = datetime.fromisoformat(raw.replace("Z", "+00:00"))
        except Exception:
            dt = None
    if dt is None:
        dt = datetime.now(timezone.utc)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=datetime.now().astimezone().tzinfo or timezone.utc)
    bj = dt.astimezone(_BEIJING_TZ)
    # 周六(5)、周日(6)全天为空闲半价时段；工作日 9:00-12:00 与 14:00-18:00 为高峰原价时段
    if bj.weekday() >= 5:
        return False
    return (9 <= bj.hour < 12) or (14 <= bj.hour < 18)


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
    if "deepseek-v4-pro" in m_low or ("deepseek" in joined and "pro" in m_low):
        return dict(MODEL_PRICING_CNY["deepseek-v4-pro"])
    if "deepseek-flash" in m_low:
        return dict(MODEL_PRICING_CNY["deepseek-flash"])
    if "deepseek" in joined:
        return dict(MODEL_PRICING_CNY["deepseek"])
    if "kimi" in joined or "moonshot" in joined:
        if "kimi-for-coding" in m_low or "kimi-code" in m_low or _is_kimi_subscription_active():
            return dict(MODEL_PRICING_CNY["kimi-subscription"])
        return dict(MODEL_PRICING_CNY["kimi"])
    if "agy" in joined or "gemini" in m_low:
        return dict(MODEL_PRICING_CNY["agy"])
    if "claude" in joined:
        if "opus" in m_low:
            return dict(MODEL_PRICING_CNY["claude-opus"])
        if "haiku" in m_low:
            return dict(MODEL_PRICING_CNY["claude-haiku"])
        return dict(MODEL_PRICING_CNY["claude"])
    if "codex" in joined or "gpt-" in m_low or "o3" in m_low:
        return dict(MODEL_PRICING_CNY["codex"])
    return {"engine": model or cmd or "Unknown", "billing": "api", "cache_hit": 0.5, "cache_miss": 3.0, "output": 10.0, "off_peak_factor": 1.0, "unit": "参考价 ¥3/¥10 每百万"}


def estimate_event_cost(ev: dict[str, Any]) -> dict[str, Any]:
    """统一计算单条调用事件的真实/估算输入输出 Token 与人民币预计花费（严格区分 API 精确值与 CLI 粗估，并自动核算 DeepSeek 峰谷半价）。"""
    model = str(ev.get("model") or "").strip()
    cmd = str(ev.get("cmd") or "").strip()
    pricing = resolve_model_pricing(model, cmd)

    prompt_tokens = int(ev.get("prompt_tokens", 0) or 0)
    output_tokens = int(ev.get("output_tokens", 0) or 0)
    cache_hit = int(ev.get("cache_hit_tokens", 0) or 0)
    cache_miss = int(ev.get("cache_miss_tokens", 0) or 0)
    token_source = str(ev.get("token_source") or "").strip()
    reported_cost_usd = float(ev.get("cost_usd", 0.0) or 0.0)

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
            # 保守按实测中英文字符/Token 比例（~0.33）估算，不再把 stderr 工具读回内容误算为昂贵输出 Token
            est_rounds = max(steps, 1 + e_chars // 7000)
            est_rounds = min(est_rounds, 20)
            base_in = max(300, int(p_chars * 0.34))
            delta_per_round = max(350, int((e_chars * 0.30) / max(1, est_rounds)) + 300)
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
            output_tokens = max(1, int(o_chars * 0.36 + e_chars * 0.06))
            src = token_source or "kimi_agent_est"
        elif steps > 1:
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

    off_peak_factor = float(pricing.get("off_peak_factor", 1.0) or 1.0)
    pricing_tier = "free" if pricing["billing"] == "free" else "standard"
    discount = 1.0
    if off_peak_factor < 1.0:
        if is_deepseek_peak_hour(str(ev.get("ts") or "")):
            pricing_tier = "peak"
            discount = 1.0
        else:
            pricing_tier = "off_peak"
            discount = off_peak_factor

    is_exact = (pricing["billing"] == "free") or (src in ("api", "transcript", "cli_usage", "cli_json")) or (reported_cost_usd > 0)
    if reported_cost_usd > 0:
        cost_cny = reported_cost_usd * USD_TO_CNY_REF
        src = src if src in ("cli_json", "api") else "cli_json"
    else:
        cost_cny = (
            (cache_hit / 1_000_000.0) * float(pricing["cache_hit"])
            + (cache_miss / 1_000_000.0) * float(pricing["cache_miss"])
            + (output_tokens / 1_000_000.0) * float(pricing["output"])
        ) * discount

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
        "is_exact": is_exact,
        "pricing_tier": pricing_tier,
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


def _extract_cli_usage_from_text(out: str, err: str) -> Optional[dict[str, Any]]:
    """尝试从 CLI 输出/stderr（含 JSON/NDJSON usage 与 cost_usd）中提取精确 Token 用量。"""
    blob = f"{out}\n{err}"[-8000:]
    # 1. 优先解析 JSON / NDJSON 中的结构化 usage（兼容 claude --output-format json / codex --json / kimi stream-json）
    pin_sum = 0
    pout_sum = 0
    hit_sum = 0
    cost_usd_sum = 0.0
    for ln in blob.splitlines():
        s = ln.strip()
        if not (s.startswith("{") and s.endswith("}")):
            continue
        try:
            obj = json.loads(s)
        except Exception:
            continue
        if not isinstance(obj, dict):
            continue
        if obj.get("cost_usd") or obj.get("total_cost_usd"):
            try:
                cost_usd_sum += float(obj.get("total_cost_usd") or obj.get("cost_usd") or 0.0)
            except Exception:
                pass
        u = obj.get("usage") if isinstance(obj.get("usage"), dict) else None
        if u:
            li = int(u.get("input_tokens") or u.get("prompt_tokens") or 0)
            lo = int(u.get("output_tokens") or u.get("completion_tokens") or 0)
            lh = int(
                u.get("cache_read_input_tokens")
                or u.get("prompt_cache_hit_tokens")
                or u.get("cached_input_tokens")
                or ((u.get("prompt_tokens_details") or {}).get("cached_tokens", 0) if isinstance(u.get("prompt_tokens_details"), dict) else 0)
                or 0
            )
            if li + lo > 0:
                pin_sum += li
                pout_sum += lo
                hit_sum += min(lh, li)
    if pin_sum + pout_sum > 0 or cost_usd_sum > 0:
        return {
            "prompt_tokens": pin_sum,
            "cache_hit_tokens": min(hit_sum, pin_sum),
            "cache_miss_tokens": max(0, pin_sum - min(hit_sum, pin_sum)),
            "output_tokens": pout_sum,
            "cost_usd": round(cost_usd_sum, 6),
            "token_source": "cli_json",
        }
    # 2. 文本正则回退（兼容打印 input_tokens: xxx 的 CLI）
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
                "cost_usd": 0.0,
                "token_source": "cli_usage",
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
    """按当前任务所属域精准过滤明显无关的避坑铁律，保留同域与所有逻辑/通用铁律（宁多留不误删）。"""
    if not task or not lessons:
        return lessons
    files = [str(f).lower() for f in (task.get("files") or [])]
    has_py = any(f.endswith(".py") or "backend/" in f for f in files)
    has_fe = any(f.endswith((".vue", ".tsx", ".jsx", ".ts", ".js", ".mjs", ".html", ".css", ".scss")) or "frontend/" in f for f in files)
    has_ui_style = any(f.endswith((".vue", ".tsx", ".jsx", ".svelte", ".html", ".htm", ".css", ".scss", ".less")) for f in files)
    fe_only_cues = (".vue", "前端", "抽屉", "按钮", "面板", "css", "样式", "骨架", "徽章", "voicemix", "disabled")
    be_only_cues = (".py", "后端", "pytest", "ffmpeg", "sqlalchemy", "alembic", "fastapi", "migrations", ".venv")
    # 针对纯逻辑/主进程任务（无 .tsx/.jsx/.vue/.css/.html）：仅剔除纯视觉/CSS/DOM 交互铁律，绝不误删含业务/状态/校验/IPC 逻辑的铁律
    pure_css_dom_cues = (
        "css", "max-width", ":hover", ":focus-within", "行内 style", "内联样式",
        "opacity", "visibility", "white-space", "flex-shrink", "classname",
        "样式", "折行", "悬停", "视觉",
    )
    logic_keep_cues = (
        "ipc", "service", "store", "schema", "storage", "api", "校验", "normalize",
        "validate", "timer", "rollover", "state", "状态机", "持久化", "主进程",
        "sqlite", "sql", "pytest", "vitest", "typecheck", "duration", "breakconfig",
        "任务更新", "计时", "载荷", "payload",
    )
    kept: list[str] = []
    for item in lessons:
        low = item.lower()
        if has_py != has_fe:
            if has_py and not has_fe:
                if any(c in low for c in fe_only_cues) and not any(c in low for c in be_only_cues):
                    continue
            elif has_fe and not has_py:
                if any(c in low for c in be_only_cues) and not any(c in low for c in fe_only_cues):
                    continue
        if files and not has_ui_style:
            if any(c in low for c in pure_css_dom_cues) and not any(c in low for c in logic_keep_cues):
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
    hist.parent.mkdir(parents=True, exist_ok=True)
    with _STATE_LOCK:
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
    try:
        _atomic_write_text(live_file, json.dumps(cur, ensure_ascii=False))
    except Exception:
        pass


def clear_live_state(root: Path) -> None:
    live_file = ai_paths(root)["live"]
    try:
        _atomic_write_text(live_file, json.dumps({"status": "idle", "updated_at": time.time()}))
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
    """轻量探测 CLI 或原生 API 引擎是否就绪（不消耗模型 Token）。
    云端 DeepSeek（已配置 API Key）与本地 Ollama 均支持纯 Python 原生直连，无需强制安装外部 deepseek CLI。
    """
    if not cmd_template:
        return False, "未配置命令"
    binary = cmd_template[0]
    joined = " ".join(str(x) for x in cmd_template).lower()
    if "11434" in joined or "--api-key ollama" in joined:
        cmd_base_url = ""
        for i, tok in enumerate(cmd_template):
            if tok == "--base-url" and i + 1 < len(cmd_template):
                cmd_base_url = str(cmd_template[i + 1]).strip()
                break
            if str(tok).startswith("--base-url="):
                cmd_base_url = str(tok).split("=", 1)[1].strip()
                break
        proj_cfg = load_config(cwd) if (cwd / ".ai" / "config.json").is_file() else None
        cfg_url = get_configured_ollama_base_url(proj_cfg)
        eff_url = cmd_base_url if (cmd_base_url and normalize_ollama_base_url(cmd_base_url) != DEFAULT_OLLAMA_BASE_URL) else cfg_url
        ok_oll, _, _ = list_ollama_models_http(eff_url, timeout=3.0)
        if ok_oll:
            return True, "ollama-api"
        if resolve_cli_binary("ollama"):
            return True, "ollama"
        return False, f"本地 Ollama 服务 ({ollama_native_root(eff_url)}) 未启动且未检测到 `ollama` 命令"
    if Path(str(binary)).name.lower() == "deepseek" and _resolve_deepseek_direct_credentials(cmd_template) is not None:
        return True, "deepseek-api"
    resolved = resolve_cli_binary(binary)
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
    _, st_out, _ = sh(["git", "--no-optional-locks", "status", "--short"], cwd=cwd)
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
        "（警告：上一轮因单条命令连续无输出卡死被中止——常见于后台启动/重启服务如 uvicorn/vite/node server 未重定向 "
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
    if r.startswith("UI"):
        return "ui_polish"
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
    if r.startswith("L3"):
        return "l3"
    return ""


def canonical_cmd_for_engine(engine: str, role_key: str = "l3", ollama_base_url: str = "") -> list[str]:
    b = (engine or "").strip().lower()
    if b == "ollama":
        eff_url = normalize_ollama_base_url(ollama_base_url) if ollama_base_url else get_configured_ollama_base_url()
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
    return [b or "agy", "-p", "{prompt}"]


def _apply_role_model(cmd_template: list[str], role: str, cfg: dict[str, Any]) -> tuple[list[str], str]:
    """根据 .ai/config.json 的 role_models 为对应角色动态注入 --model 参数。返回 (cmd_template, active_model)。"""
    if not cmd_template:
        return cmd_template, ""
    rk = _role_key_from_label(role)
    role_models = cfg.get("role_models") or {}
    model = str(role_models.get(rk, "") or "").strip() if rk else ""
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
    is_local = is_local_l3_cmd(cmd_template)
    role_key = _role_key_from_label(role)
    role_models = cfg.get("role_models") or {}
    model = str((role_models.get("l3_local") if is_local else "") or role_models.get(role_key, "") or "").strip()
    for idx, token in enumerate(cmd_template):
        if token in ("--model", "-m") and idx + 1 < len(cmd_template):
            model = str(cmd_template[idx + 1]).strip()
            break
        if str(token).startswith("--model="):
            model = str(token).split("=", 1)[1].strip()
            break
    engine = "ollama" if is_local else Path(cmd_template[0]).name.lower()
    return f"{engine} · {model}" if model else engine


def _append_file_content(fp: Path, content: str) -> None:
    """分段追加写入文件内容：若原文件非空且末尾无换行、且新内容不以换行开头，自动补 1 个换行符避免两行粘连成语法错误。"""
    prefix = ""
    if content and fp.is_file() and fp.stat().st_size > 0 and not content.startswith(("\n", "\r")):
        try:
            with fp.open("rb") as rf:
                rf.seek(-1, os.SEEK_END)
                if rf.read(1) not in (b"\n", b"\r"):
                    prefix = "\n"
        except OSError:
            pass
    with fp.open("a", encoding="utf-8") as wf:
        if prefix:
            wf.write(prefix)
        wf.write(content)


def _resolve_safe_workspace_path(
    cwd_res: Path,
    raw_rel: str,
    task_id: str,
    *,
    allow_failure_log: bool = False,
) -> tuple[Path, str]:
    """云端 DeepSeek 与本地 Ollama 共用的工作区路径安全校验：禁止越出工作区与随意读写 .ai/ 目录。"""
    raw_clean = str(raw_rel or "").strip()
    if not raw_clean:
        raise ValueError("path 不能为空")
    cand = Path(raw_clean)
    p = cand.resolve() if cand.is_absolute() else (cwd_res / raw_clean).resolve()
    if p != cwd_res and cwd_res not in p.parents:
        raise ValueError(f"禁止越出当前工作区：{raw_rel}")
    rel = p.relative_to(cwd_res).as_posix() if p != cwd_res else "."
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
            raise ValueError("禁止读写 .ai/ 目录（仅允许读取本轮报错指定的 failures/*.log）")
    return p, rel


def _check_workspace_write_allowed(
    rel: str,
    allowed_files: Optional[list[str]],
    enforce_whitelist: bool,
) -> Optional[str]:
    """云端 DeepSeek 与本地 Ollama 共用的实时写盘白名单拦截。"""
    if enforce_whitelist and allowed_files and not is_allowed_file(rel, allowed_files):
        return (
            f"ERROR: 越界禁止修改 `{rel}`！本任务白名单仅允许修改：{allowed_files}。"
            "该文件通常归属其他/下游任务，请勿修改，也不要反复 grep/尝试编辑该文件；"
            "若验收命令因该文件报错且无法在白名单内解决，请直接停止调工具并回复 `BLOCKED_OUT_OF_SCOPE: <根因与该文件路径>`。"
        )
    return None


def _exec_workspace_shell_tool(
    cwd_res: Path,
    cmd_s: str,
    *,
    timeout_s: int = 120,
    max_output_chars: int = 3600,
) -> str:
    """云端 DeepSeek 与本地 Ollama 共用的 run_shell 执行器：
    - 统一自动增量收窄全仓 lint（eslint ./ruff check . -> 仅查本次改动文件）；
    - 统一独立进程组防挂死与超时整树清理；
    - 统一去除 ANSI 颜色码并头尾智能截断输出。"""
    clean_cmd = str(cmd_s or "").strip()
    if not clean_cmd:
        return "ERROR: command 不能为空"
    t_lim = min(180, max(10, int(timeout_s or 120)))
    eff_cmd = clean_cmd
    scoped_note = ""
    try:
        cur_changed = get_changed_files(cwd_res)
        eff_cmd, was_scoped, _ = _scope_verify_cmd_lint_parts(cwd_res, clean_cmd, cur_changed)
        if was_scoped:
            scoped_note = "[增量 Lint] 仅检查本次改动文件，已忽略仓库既有历史文件报错。\n"
    except Exception:
        eff_cmd = clean_cmd
    rc, r_out, r_err, did_timeout = _run_shell_with_pgkill(eff_cmd, cwd_res, t_lim)
    combined = strip_ansi(((r_out or "") + ("\n" + r_err if r_err else "")).strip())
    if did_timeout:
        return f"ERROR: command timed out ({t_lim}s, 已清理子进程组)\n{_truncate_tool_output(combined, max_chars=2000)}"
    return f"{scoped_note}exit={rc}\n{_truncate_tool_output(combined, max_chars=max_output_chars)}"


def _extract_ollama_tool_calls(msg: dict[str, Any]) -> list[tuple[str, str, dict[str, Any]]]:
    """同时兼容 OpenAI 原生 tool_calls 与本地模型（如 qwen2.5-coder）常泄漏的文本 JSON 工具调用块。
    解析失败/超长截断时绝不静默变成 `{}`，而是通过 `__parse_error__` 把精准恢复指导回喂模型。"""
    calls: list[tuple[str, str, dict[str, Any]]] = []
    for idx, tc in enumerate(msg.get("tool_calls") or []):
        fn = tc.get("function") or {}
        name = str(fn.get("name") or "").strip()
        raw_args = fn.get("arguments")
        if raw_args is None or raw_args == "":
            raw_args = "{}"
        parsed_args, parse_err = _parse_tool_call_arguments(name or "tool", raw_args)
        if name:
            args = parsed_args if parsed_args is not None else {"__parse_error__": parse_err}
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
    allowed_files: Optional[list[str]] = None,
) -> tuple[int, str, str]:
    """内置轻量本地 Ollama 工具调用引擎：兼容原生 tool_calls 与文本 JSON 工具块，彻底解决 deepseek-cli 驱动 qwen2.5-coder 4.5秒空退问题。"""
    import urllib.request

    local_cfg = load_config(state_root)
    cfg_base_url = get_configured_ollama_base_url(local_cfg)
    cmd_base_url = ""
    model = active_model
    for i, tok in enumerate(cmd_template):
        if tok == "--base-url" and i + 1 < len(cmd_template):
            cmd_base_url = cmd_template[i + 1].rstrip("/")
        elif str(tok).startswith("--base-url="):
            cmd_base_url = str(tok).split("=", 1)[1].rstrip("/")
        elif tok == "--model" and i + 1 < len(cmd_template) and not model:
            model = cmd_template[i + 1]
    base_url = cmd_base_url if (cmd_base_url and normalize_ollama_base_url(cmd_base_url) != DEFAULT_OLLAMA_BASE_URL) else cfg_base_url
    model = model or "qwen2.5-coder:14b"
    native_root = ollama_native_root(base_url)
    endpoint = f"{native_root}/api/chat"
    idle_timeout_s = float(local_cfg.get("ollama_idle_timeout_s", 300))
    total_timeout_s = float(local_cfg.get("ollama_total_timeout_s", 1800))
    num_ctx = max(4096, int(local_cfg.get("ollama_num_ctx", 8192)))
    num_predict = max(128, int(local_cfg.get("ollama_num_predict", 2048)))
    keep_alive = str(local_cfg.get("ollama_keep_alive", "30m") or "30m")

    tools = [
        {"type": "function", "function": {"name": "grep_search", "description": "Search text/regex in repo using grep -rn", "parameters": {"type": "object", "properties": {"pattern": {"type": "string"}, "path": {"type": "string"}}, "required": ["pattern"]}}},
        {"type": "function", "function": {"name": "read_file", "description": "Read a file slice by 1-based line numbers", "parameters": {"type": "object", "properties": {"path": {"type": "string"}, "start_line": {"type": "integer"}, "end_line": {"type": "integer"}}, "required": ["path"]}}},
        {"type": "function", "function": {"name": "write_file", "description": "Create/overwrite a file, or append to it when append=true (use append=true for large files >250 lines)", "parameters": {"type": "object", "properties": {"path": {"type": "string"}, "content": {"type": "string"}, "append": {"type": "boolean"}}, "required": ["path", "content"]}}},
        {"type": "function", "function": {"name": "edit_file", "description": "Replace exact target text in an existing file", "parameters": {"type": "object", "properties": {"path": {"type": "string"}, "target": {"type": "string"}, "replacement": {"type": "string"}}, "required": ["path", "target", "replacement"]}}},
        {"type": "function", "function": {"name": "run_shell", "description": "Run a shell command in the project workspace", "parameters": {"type": "object", "properties": {"command": {"type": "string"}}, "required": ["command"]}}},
    ]

    enforce_whitelist = bool(
        allowed_files
        and not any(str(p).strip() in ("*", "**", "**/*") for p in allowed_files)
    )
    cwd_res = cwd.resolve()

    def _safe_path(rel: str, allow_failure_log: bool = False) -> tuple[Path, str]:
        return _resolve_safe_workspace_path(cwd_res, rel, task_id, allow_failure_log=allow_failure_log)

    def _check_write_allowed(rel: str) -> Optional[str]:
        return _check_workspace_write_allowed(rel, allowed_files, enforce_whitelist)

    def _exec_tool(name: str, args: dict[str, Any]) -> str:
        try:
            if name == "grep_search":
                pat = str(args.get("pattern") or "")
                sub = str(args.get("path") or ".").strip() or "."
                _, sub_rel = _safe_path(sub, allow_failure_log=True)
                r = subprocess.run(["grep", "-rn", "--exclude-dir=.git", "--exclude-dir=node_modules", "--exclude-dir=.venv", "--exclude-dir=.ai", pat, sub_rel], cwd=cwd, capture_output=True, text=True, timeout=20)
                lines = (r.stdout or "").splitlines()[:60]
                return "\n".join(lines) or "(no matches)"
            if name == "read_file":
                fp, rel = _safe_path(str(args.get("path") or ""), allow_failure_log=True)
                if not fp.is_file():
                    return f"ERROR: file not found: {rel}"
                all_lines = fp.read_text(encoding="utf-8", errors="replace").splitlines()
                s = max(1, int(args.get("start_line") or 1))
                e = min(len(all_lines), int(args.get("end_line") or (s + 120)))
                return "\n".join(f"{i}: {all_lines[i-1]}" for i in range(s, e + 1))[:8000]
            if name == "write_file":
                fp, rel = _safe_path(str(args.get("path") or ""))
                denied = _check_write_allowed(rel)
                if denied:
                    return denied
                fp.parent.mkdir(parents=True, exist_ok=True)
                content_str = str(args.get("content") or "")
                if bool(args.get("append")):
                    _append_file_content(fp, content_str)
                    return f"OK: appended to {rel} (+{len(content_str.splitlines())} lines, total {fp.stat().st_size} bytes)"
                fp.write_text(content_str, encoding="utf-8")
                return f"OK: wrote {rel} ({fp.stat().st_size} bytes)"
            if name == "edit_file":
                fp, rel = _safe_path(str(args.get("path") or ""))
                denied = _check_write_allowed(rel)
                if denied:
                    return denied
                if not fp.is_file():
                    return f"ERROR: file not found: {rel}"
                txt = fp.read_text(encoding="utf-8", errors="replace")
                tgt = str(args.get("target") or args.get("old_str") or "")
                rep = str(args.get("replacement") if args.get("replacement") is not None else (args.get("new_str") or ""))
                if not tgt or tgt not in txt:
                    return "ERROR: target text not found in file; use read_file first"
                fp.write_text(txt.replace(tgt, rep, 1), encoding="utf-8")
                return f"OK: edited {rel}"
            if name == "run_shell":
                return _exec_workspace_shell_tool(cwd_res, str(args.get("command") or ""), timeout_s=120, max_output_chars=3800)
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
    completed_normally = False
    consec_failed_edits = 0
    last_call_sig = ""
    repeat_call_count = 0
    loop_stopped = False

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
                eff_vcmd = task_verify_cmd
                try:
                    eff_vcmd, _, _ = _scope_verify_cmd_lint_parts(cwd, task_verify_cmd, get_changed_files(cwd))
                except Exception:
                    eff_vcmd = task_verify_cmd
                vrc, vout, verr, vtimed = _run_shell_with_pgkill(eff_vcmd, cwd=cwd, timeout_s=120)
                if vtimed or vrc != 0:
                    err_tail = "命令执行超时 (120s)\n" + trim_failure_log(vout, verr, 1400) if vtimed else trim_failure_log(vout, verr, 1600)
                    messages.append({"role": "assistant", "content": last_text})
                    messages.append({"role": "user", "content": f"【结束前自动验证失败】`{eff_vcmd}` 未通过：\n{err_tail}\n请立刻定位报错行号修复，修完再运行验证确保全绿！"})
                    continue
            completed_normally = True
            break

        messages.append({"role": "assistant", "content": msg.get("content") or "", **({"tool_calls": msg["tool_calls"]} if msg.get("tool_calls") else {})})
        for call_id, tname, targs in tool_calls:
            if tname == "run_shell":
                ran_shell = True
            if isinstance(targs, dict) and targs.get("__parse_error__"):
                obs = str(targs["__parse_error__"])
            else:
                obs = _exec_tool(tname, targs)
            if tname in ("edit_file", "write_file"):
                if obs.startswith("ERROR:"):
                    consec_failed_edits += 1
                else:
                    consec_failed_edits = 0
            sig_now = f"{tname}:{json.dumps(targs, ensure_ascii=False, sort_keys=True)[:240]}"
            if sig_now == last_call_sig:
                repeat_call_count += 1
            else:
                last_call_sig = sig_now
                repeat_call_count = 1
            with _STATE_LOCK:
                with log_file.open("a", encoding="utf-8") as lf:
                    lf.write(f"[{role}:OBS {tname}] {obs[:300]}\n")
            if msg.get("tool_calls"):
                messages.append({"role": "tool", "tool_call_id": call_id, "content": obs})
            else:
                messages.append({"role": "user", "content": f"[工具 {tname} 返回结果]\n{obs}"})
        if repeat_call_count >= 4 or consec_failed_edits >= 6:
            loop_stopped = True
            last_text = (last_text + "\n[Guard Summary] 本地模型连续重复失败调用，已提前截停避免空烧步数。").strip()
            break

    dur = round(time.monotonic() - t0, 2)
    exit_code = 0 if completed_normally else 125
    err_out = "" if completed_normally else ("max steps reached" if not loop_stopped else "max steps reached (repeated tool loop)")
    status_icon = "✓" if exit_code == 0 else "⚠"
    print(f"  {status_icon} [{role} | ollama:{model}] ({task_id}) 结束 ({dur}s, exit={exit_code})", flush=True)
    log_event(state_root, {"role": role, "task_id": task_id, "model": f"ollama · {model}", "code": exit_code, "duration_s": dur, "prompt_chars": total_prompt_chars, "output_chars": total_output_chars, "prompt_tokens": prompt_tokens, "output_tokens": output_tokens})
    return exit_code, last_text, err_out


def _truncate_tool_output(text: str, max_chars: int = 3600) -> str:
    """在工具输出写入对话历史之前进行头尾智能截断，保留开头上下文与末尾关键报错，防止长输出滚雪球撑爆 Token。"""
    s = str(text or "")
    if len(s) <= max_chars:
        return s
    head_len = min(800, max_chars // 4)
    tail_len = max(400, max_chars - head_len - 80)
    omitted = len(s) - head_len - tail_len
    return f"{s[:head_len]}\n\n... [已省略中间 {omitted} 字符以节省 Token；如需细节请用 read_file 按行读取或缩小命令输出] ...\n\n{s[-tail_len:]}"


def _non_interactive_env() -> dict[str, str]:
    env = dict(os.environ)
    env.setdefault("CI", "true")
    env.setdefault("NONINTERACTIVE", "1")
    env.setdefault("GIT_TERMINAL_PROMPT", "0")
    return env


def _run_shell_with_pgkill(cmd_s: str, cwd: Path, timeout_s: int) -> tuple[int, str, str, bool]:
    """在独立进程组运行 shell 命令；关闭 stdin 防交互挂死，超时时强杀整棵子进程树，避免 uvicorn/vite/node 遗留孤儿进程占死端口。"""
    proc = subprocess.Popen(
        cmd_s,
        cwd=str(cwd),
        shell=True,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        env=_non_interactive_env(),
        start_new_session=(os.name != "nt"),
    )
    try:
        out, err = proc.communicate(timeout=timeout_s)
        return proc.returncode or 0, out or "", err or "", False
    except subprocess.TimeoutExpired:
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
        try:
            out, err = proc.communicate(timeout=3)
        except Exception:
            out, err = "", ""
        return 124, out or "", err or "", True


def run_gate_shell(
    cmd_s: str,
    cwd: Path,
    timeout_s: int = 180,
    on_output: Optional[Any] = None,
    on_heartbeat: Optional[Any] = None,
) -> tuple[int, str, str, bool]:
    """运行本地门禁命令（lint / verify）：
    - 强制关闭 stdin + 注入 CI=true/NONINTERACTIVE=1，杜绝 npx/vitest/jest/git 交互式卡死；
    - 独立进程组 + 硬超时强杀整棵子进程树；
    - 实时流式读取 stdout/stderr 并回调更新 live.json，避免界面误显「边界检查卡死」或「无输出静默」。
    """
    proc = subprocess.Popen(
        cmd_s,
        cwd=str(cwd),
        shell=True,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        bufsize=1,
        errors="replace",
        env=_non_interactive_env(),
        start_new_session=(os.name != "nt"),
    )
    out_chunks: list[str] = []
    err_chunks: list[str] = []
    lock = threading.Lock()
    last_emit = [-999.0]

    def _reader(stream: Any, bucket: list[str]) -> None:
        if stream is None:
            return
        try:
            for line in iter(stream.readline, ""):
                bucket.append(line)
                clean = line.strip()
                if clean and on_output:
                    now = time.monotonic()
                    with lock:
                        if now - last_emit[0] >= 1.2:
                            last_emit[0] = now
                            should_emit = True
                        else:
                            should_emit = False
                    if should_emit:
                        try:
                            on_output(clean[:220])
                        except Exception:
                            pass
        except Exception:
            pass
        finally:
            try:
                stream.close()
            except Exception:
                pass

    t_out = threading.Thread(target=_reader, args=(proc.stdout, out_chunks), daemon=True)
    t_err = threading.Thread(target=_reader, args=(proc.stderr, err_chunks), daemon=True)
    t_out.start()
    t_err.start()

    t0 = time.monotonic()
    last_hb = t0
    timed_out = False
    while proc.poll() is None:
        now = time.monotonic()
        elapsed = now - t0
        if timeout_s > 0 and elapsed >= timeout_s:
            timed_out = True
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
            break
        if on_heartbeat and (now - last_hb >= 3.0):
            last_hb = now
            try:
                on_heartbeat(round(elapsed, 1))
            except Exception:
                pass
        time.sleep(0.25)

    try:
        proc.wait(timeout=3)
    except Exception:
        pass
    t_out.join(timeout=2)
    t_err.join(timeout=2)

    out_text = "".join(out_chunks).strip()
    err_text = "".join(err_chunks).strip()
    if timed_out:
        note = f"[门禁命令超时] 执行超过 {timeout_s}s 仍未退出，已强杀整棵子进程树（常见原因：缺少依赖触发交互下载、测试进入 watch 模式、或后台服务未关闭）。"
        err_text = f"{err_text}\n{note}".strip() if err_text else note
        return 124, out_text, err_text, True
    return proc.returncode or 0, out_text, err_text, False


def _workspace_content_fingerprint(cwd: Path) -> tuple[tuple[str, str, int, str], ...]:
    """计算当前工作区改动文件的真实内容指纹（状态 + 路径 + 字节数 + SHA1）。
    用于精准判断「本轮编码是否真正改动了代码」，彻底杜绝第 2 轮+因保留上一轮未提交文件而误判为已改动代码。
    """
    fp: list[tuple[str, str, int, str]] = []
    try:
        entries = get_changed_files(cwd)
    except Exception:
        return ()
    for xy, rel in entries:
        p = cwd / rel
        try:
            if p.is_file():
                raw = p.read_bytes()
                fp.append((xy, rel, len(raw), hashlib.sha1(raw).hexdigest()[:16]))
            else:
                fp.append((xy, rel, -1, ""))
        except Exception:
            fp.append((xy, rel, -2, ""))
    fp.sort()
    return tuple(fp)


def _normalize_shell_skeleton(cmd: str) -> str:
    """将 shell 命令归一化为结构骨架，识别仅替换临时日志名/编号的变体死循环（如 vite5173b.log -> vite5173c.log -> ... -> n.log）。"""
    s = (cmd or "").strip()
    if not s:
        return ""
    # 1. 所有 /tmp/... 临时文件路径统一归一化为 /tmp/<TMP>
    s = re.sub(r"/tmp/[^\s'\"|;&<>()]+", "/tmp/<TMP>", s)
    # 2. 端口赋值与端口标志值归一化
    s = re.sub(r"\b(VITE_DEV_PORT|VITE_PORT|PORT)\s*=\s*\d+", r"\1=<PORT>", s)
    s = re.sub(r"(--port|-p)\s+\d+", r"\1 <PORT>", s)
    # 3. 折叠空白
    s = re.sub(r"\s+", " ", s)
    return s[:600]


_INLINE_DEBUG_SHELL_RE = re.compile(
    r"(?:^|[;&|]\s*)(?:"
    r"(?:npx\s+)?(?:tsx|ts-node|node|bun)\s+(?:-e|--eval|-p)\b"
    r"|(?:python3?|py)\s+-c\b"
    r"|(?:python3?|py|node|tsx)\s+-\s*<<"
    r"|cat\s*>\s*/tmp/\S+\s*<<"
    r"|deno\s+eval\b"
    r")",
    re.IGNORECASE,
)


def _is_inline_debug_shell(cmd: str) -> bool:
    """识别临时内联脚本调试命令（如 `npx tsx -e ...` / `node -e ...` / `python -c ...` / `cat > /tmp/dbg.mjs <<EOF`）。
    与正式测试命令（vitest/pytest/typecheck/build）严格区分，避免误伤正常验证。
    """
    return bool(_INLINE_DEBUG_SHELL_RE.search((cmd or "").strip()))


def _format_near_match_snippet(file_lines: list[str], hit_idx: int, radius: int = 5, max_chars: int = 900) -> str:
    """返回失配行前后 ±radius 行原文，帮助 L3 下一步直接一次改准，避免盲猜重试。"""
    s = max(0, hit_idx - radius)
    e = min(len(file_lines), hit_idx + radius + 1)
    snippet = "\n".join(f"L{i + 1}: {file_lines[i].rstrip(chr(10)).rstrip(chr(13))}" for i in range(s, e))
    if len(snippet) > max_chars:
        snippet = snippet[:max_chars] + "\n..."
    return snippet


def _locate_edit_span(txt: str, file_lines: list[str], line_offsets: list[int], norm_file: list[str], rel: str, old_s: str) -> tuple[str, Optional[tuple[int, int]], str]:
    """在原文中唯一定位 old_s 的字符区间 (start, end)。返回 (status, span, info)。"""
    cnt = txt.count(old_s)
    if cnt == 1:
        idx = txt.index(old_s)
        return "ok", (idx, idx + len(old_s)), "exact"
    if cnt > 1:
        hits = []
        pos = 0
        while len(hits) < 6:
            p_idx = txt.find(old_s, pos)
            if p_idx < 0:
                break
            hits.append(f"L{txt[:p_idx].count(chr(10)) + 1}")
            pos = p_idx + max(1, len(old_s))
        return "ambiguous", None, f"old_str 在 {rel} 中匹配到 {cnt} 处（{', '.join(hits)}），请补充前后 2 行上下文使其唯一。"

    # 兜底：行尾空白归一化唯一匹配（严防行尾多空格导致编辑失败重试）
    tgt_lines = old_s.splitlines()
    if tgt_lines:
        norm_tgt = [x.rstrip() for x in tgt_lines]
        win = len(norm_tgt)
        matched_starts = [
            i for i in range(0, len(norm_file) - win + 1)
            if norm_file[i : i + win] == norm_tgt
        ]
        if len(matched_starts) == 1:
            st = matched_starts[0]
            c_start = line_offsets[st]
            c_end = line_offsets[st + win]
            return "ok", (c_start, c_end), "ws_norm"
        # 给出第一非空行的近似行号 + ±5 行真实原文，方便 AI 1 步修正
        first_key = next((x.strip() for x in tgt_lines if len(x.strip()) >= 6), "")
        if not first_key:
            first_key = max((x.strip() for x in tgt_lines), key=len, default="")
            if len(first_key) < 4:
                first_key = ""
        if first_key:
            near_idxs = [i for i, ln in enumerate(file_lines) if first_key in ln][:4]
            if near_idxs:
                near = [f"L{i + 1}" for i in near_idxs]
                snippet = _format_near_match_snippet(file_lines, near_idxs[0], radius=5)
                return (
                    "not_found",
                    None,
                    f"old_str 未精确匹配 {rel}；最接近片段出现在 {', '.join(near)}，首处周边原文如下（请核对后直接修改）：\n{snippet}",
                )
    return "not_found", None, f"old_str 未在 {rel} 中找到，请先用 read_file 确认准确内容。"


def _apply_edit_file_ops(fp: Path, rel: str, args: dict[str, Any]) -> tuple[bool, str]:
    """对允许修改的文件执行单处或原子多处 edit_file（全量预检、任一失配则整批不落盘）。"""
    if not fp.is_file():
        return False, f"ERROR: file not found: {rel}（新建文件请用 write_file）"

    raw_edits = args.get("edits")
    ops: list[tuple[str, str]] = []
    if isinstance(raw_edits, list) and len(raw_edits) > 0:
        for idx, item in enumerate(raw_edits, 1):
            if not isinstance(item, dict):
                return False, f"ERROR: edits[{idx}] 必须是包含 old_str/new_str 的对象（文件未改动）。"
            o_s = str(item.get("old_str") or "")
            n_s = str(item.get("new_str") if item.get("new_str") is not None else "")
            if not o_s:
                return False, f"ERROR: edits[{idx}].old_str 不能为空（文件未改动）。"
            ops.append((o_s, n_s))
    else:
        o_s = str(args.get("old_str") or "")
        n_s = str(args.get("new_str") if args.get("new_str") is not None else "")
        if not o_s:
            return False, "ERROR: old_str 不能为空（或传入非空 edits 数组）"
        ops.append((o_s, n_s))

    txt = fp.read_text(encoding="utf-8", errors="replace")
    file_lines = txt.splitlines(keepends=True)
    line_offsets: list[int] = [0]
    acc = 0
    for ln in file_lines:
        acc += len(ln)
        line_offsets.append(acc)
    norm_file = [x.rstrip("\r\n").rstrip() for x in file_lines]

    resolved: list[tuple[int, int, str, int, str]] = []  # (start, end, replacement, op_idx, mode)
    errors: list[str] = []
    for idx, (o_s, n_s) in enumerate(ops, 1):
        if o_s == n_s:
            errors.append(f"#{idx}: old_str 与 new_str 完全相同，未产生任何改动。")
            continue
        status, span, info = _locate_edit_span(txt, file_lines, line_offsets, norm_file, rel, o_s)
        if status != "ok" or span is None:
            prefix = f"edits[{idx}] " if len(ops) > 1 else ""
            errors.append(f"{prefix}{info}")
            continue
        c_start, c_end = span
        repl = n_s
        if info == "ws_norm" and c_end > c_start and txt[c_end - 1] == "\n" and not repl.endswith("\n"):
            repl = repl + "\n"
        resolved.append((c_start, c_end, repl, idx, info))

    if errors:
        hdr = "ERROR: 批量编辑预检失败（文件未改动）：\n" if len(ops) > 1 else "ERROR: "
        return False, hdr + "\n".join(errors)

    # 检测多处编辑区间是否重叠（严防重叠改坏文件）
    resolved_sorted = sorted(resolved, key=lambda x: (x[0], x[1]))
    for prev, cur in zip(resolved_sorted, resolved_sorted[1:]):
        if prev[1] > cur[0]:
            return False, f"ERROR: edits[{prev[3]}] 与 edits[{cur[3]}] 的修改区域重叠，请合并为同一条编辑后重试（文件未改动）。"

    updated = txt
    changed_ranges: list[str] = []
    for c_start, c_end, repl, _idx, mode in reversed(resolved_sorted):
        start_ln = txt[:c_start].count("\n") + 1
        end_ln = start_ln + repl.rstrip("\n").count("\n")
        suffix = "(ws-norm)" if mode == "ws_norm" else ""
        changed_ranges.append(f"L{start_ln}-L{end_ln}{suffix}")
        updated = updated[:c_start] + repl + updated[c_end:]

    changed_ranges.reverse()
    fp.write_text(updated, encoding="utf-8")
    total_lines = len(updated.splitlines())
    if len(resolved_sorted) == 1:
        return True, f"OK: edited {rel} ({changed_ranges[0]}, total {total_lines} lines)"
    return True, f"OK: batch-edited {rel} ({len(resolved_sorted)} hunks: {', '.join(changed_ranges[:8])}, total {total_lines} lines)"


def _parse_tool_call_arguments(tname: str, raw_args: Any, finish_reason: str = "") -> tuple[Optional[dict[str, Any]], str]:
    """解析模型返回的工具调用 JSON 参数；绝不静默吞掉 JSONDecodeError 变成 `{}`（防止输出超长截断后谎报 `path 不能为空`）。
    返回 (parsed_args, error_message)：成功时 error_message 为空串；失败时 parsed_args 为 None 并返回精准可执行的恢复指导。
    """
    if isinstance(raw_args, dict):
        return dict(raw_args), ""
    raw_str = str(raw_args or "").strip()
    if not raw_str:
        return {}, ""
    try:
        parsed = json.loads(raw_str)
        if isinstance(parsed, dict):
            return parsed, ""
        return None, f"ERROR: 工具 `{tname}` 参数 JSON 必须是对象，收到 {type(parsed).__name__}，请修正后重试。"
    except Exception as exc:
        is_len_cut = (str(finish_reason or "").lower() == "length") or (len(raw_str) >= 6000)
        if is_len_cut:
            return (
                None,
                f"ERROR: 工具 `{tname}` 参数 JSON 因单次输出超过模型最大长度限制（finish_reason={finish_reason or 'length'}, 约 {len(raw_str)} 字符）被中途截断，未能写入磁盘！"
                "请严禁再一次性写入整份超长文件，立即改为分段落盘："
                "第 1 步先用 `write_file(path=..., content=...)` 写入前半段（≤220 行），"
                "第 2 步起用 `write_file(path=..., content=..., append=true)` 分段追加剩余代码（每段 ≤220 行）！",
            )
        return (
            None,
            f"ERROR: 工具 `{tname}` 的参数 JSON 语法不合法（{exc}），请检查引号/换行转义后重试；若写入大文件请分 2~3 段用 `write_file(..., append=true)` 写入。",
        )


def _deepseek_coding_agent(
    cmd_template: list[str],
    prompt: str,
    cwd: Path,
    role: str,
    task_id: str,
    max_steps: int,
    state_root: Path,
    active_model: str,
    cfg: dict[str, Any],
    allowed_files: Optional[list[str]] = None,
) -> Optional[tuple[int, str, str]]:
    """原生 DeepSeek API 直连编码引擎（无需外部 deepseek-cli）：
    - 精简 5 工具 Schema（~650 Token，比外部 CLI 省 ~70% 工具定义）；
    - 工具返回入历史前智能头尾截断，且历史数组严格 append-only 保持字节级前缀一致，吃满 90% 折扣 KV Cache；
    - 实时白名单越界拦截 + 零重置中途提醒动刀 + 100% 精确 API 账单采集；
    - 若未检测到可用 API Key 或第 1 步直连异常，返回 None 自动无缝回退外部 CLI。
    """
    creds = _resolve_deepseek_direct_credentials(cmd_template)
    if creds is None:
        return None
    api_key, base_url = creds
    model = active_model
    for i, tok in enumerate(cmd_template):
        s = str(tok)
        if s in ("--model", "-m") and i + 1 < len(cmd_template) and not model:
            model = str(cmd_template[i + 1]).strip()
        elif s.startswith("--model=") and not model:
            model = s.split("=", 1)[1].strip()
    model = model or "deepseek-chat"
    endpoint = base_url if base_url.endswith("/chat/completions") else f"{base_url}/chat/completions"

    import urllib.request
    import urllib.error

    tools = [
        {
            "type": "function",
            "function": {
                "name": "read_file",
                "description": "Read a workspace file slice with line numbers (max 260 lines per call).",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "path": {"type": "string"},
                        "start_line": {"type": "integer"},
                        "end_line": {"type": "integer"},
                    },
                    "required": ["path"],
                },
            },
        },
        {
            "type": "function",
            "function": {
                "name": "edit_file",
                "description": "Replace exact unique text in an allowed file. Pass old_str+new_str for one edit, OR edits=[{old_str,new_str},...] to atomically apply multiple edits in the same file in one step.",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "path": {"type": "string"},
                        "old_str": {"type": "string"},
                        "new_str": {"type": "string"},
                        "edits": {
                            "type": "array",
                            "items": {
                                "type": "object",
                                "properties": {
                                    "old_str": {"type": "string"},
                                    "new_str": {"type": "string"},
                                },
                                "required": ["old_str", "new_str"],
                            },
                        },
                    },
                    "required": ["path"],
                },
            },
        },
        {
            "type": "function",
            "function": {
                "name": "write_file",
                "description": "Create/overwrite an allowed file, or append to its end when append=true. For large new files (>250 lines), write part 1 first and append remaining chunks with append=true to avoid 8K output truncation.",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "path": {"type": "string"},
                        "content": {"type": "string"},
                        "append": {"type": "boolean"},
                    },
                    "required": ["path", "content"],
                },
            },
        },
        {
            "type": "function",
            "function": {
                "name": "search_text",
                "description": "Search text/regex in workspace (returns up to 40 matching lines).",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "pattern": {"type": "string"},
                        "path": {"type": "string"},
                    },
                    "required": ["pattern"],
                },
            },
        },
        {
            "type": "function",
            "function": {
                "name": "run_shell",
                "description": "Run a shell command in workspace (keep test output concise: pytest -q --tb=short, vitest --reporter=dot).",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "command": {"type": "string"},
                        "timeout_s": {"type": "integer"},
                    },
                    "required": ["command"],
                },
            },
        },
    ]

    enforce_whitelist = bool(
        allowed_files
        and not any(str(p).strip() in ("*", "**", "**/*") for p in allowed_files)
    )
    cwd_res = cwd.resolve()

    def _resolve_workspace_path(raw_rel: str, allow_failure_log: bool = False) -> tuple[Path, str]:
        return _resolve_safe_workspace_path(cwd_res, raw_rel, task_id, allow_failure_log=allow_failure_log)

    def _check_write_allowed(rel: str) -> Optional[str]:
        return _check_workspace_write_allowed(rel, allowed_files, enforce_whitelist)

    edit_count = 0

    def _exec_tool(name: str, args: dict[str, Any]) -> str:
        nonlocal edit_count
        try:
            if name == "read_file":
                fp, rel = _resolve_workspace_path(str(args.get("path") or ""), allow_failure_log=True)
                if not fp.is_file():
                    return f"ERROR: file not found: {rel}"
                all_lines = fp.read_text(encoding="utf-8", errors="replace").splitlines()
                total = len(all_lines)
                if total == 0:
                    return f"[{rel}: empty file (0 lines)]"
                s = max(1, int(args.get("start_line") or 1))
                req_e = int(args.get("end_line") or (s + 219))
                # 单次读取硬上限 260 行，防止一次性把几千行大文件灌爆历史上下文
                capped = (req_e - s + 1) > 260
                e = min(total, min(req_e, s + 259))
                body = "\n".join(f"{i}: {all_lines[i - 1]}" for i in range(s, e + 1))
                hdr = f"[{rel}: L{s}-L{e} / {total}行]" + (" (单次上限260行，如需后续请调整 start_line)" if capped else "")
                return _truncate_tool_output(f"{hdr}\n{body}", max_chars=9000)

            if name == "edit_file":
                fp, rel = _resolve_workspace_path(str(args.get("path") or ""))
                denied = _check_write_allowed(rel)
                if denied:
                    return denied
                ok_edit, msg_edit = _apply_edit_file_ops(fp, rel, args)
                if ok_edit:
                    edit_count += 1
                return msg_edit

            if name == "write_file":
                fp, rel = _resolve_workspace_path(str(args.get("path") or ""))
                denied = _check_write_allowed(rel)
                if denied:
                    return denied
                content = str(args.get("content") or "")
                fp.parent.mkdir(parents=True, exist_ok=True)
                if bool(args.get("append")):
                    _append_file_content(fp, content)
                    edit_count += 1
                    total_lines = len(fp.read_text(encoding="utf-8", errors="replace").splitlines())
                    return f"OK: appended to {rel} (+{len(content.splitlines())} lines, total {total_lines} lines, {fp.stat().st_size} bytes)"
                fp.write_text(content, encoding="utf-8")
                edit_count += 1
                return f"OK: wrote {rel} ({len(content.splitlines())} lines, {fp.stat().st_size} bytes)"

            if name == "search_text":
                pat = str(args.get("pattern") or "").strip()
                if not pat:
                    return "ERROR: pattern 不能为空"
                sub_raw = str(args.get("path") or ".").strip() or "."
                _, sub_rel = _resolve_workspace_path(sub_raw, allow_failure_log=True)
                r = subprocess.run(
                    [
                        "grep", "-rn", "-E",
                        "--exclude-dir=.git", "--exclude-dir=node_modules", "--exclude-dir=.venv",
                        "--exclude-dir=venv", "--exclude-dir=.ai", "--exclude-dir=dist",
                        "--exclude-dir=build", "--exclude-dir=__pycache__",
                        pat, sub_rel,
                    ],
                    cwd=str(cwd_res),
                    capture_output=True,
                    text=True,
                    timeout=20,
                )
                lines = (r.stdout or "").splitlines()
                if not lines:
                    return "(no matches)"
                extra = f"\n... (共 {len(lines)} 条，已截断仅显示前 40 条，请缩小 path 或关键词)" if len(lines) > 40 else ""
                return _truncate_tool_output("\n".join(lines[:40]) + extra, max_chars=3200)

            if name == "run_shell":
                t_lim = min(180, max(10, int(args.get("timeout_s") or 120)))
                return _exec_workspace_shell_tool(cwd_res, str(args.get("command") or ""), timeout_s=t_lim, max_output_chars=3600)

            return f"ERROR: unknown tool {name}"
        except subprocess.TimeoutExpired:
            return "ERROR: command timed out"
        except Exception as exc:
            return f"ERROR: {exc}"

    sys_prompt = (
        "你是高效严谨的软件工程师。请优先使用内置工具完成开发与自测：\n"
        "- `read_file` 单次上限 260 行（大文件按行号分段读取），`search_text` 快速定位符号；\n"
        "- `edit_file` 修改同文件多处时优先传 `edits` 数组 1 步原子完成；新建超过 250 行的大文件时，用 `write_file` 分 2 段写入（第 2 段传 `append: true`），避免单次输出超 8K 截断；\n"
        "- `run_shell` 运行测试保持精简输出（pytest 用 `-q --tb=short`，vitest 用 `--reporter=dot`）；\n"
        "- 严禁修改白名单外文件或重复执行相同只读命令；若核查确认零缺口直接停工具回复 `NO_CHANGES_NEEDED`；"
        "若失败根因完全在白名单外，立即停工具回复 `BLOCKED_OUT_OF_SCOPE: <一句话根因 + 具体冲突文件路径>`。"
    )
    messages: list[dict[str, Any]] = [
        {"role": "system", "content": sys_prompt},
        {"role": "user", "content": prompt},
    ]

    log_file = task_log_path(state_root, task_id)
    display_name = f"deepseek · {model}"
    t0 = time.monotonic()
    total_timeout_s = float(cfg.get("cli_timeout_s", 600))
    steps_limit = max(8, min(int(max_steps or 60), 80))
    nudge_step = min(12, max(6, steps_limit // 3))
    read_only_cap = min(24, max(16, steps_limit // 2)) if role == "L3-code" else min(20, max(12, steps_limit - 4))
    edit_nudged = False
    seen_calls: dict[str, int] = {}
    seen_shell_skeletons: dict[str, int] = {}
    repeat_block_count = 0
    no_edit_shell_steps = 0
    inline_debug_streak = 0
    post_edit_shell_streak = 0
    consecutive_failed_edits = 0
    ws_epoch = 0
    init_ws_fp = _workspace_content_fingerprint(cwd_res)
    prev_ws_fp = init_ws_fp

    acc_prompt_tokens = 0
    acc_cache_hit = 0
    acc_cache_miss = 0
    acc_output_tokens = 0
    steps_used = 0
    last_text = ""
    stdout_trace: list[str] = []

    print(f"  ⚡ [{role} | deepseek-api:{model}] ({task_id}) 原生直连编码执行中 (上限 {steps_limit} 步)...", flush=True)
    with _STATE_LOCK:
        with log_file.open("a", encoding="utf-8") as lf:
            lf.write(
                f"\n{'=' * 72}\n"
                f"[{now_iso()}] CLI_START {role} ({task_id}) | bin=deepseek-api | display={display_name} | attempt=1\n"
                f"{'-' * 72}\n"
                f"[PROMPT ({len(prompt)} chars)]\n{prompt}\n"
                f"{'-' * 72}\n"
            )
            lf.flush()

    update_live_state(
        state_root,
        status="running",
        role=role,
        binary=display_name,
        task_id=task_id,
        detail="原生 DeepSeek API 编码中",
        started_at=time.time(),
        last_activity_at=time.time(),
    )

    def _append_log(line_txt: str) -> None:
        stdout_trace.append(line_txt)
        with _STATE_LOCK:
            with log_file.open("a", encoding="utf-8") as lf:
                lf.write(f"[{role}:STDOUT] {line_txt}\n")
                lf.flush()

    timed_out = False
    hit_max = False
    fatal_err = ""
    exit_code = 0

    for step in range(1, steps_limit + 1):
        if time.monotonic() - t0 > total_timeout_s:
            timed_out = True
            exit_code = 124
            fatal_err = f"原生 DeepSeek 编码超过总时长上限 ({int(total_timeout_s)}s)"
            break

        body: dict[str, Any] = {
            "model": model,
            "messages": messages,
            "tools": tools,
            "tool_choice": "auto",
        }
        if "reasoner" not in model.lower():
            # 显式给满 8192 输出上限（防止中转站默认 4096 截断大文件 write_file）；正常低温度 0.2，触发复读时抬高到 0.45
            body["max_tokens"] = 8192
            body["temperature"] = 0.45 if repeat_block_count > 0 else 0.2
        payload = json.dumps(body, ensure_ascii=False).encode("utf-8")

        resp_data: Optional[dict[str, Any]] = None
        last_net_err = ""
        for net_try in range(2):
            req = urllib.request.Request(
                endpoint,
                data=payload,
                headers={
                    "Content-Type": "application/json",
                    "Authorization": f"Bearer {api_key}",
                    "User-Agent": "ai-team-workflow/1.0",
                },
                method="POST",
            )
            try:
                with urllib.request.urlopen(req, timeout=120) as resp:
                    resp_data = json.loads(resp.read().decode("utf-8", errors="replace"))
                break
            except urllib.error.HTTPError as exc:
                err_body = ""
                try:
                    err_body = exc.read().decode("utf-8", errors="replace")[:500]
                except Exception:
                    pass
                err_text = f"HTTP {exc.code}: {err_body or exc.reason}"
                if exc.code in (401, 402) or is_quota_error("", err_text):
                    exit_code = 1
                    fatal_err = err_text
                    break
                last_net_err = err_text
                if step == 1 and edit_count == 0 and net_try == 1:
                    print(f"  ⚠️ [{role} | deepseek-api] 首步直连失败（{err_text}），自动回退 CLI...", flush=True)
                    return None
                if net_try == 0 and exc.code in (429, 500, 502, 503, 504):
                    time.sleep(2.5)
                    continue
                exit_code = 1
                fatal_err = err_text
                break
            except Exception as exc:
                last_net_err = str(exc)
                if step == 1 and edit_count == 0 and net_try == 1:
                    print(f"  ⚠️ [{role} | deepseek-api] 首步直连异常（{exc}），自动回退 CLI...", flush=True)
                    return None
                if net_try == 0:
                    time.sleep(2.0)
                    continue
                exit_code = 1
                fatal_err = last_net_err
                break

        if fatal_err or resp_data is None:
            if not fatal_err:
                fatal_err = last_net_err or "empty response"
                exit_code = 1
            break

        steps_used = step
        usage = resp_data.get("usage") or {}
        pin = int(usage.get("prompt_tokens", 0) or 0)
        pout = int(usage.get("completion_tokens", 0) or 0)
        hit = int(
            usage.get("prompt_cache_hit_tokens", 0)
            or ((usage.get("prompt_tokens_details") or {}).get("cached_tokens", 0))
            or 0
        )
        miss = int(usage.get("prompt_cache_miss_tokens", 0) or max(0, pin - hit))
        acc_prompt_tokens += pin
        acc_cache_hit += hit
        acc_cache_miss += miss
        acc_output_tokens += pout

        choice0 = (resp_data.get("choices") or [{}])[0]
        finish_reason = str(choice0.get("finish_reason") or "")
        msg = choice0.get("message") or {}
        content_txt = str(msg.get("content") or "")
        t_calls = msg.get("tool_calls") or []

        # 严格 append-only，保持历史消息前缀字节级不变以吃满 DeepSeek KV Cache
        asst_entry: dict[str, Any] = {"role": "assistant", "content": content_txt}
        if t_calls:
            asst_entry["tool_calls"] = t_calls
        if msg.get("reasoning_content") is not None:
            asst_entry["reasoning_content"] = msg.get("reasoning_content")
        messages.append(asst_entry)

        if content_txt.strip():
            last_text = content_txt.strip()
            if t_calls:
                plan_preview = " ".join(last_text.splitlines())[:280]
                _append_log(f"[Plan step {step}] {plan_preview}")

        if not t_calls:
            _append_log(last_text[:1200])
            if "blocked_out_of_scope:" in last_text.lower():
                exit_code = 126
                fatal_err = last_text[:1200]
            break

        stopped_by_guard = False
        step_called_shell = False
        step_called_inline_debug = False
        step_edited_any = False
        for tc_idx, tc in enumerate(t_calls):
            fn = tc.get("function") or {}
            tname = str(fn.get("name") or "").strip()
            tc_id = str(tc.get("id") or f"call_{step}_{tc_idx}")
            raw_args = fn.get("arguments") or "{}"
            parsed_args, parse_err = _parse_tool_call_arguments(tname, raw_args, finish_reason=finish_reason)
            if parse_err or parsed_args is None:
                obs = parse_err or f"ERROR: 工具 `{tname}` 参数解析失败。"
                if tname in ("edit_file", "write_file"):
                    consecutive_failed_edits += 1
                messages.append({"role": "tool", "tool_call_id": tc_id, "content": obs})
                step_line = f"[Worker step {step}] ParseError: {tname} -> {obs.splitlines()[0][:150]}"
                _append_log(step_line)
                update_live_state(
                    state_root,
                    last_activity_at=time.time(),
                    elapsed_s=round(time.monotonic() - t0, 1),
                    last_line=step_line[:160],
                )
                continue

            norm_sig = ""
            is_repeat_blocked = False
            if tname in ("read_file", "search_text", "run_shell"):
                norm_sig = f"{ws_epoch}:{tname}:{json.dumps(parsed_args, sort_keys=True, ensure_ascii=False)}"
                prev_cnt = seen_calls.get(norm_sig, 0)
                seen_calls[norm_sig] = prev_cnt + 1
                if prev_cnt >= 1:
                    is_repeat_blocked = True
                    repeat_block_count += 1
                    obs = (
                        f"⚠️ [防死循环拦截 #{repeat_block_count}] 自上次改动工作区以来你已执行过完全相同的 {tname}，结果不会变化，已拒绝重复执行！"
                        "请立刻三选一：(1) 若发现需要补齐或修复的缺口，下一步直接调用 edit_file/write_file 修改白名单文件；"
                        "(2) 若失败根因完全在白名单外或属于下游未完成任务的测试，立即停止调工具并回复 `BLOCKED_OUT_OF_SCOPE: <根因与冲突文件>`；"
                        "(3) 若本任务属于核查/清理/回归类且现有代码与验收命令均已 100% 满足、无需改任何代码，立即停止调工具并回复核查结论（注明 `NO_CHANGES_NEEDED`）。"
                    )
                elif tname == "run_shell":
                    step_called_shell = True
                    cmd_raw = str(parsed_args.get("command") or "")
                    if _is_inline_debug_shell(cmd_raw):
                        step_called_inline_debug = True
                    skel = _normalize_shell_skeleton(cmd_raw)
                    if skel:
                        skel_key = f"{ws_epoch}:{skel}"
                        skel_cnt = seen_shell_skeletons.get(skel_key, 0) + 1
                        seen_shell_skeletons[skel_key] = skel_cnt
                        if skel_cnt >= 3:
                            is_repeat_blocked = True
                            repeat_block_count += 1
                            obs = (
                                f"⚠️ [防变体死循环拦截 #{repeat_block_count}] 你已在未修改任何源码的情况下连续 {skel_cnt} 次运行高度相似的 shell 命令（仅替换临时文件名或参数）！"
                                "严禁继续用 run_shell 反复做临时实验，请立即调用 edit_file/write_file 修改目标代码，或直接停止调工具汇报根因。"
                            )

            if not is_repeat_blocked:
                before_edits = edit_count
                obs = _exec_tool(tname, parsed_args)
                if edit_count > before_edits:
                    step_edited_any = True
                    ws_epoch += 1
                    repeat_block_count = 0
                    no_edit_shell_steps = 0
                    inline_debug_streak = 0
                    post_edit_shell_streak = 0
                    consecutive_failed_edits = 0
                    prev_ws_fp = _workspace_content_fingerprint(cwd_res)
                elif tname in ("edit_file", "write_file") and obs.startswith("ERROR:"):
                    consecutive_failed_edits += 1
                    if consecutive_failed_edits == 3:
                        obs += (
                            "\n\n[系统提醒] 你已连续 3 次文件编辑失败！严禁继续盲猜 `old_str`："
                            "请先用 `read_file` 核对最新准确行号，或用 `write_file` 一次性完整写入目标白名单文件；"
                            "若是越界文件则请立即放弃该文件，必要时输出 `BLOCKED_OUT_OF_SCOPE: <根因与冲突文件>`。"
                        )
                elif tname == "run_shell":
                    cur_ws_fp = _workspace_content_fingerprint(cwd_res)
                    if cur_ws_fp != prev_ws_fp:
                        prev_ws_fp = cur_ws_fp
                        step_edited_any = True
                        ws_epoch += 1
                        edit_count += 1
                        repeat_block_count = 0
                        no_edit_shell_steps = 0
                        inline_debug_streak = 0
                        post_edit_shell_streak = 0
                        consecutive_failed_edits = 0

            # 中途温和提醒：覆盖“首次未动刀”以及“改完代码后连续空跑调试脚本/shell”两种场景（严格 append-only 不破坏 KV Cache）
            if tc_idx == len(t_calls) - 1:
                if not edit_nudged and edit_count == 0 and (step >= nudge_step or (step_called_shell and no_edit_shell_steps + 1 >= 6)):
                    edit_nudged = True
                    obs += (
                        "\n\n[系统提醒] 你已探索多个步骤但尚未修改文件：请立刻三选一——"
                        "(1) 下一步直接 edit_file/write_file 落地改动；"
                        "(2) 若报错根因在白名单外或属于下游任务的测试，立即停止调工具并输出 `BLOCKED_OUT_OF_SCOPE: <根因与冲突文件路径>`；"
                        "(3) 若本任务为核查/清理类且验收标准与验收命令已 100% 通过、无需任何改动，停止调工具并回复核查结论（带 `NO_CHANGES_NEEDED`）！"
                    )
                elif not step_edited_any and step_called_inline_debug and inline_debug_streak + 1 == 4:
                    obs += (
                        "\n\n[系统提醒] 你已在未改动源码的情况下连续运行 4 次临时内联调试脚本（tsx -e / node -e / python -c 等）。"
                        "请立即停止临时试探：直接调用 `edit_file`/`write_file` 修改目标代码，或运行正式验收命令确认结果后收口！"
                    )
                elif not step_edited_any and edit_count > 0 and step_called_shell and post_edit_shell_streak + 1 == 8:
                    obs += (
                        "\n\n[系统提醒] 你改完代码后已连续运行 8 步 shell 命令且未再修改源码。请立刻三选一："
                        "(1) 若测试已暴露明确根因，直接 `edit_file` 修复；"
                        "(2) 若报错根因在白名单外，立即停止调工具并回复 `BLOCKED_OUT_OF_SCOPE: <根因与冲突文件路径>`；"
                        "(3) 若验收已全绿，直接结束并总结。"
                    )

            messages.append({"role": "tool", "tool_call_id": tc_id, "content": obs})

            arg_preview = ""
            if tname == "run_shell":
                arg_preview = f" (command={str(parsed_args.get('command', ''))[:80]})"
                if not is_repeat_blocked and obs.startswith("exit=") and not obs.startswith("exit=0"):
                    err_lines = [ln.strip() for ln in obs.splitlines()[1:] if ln.strip()]
                    tail_hint = err_lines[-1][:140] if err_lines else ""
                    first_line = obs.splitlines()[0]
                    arg_preview += f" -> {first_line}" + (f" | {tail_hint}" if tail_hint else "")
            elif tname in ("read_file", "edit_file", "write_file"):
                arg_preview = f" (path={parsed_args.get('path', '')})"
                if tname in ("edit_file", "write_file") and obs.startswith("ERROR:"):
                    arg_preview += f" -> {obs.splitlines()[0][:140]}"
            elif tname == "search_text":
                arg_preview = f" (pattern={str(parsed_args.get('pattern', ''))[:40]})"
            step_line = f"[Worker step {step}] {'Blocked-Repeat' if is_repeat_blocked else 'Completed'}: {tname}{arg_preview}"
            _append_log(step_line)
            update_live_state(
                state_root,
                last_activity_at=time.time(),
                elapsed_s=round(time.monotonic() - t0, 1),
                last_line=step_line[:160],
            )

        def _request_wrapup_diagnosis(guard_reason: str) -> str:
            """截停前做 1 次无工具收口总结（吃满 99% KV Cache，~1 秒），杜绝盲杀丢掉真实报错根因。"""
            nonlocal acc_prompt_tokens, acc_cache_hit, acc_cache_miss, acc_output_tokens, last_text
            try:
                wrap_msgs = messages + [
                    {
                        "role": "user",
                        "content": (
                            f"[系统截停收口] {guard_reason}。现在严禁再调用任何工具，请用简洁中文如实报告（务必把结论标签放第一行防截断）：\n"
                            "1. 若失败根因位于白名单外、属于本机环境问题或下游未完成任务的测试/存量文件，**第一行必须直接写** `BLOCKED_OUT_OF_SCOPE: <一句话根因 + 具体冲突文件路径>`；"
                            "若确认全部验收标准与验收命令已 100% 通过无需改代码，**第一行写** `NO_CHANGES_NEEDED: <简短依据>`；\n"
                            "2. 用 2 句话补充你运行测试/检查时看到的关键报错现象，以及为什么未修改白名单文件。"
                        ),
                    }
                ]
                w_body: dict[str, Any] = {
                    "model": model,
                    "messages": wrap_msgs,
                    "tools": tools,
                    "tool_choice": "none",
                    "max_tokens": 850,
                }
                if "reasoner" not in model.lower():
                    w_body["temperature"] = 0.1
                w_req = urllib.request.Request(
                    endpoint,
                    data=json.dumps(w_body, ensure_ascii=False).encode("utf-8"),
                    headers={
                        "Content-Type": "application/json",
                        "Authorization": f"Bearer {api_key}",
                        "User-Agent": "ai-team-workflow/1.0",
                    },
                    method="POST",
                )
                with urllib.request.urlopen(w_req, timeout=45) as w_resp:
                    w_data = json.loads(w_resp.read().decode("utf-8", errors="replace"))
                w_usage = w_data.get("usage") or {}
                w_pin = int(w_usage.get("prompt_tokens", 0) or 0)
                w_pout = int(w_usage.get("completion_tokens", 0) or 0)
                w_hit = int(
                    w_usage.get("prompt_cache_hit_tokens", 0)
                    or ((w_usage.get("prompt_tokens_details") or {}).get("cached_tokens", 0))
                    or 0
                )
                acc_prompt_tokens += w_pin
                acc_cache_hit += w_hit
                acc_cache_miss += int(w_usage.get("prompt_cache_miss_tokens", 0) or max(0, w_pin - w_hit))
                acc_output_tokens += w_pout
                w_txt = str((((w_data.get("choices") or [{}])[0]).get("message") or {}).get("content") or "").strip()
                if w_txt:
                    last_text = w_txt
                    _append_log(f"[Guard Summary] {w_txt[:1800]}")
                    return w_txt
            except Exception:
                pass
            return ""

        if not step_edited_any:
            if step_called_inline_debug:
                inline_debug_streak += 1
            if edit_count == 0 and step_called_shell:
                no_edit_shell_steps += 1
            elif edit_count > 0 and step_called_shell:
                post_edit_shell_streak += 1
        else:
            no_edit_shell_steps = 0
            inline_debug_streak = 0
            post_edit_shell_streak = 0

        if consecutive_failed_edits >= 6:
            guard_msg = f"连续 {consecutive_failed_edits} 次文件编辑失败（old_str 未匹配或越界）"
            _append_log(f"[EDIT_LOOP_GUARD] {role} {guard_msg}，提前截停避免空烧 Token")
            wrap_txt = _request_wrapup_diagnosis(guard_msg)
            if "blocked_out_of_scope:" in wrap_txt.lower():
                exit_code = 126
                fatal_err = wrap_txt[:1500]
            elif edit_count > 0 or _workspace_content_fingerprint(cwd_res) != init_ws_fp:
                # 已有代码改动落盘：保留现场交由本地门禁跑真实 verify 拿精准报错，不丢弃成果
                exit_code = 0
                fatal_err = ""
            else:
                exit_code = 125
                fatal_err = wrap_txt[:1000] or f"Repeated failed edit_file loop stopped early at step {step}."
            stopped_by_guard = True
            break

        if inline_debug_streak >= 7 or post_edit_shell_streak >= 12:
            guard_msg = (
                f"连续 {inline_debug_streak} 步运行临时内联调试脚本未修改源码"
                if inline_debug_streak >= 7
                else f"改完代码后连续 {post_edit_shell_streak} 步空跑 shell 命令未再改源码"
            )
            _append_log(f"[SHELL_LOOP_GUARD] {role} {guard_msg}，提前收口省 Token")
            wrap_txt = _request_wrapup_diagnosis(guard_msg)
            if "blocked_out_of_scope:" in wrap_txt.lower():
                exit_code = 126
                fatal_err = wrap_txt[:1500]
            elif edit_count > 0 or _workspace_content_fingerprint(cwd_res) != init_ws_fp:
                # 已完成部分/全部代码改动：保留磁盘改动，优雅交由本地门禁实测验证（避免继续空跑 30 步撞上限）
                exit_code = 0
                fatal_err = ""
            elif "no_changes_needed" in wrap_txt.lower():
                exit_code = 0
                fatal_err = ""
            else:
                exit_code = 125
                fatal_err = wrap_txt[:1000] or f"Shell debug loop stopped early at step {step}."
            stopped_by_guard = True
            break

        if repeat_block_count >= 3:
            _append_log(f"[LOOP_GUARD] {role} 连续 {repeat_block_count} 次重复/变体调用相同只读命令，已提前截停避免空烧 Token")
            if edit_count == 0 and _workspace_content_fingerprint(cwd_res) == init_ws_fp:
                wrap_txt = _request_wrapup_diagnosis(f"连续 {repeat_block_count} 次重复/变体调用相同命令且未改代码")
                if "blocked_out_of_scope:" in wrap_txt.lower():
                    exit_code = 126
                    fatal_err = wrap_txt[:1200]
                elif "no_changes_needed" in wrap_txt.lower():
                    exit_code = 0
                    fatal_err = ""
                else:
                    exit_code = 125
                    fatal_err = wrap_txt[:1000] or "Repeated identical/variant tool call loop detected and stopped early."
            else:
                exit_code = 0
                fatal_err = ""
            stopped_by_guard = True
            break

        if edit_count == 0 and (step >= read_only_cap or no_edit_shell_steps >= 10):
            cur_fp = _workspace_content_fingerprint(cwd_res)
            if cur_fp == init_ws_fp:
                guard_msg = (
                    f"已连续运行 {no_edit_shell_steps} 步 shell 调试但本轮 0 文件改动"
                    if no_edit_shell_steps >= 10
                    else f"已连续只读 {step} 步未修改任何文件"
                )
                _append_log(f"[READ_LOOP_GUARD] {role} {guard_msg}，提前截停省 Token")
                wrap_txt = _request_wrapup_diagnosis(guard_msg)
                if "blocked_out_of_scope:" in wrap_txt.lower():
                    exit_code = 126
                    fatal_err = wrap_txt[:1200]
                elif "no_changes_needed" in wrap_txt.lower():
                    exit_code = 0
                    fatal_err = ""
                else:
                    exit_code = 125
                    fatal_err = wrap_txt[:1000] or f"Read-only loop guard stopped at step {step} with zero file edits in this round."
                stopped_by_guard = True
                break
            else:
                edit_count += 1
                prev_ws_fp = cur_fp
                no_edit_shell_steps = 0
    else:
        hit_max = True
        exit_code = 1
        fatal_err = f"Max steps reached ({steps_limit}) without a final response."

    dur = round(time.monotonic() - t0, 2)
    hit_pct = int(round((acc_cache_hit / acc_prompt_tokens) * 100)) if acc_prompt_tokens else 0
    status_icon = "✓" if exit_code == 0 else "✗"
    print(
        f"  {status_icon} [{role} | deepseek-api:{model}] ({task_id}) 结束 ({dur}s | {steps_used}步 | 缓存命中 {hit_pct}%)",
        flush=True,
    )
    with _STATE_LOCK:
        with log_file.open("a", encoding="utf-8") as lf:
            lf.write(
                f"[{now_iso()}] CLI_END {role} ({task_id}) | code={exit_code} | {dur}s | steps={steps_used} | "
                f"in={acc_prompt_tokens}(hit={acc_cache_hit}) out={acc_output_tokens} | timed_out={timed_out}\n"
            )
            lf.flush()

    out_combined = ("\n".join(stdout_trace) + (f"\n{last_text}" if last_text and last_text not in "\n".join(stdout_trace) else "")).strip()
    log_event(
        state_root,
        {
            "role": role,
            "task_id": task_id,
            "model": display_name,
            "cmd": "deepseek-api",
            "code": exit_code,
            "duration_s": dur,
            "agent_steps": steps_used,
            "prompt_chars": len(prompt),
            "output_chars": len(out_combined),
            "prompt_tokens": acc_prompt_tokens,
            "cache_hit_tokens": acc_cache_hit,
            "cache_miss_tokens": acc_cache_miss,
            "output_tokens": acc_output_tokens,
            "token_source": "api",
        },
    )
    if exit_code != 0 and fatal_err:
        record_central_error(
            state_root,
            kind="cli_error",
            task_id=task_id,
            stage=role,
            model=display_name,
            exit_code=exit_code,
            summary=f"[{role} | {display_name}] {fatal_err[:200]}",
            detail=fatal_err,
        )
    return exit_code, out_combined, fatal_err


def _deepseek_http_post_with_retry(
    endpoint: str,
    headers: dict[str, str],
    body: dict[str, Any],
    *,
    timeout_s: float,
    role: str,
    model: str,
    task_id: str,
    max_attempts: int = 3,
    backoffs: tuple[float, ...] = (1.5, 4.0),
) -> tuple[Optional[str], int, str]:
    """带指数退避重试的 DeepSeek/OpenAI 兼容 HTTP POST：
    - 遇瞬时 408/429/500/502/503/504（非余额耗尽）或网络超时自动重试，避免 1 秒网络抖动引发整轮熔断；
    - 遇 400 且带 response_format 时自动剥离 response_format 兼容重试一次（适配第三方兼容网关）。
    返回 (raw_text, http_code, err_text)：成功时 raw_text 非空、http_code=200、err_text=""。
    """
    import urllib.error
    import urllib.request

    cur_body = dict(body)
    stripped_rf = False
    attempts = max(1, int(max_attempts))
    last_code = 0
    last_err = ""
    attempt = 0
    while attempt < attempts:
        attempt += 1
        payload = json.dumps(cur_body, ensure_ascii=False).encode("utf-8")
        req = urllib.request.Request(endpoint, data=payload, headers=headers, method="POST")
        try:
            with urllib.request.urlopen(req, timeout=timeout_s) as resp:
                return resp.read().decode("utf-8", errors="replace"), 200, ""
        except urllib.error.HTTPError as exc:
            err_body = ""
            try:
                err_body = exc.read().decode("utf-8", errors="replace")[:500]
            except Exception:
                pass
            last_code = int(getattr(exc, "code", 0) or 0)
            last_err = f"HTTP {last_code}: {err_body or exc.reason}"
            if last_code == 400 and "response_format" in cur_body and not stripped_rf:
                stripped_rf = True
                cur_body.pop("response_format", None)
                attempt -= 1  # 兼容降级不消耗网络重试额度
                continue
            if last_code in (401, 402) or is_quota_error("", last_err):
                return None, last_code, last_err
            if last_code in (408, 429, 500, 502, 503, 504) and attempt < attempts:
                wait_s = backoffs[min(attempt - 1, len(backoffs) - 1)]
                print(
                    f"  ⚠️ [{role} | deepseek-api:{model}] ({task_id}) 瞬时错误 HTTP {last_code}，{wait_s:.1f}s 后重试 ({attempt}/{attempts})...",
                    flush=True,
                )
                time.sleep(wait_s)
                continue
            return None, last_code, last_err
        except Exception as exc:
            last_code = 0
            last_err = str(exc)
            if attempt < attempts:
                wait_s = backoffs[min(attempt - 1, len(backoffs) - 1)]
                print(
                    f"  ⚠️ [{role} | deepseek-api:{model}] ({task_id}) 网络/超时异常（{last_err[:120]}），{wait_s:.1f}s 后重试 ({attempt}/{attempts})...",
                    flush=True,
                )
                time.sleep(wait_s)
                continue
            return None, 0, last_err
    return None, last_code, last_err


def _native_direct_text_chat(
    state_root: Path,
    cfg: dict[str, Any],
    cmd_template: list[str],
    prompt: str,
    role: str,
    task_id: str,
    detail: str,
    active_model: str,
    is_ollama: bool,
    timeout_s: int = 300,
    images: Optional[list[Path]] = None,
) -> Optional[tuple[int, str, str]]:
    """零 CLI 原生 HTTP 文本/规划/验收调用（支持云端 DeepSeek/OpenAI 兼容接口 与 本地 Ollama）：
    让仅配置 API Key 或仅装本地 Ollama 的新用户无需安装任何外部 CLI 即可跑通 L1 / L2 / R / L3 / 终审全链路。
    """
    import urllib.request
    import urllib.error

    model = active_model
    for i, tok in enumerate(cmd_template):
        s = str(tok)
        if s in ("--model", "-m") and i + 1 < len(cmd_template) and not model:
            model = str(cmd_template[i + 1]).strip()
        elif s.startswith("--model=") and not model:
            model = s.split("=", 1)[1].strip()

    t0 = time.monotonic()
    log_file = task_log_path(state_root, task_id)
    if is_ollama:
        cfg_url = get_configured_ollama_base_url(cfg)
        cmd_url = ""
        for i, tok in enumerate(cmd_template):
            if tok == "--base-url" and i + 1 < len(cmd_template):
                cmd_url = str(cmd_template[i + 1]).strip()
            elif str(tok).startswith("--base-url="):
                cmd_url = str(tok).split("=", 1)[1].strip()
        base_url = cmd_url if (cmd_url and normalize_ollama_base_url(cmd_url) != DEFAULT_OLLAMA_BASE_URL) else cfg_url
        model = model or str((cfg.get("role_models") or {}).get("l3_local") or "qwen2.5-coder:14b")
        display = f"ollama · {model}"
        native_root = ollama_native_root(base_url)
        endpoint = f"{native_root}/api/chat"
        idle_timeout_s = float(cfg.get("ollama_idle_timeout_s", 300))
        total_timeout_s = float(max(timeout_s, int(cfg.get("ollama_total_timeout_s", 1800))))
        num_ctx = max(4096, int(cfg.get("ollama_num_ctx", 8192)))
        num_predict = max(512, int(cfg.get("ollama_num_predict", 4096)))
        keep_alive = str(cfg.get("ollama_keep_alive", "30m") or "30m")
        print(f"  ⏳ [{role} | {display}] ({task_id}) {detail or '执行中'}... (原生本地直连)", flush=True)
        update_live_state(
            state_root,
            status="running",
            task_id=task_id,
            role=role,
            binary=display,
            detail=detail or "本地模型直连推理中",
            attempt=1,
            started_at=time.time(),
            last_activity_at=time.time(),
        )
        user_msg: dict[str, Any] = {"role": "user", "content": prompt}
        if images and is_vision_capable_cmd(cmd_template, model):
            b64_list: list[str] = []
            for ip in images[:4]:
                try:
                    b64_str, _ = _encode_image_b64_and_mime(ip)
                    b64_list.append(b64_str)
                except Exception:
                    continue
            if b64_list:
                user_msg["images"] = b64_list
        payload = {
            "model": model,
            "messages": [user_msg],
            "stream": True,
            "keep_alive": keep_alive,
            "options": {"temperature": 0.2, "num_ctx": num_ctx, "num_predict": num_predict},
        }
        try:
            data = _ollama_stream_chat(
                endpoint,
                payload,
                idle_timeout_s=idle_timeout_s,
                total_timeout_s=total_timeout_s,
                on_activity=lambda *_a: update_live_state(state_root, last_activity_at=time.time()),
            )
            content = str((((data.get("choices") or [{}])[0]).get("message") or {}).get("content") or "").strip()
            usage = data.get("usage") or {}
            dur = round(time.monotonic() - t0, 2)
            print(f"  ✓ [{role} | {display}] ({task_id}) 结束 ({dur}s)", flush=True)
            log_event(
                state_root,
                {
                    "role": role,
                    "task_id": task_id,
                    "model": display,
                    "cmd": "ollama-api",
                    "code": 0,
                    "duration_s": dur,
                    "prompt_chars": len(prompt),
                    "output_chars": len(content),
                    "prompt_tokens": int(usage.get("prompt_tokens", 0) or 0),
                    "output_tokens": int(usage.get("completion_tokens", 0) or 0),
                    "token_source": "api",
                },
            )
            debug_log(state_root, f"OLLAMA_TEXT_CALL {role} ({task_id}) | model={model} | {dur}s", content[:4000], task_id=task_id)
            return 0, content, ""
        except Exception as exc:
            dur = round(time.monotonic() - t0, 2)
            err = f"本地 Ollama 原生调用失败 ({dur}s): {exc}"
            print(f"  ✗ [{role} | {display}] ({task_id}) {err}", flush=True)
            record_central_error(state_root, kind="cli_error", task_id=task_id, stage=role, model=display, exit_code=1, summary=err[:200], detail=err)
            return 1, "", err

    creds = _resolve_deepseek_direct_credentials(cmd_template)
    if creds is None:
        return None
    api_key, base_url = creds
    model = model or "deepseek-chat"
    display = f"deepseek · {model}"
    endpoint = base_url if base_url.endswith("/chat/completions") else f"{base_url}/chat/completions"
    print(f"  ⏳ [{role} | {display}] ({task_id}) {detail or '执行中'}... (原生 API 直连)", flush=True)
    update_live_state(
        state_root,
        status="running",
        task_id=task_id,
        role=role,
        binary=display,
        detail=detail or "原生 API 直连执行中",
        attempt=1,
        started_at=time.time(),
        last_activity_at=time.time(),
    )
    msg_content: Any = prompt
    if images and is_vision_capable_cmd(cmd_template, model):
        parts: list[dict[str, Any]] = [{"type": "text", "text": prompt}]
        for ip in images[:4]:
            try:
                b64_str, mime = _encode_image_b64_and_mime(ip)
                parts.append({"type": "image_url", "image_url": {"url": f"data:{mime};base64,{b64_str}"}})
            except Exception:
                continue
        if len(parts) > 1:
            msg_content = parts
    body: dict[str, Any] = {
        "model": model,
        "messages": [{"role": "user", "content": msg_content}],
        "max_tokens": 8192,
    }
    if "reasoner" not in model.lower():
        body["temperature"] = 0.2
    headers = {
        "Content-Type": "application/json",
        "Authorization": f"Bearer {api_key}",
        "Accept": "application/json",
        "User-Agent": "ai-team-workflow/1.0",
    }
    raw, http_code, err_text = _deepseek_http_post_with_retry(
        endpoint,
        headers,
        body,
        timeout_s=max(60, min(int(timeout_s), 360)),
        role=role,
        model=model,
        task_id=task_id,
    )
    if raw is None:
        dur = round(time.monotonic() - t0, 2)
        err = f"DeepSeek API {err_text} ({dur}s)" if http_code else f"DeepSeek 原生直连失败 ({dur}s): {err_text}"
        print(f"  ✗ [{role} | {display}] ({task_id}) {err}", flush=True)
        record_central_error(state_root, kind="cli_error", task_id=task_id, stage=role, model=display, exit_code=1, summary=err[:200], detail=err)
        return 1, "", err
    try:
        data = json.loads(raw)
        msg = ((data.get("choices") or [{}])[0]).get("message") or {}
        content = str(msg.get("content") or "").strip()
        usage = data.get("usage") or {}
        p_tok = int(usage.get("prompt_tokens", 0) or 0)
        c_tok = int(usage.get("completion_tokens", 0) or 0)
        hit = int(usage.get("prompt_cache_hit_tokens", 0) or 0)
        miss = int(usage.get("prompt_cache_miss_tokens", 0) or 0)
        if not hit and not miss and isinstance(usage.get("prompt_tokens_details"), dict):
            hit = int((usage["prompt_tokens_details"]).get("cached_tokens", 0) or 0)
            miss = max(0, p_tok - hit)
        dur = round(time.monotonic() - t0, 2)
        print(f"  ✓ [{role} | {display}] ({task_id}) 结束 ({dur}s, in={p_tok}/hit={hit}, out={c_tok})", flush=True)
        with _STATE_LOCK:
            with log_file.open("a", encoding="utf-8") as lf:
                lf.write(f"\n{'=' * 72}\n[{now_iso()}] DEEPSEEK_DIRECT {role} ({task_id}) | model={model} | {dur}s | in={p_tok} (hit={hit}) out={c_tok}\n{'-' * 72}\n{content[:6000]}\n")
                lf.flush()
        log_event(
            state_root,
            {
                "role": role,
                "task_id": task_id,
                "model": display,
                "cmd": "deepseek-api",
                "code": 0,
                "duration_s": dur,
                "prompt_chars": len(prompt),
                "output_chars": len(content),
                "prompt_tokens": p_tok,
                "cache_hit_tokens": hit,
                "cache_miss_tokens": miss,
                "output_tokens": c_tok,
                "token_source": "api",
            },
        )
        return 0, content, ""
    except Exception as exc:
        dur = round(time.monotonic() - t0, 2)
        err = f"DeepSeek 原生直连响应解析失败 ({dur}s): {exc}"
        print(f"  ✗ [{role} | {display}] ({task_id}) {err}", flush=True)
        record_central_error(state_root, kind="cli_error", task_id=task_id, stage=role, model=display, exit_code=1, summary=err[:200], detail=err)
        return 1, "", err


def run_cli(
    cmd_template: list[str],
    prompt: str,
    cwd: Path,
    role: str,
    task_id: str = "-",
    max_steps: Optional[int] = None,
    detail: str = "",
    project_root: Optional[Path] = None,
    allowed_files: Optional[list[str]] = None,
    images: Optional[list[Path]] = None,
    cfg_override: Optional[dict[str, Any]] = None,
) -> tuple[int, str, str]:
    state_root = project_root or cwd
    cfg = cfg_override if cfg_override is not None else load_config(state_root)
    cmd_template, active_model = _apply_role_model(cmd_template, role, cfg)
    display_name = command_display_name(cmd_template, cfg, role)
    timeout_s = int(cfg.get("cli_timeout_s", 600))
    if role in ("L2-review", "L2-plan-fix", "Kimi-review", "Kimi-escalate", "L1-assist", "L1-escalate", "R-review", "R-review-retry", "R-judge"):
        # 非编码审查/诊断角色启用宽松防失控超时兜底（默认 180s），不中断正常核实，仅防 10 分钟死循环烧爆额度
        timeout_s = min(timeout_s, int(cfg.get("review_timeout_s", 180)))
    idle_timeout_s = float(cfg.get("cli_idle_timeout_s", 90))
    bin_lower = Path(cmd_template[0]).name.lower() if cmd_template else ""
    cmd_joined = " ".join(cmd_template).lower()
    is_ollama_cmd = ("11434" in cmd_joined or "--api-key ollama" in cmd_joined)
    # 本地 Ollama：编码角色走内置兼容工具循环，规划/审查角色走原生流式直连（全程零 CLI 依赖）
    if is_ollama_cmd:
        if "--read-only" not in cmd_template and role.upper().startswith(("L3", "L2-FIX", "UI")):
            return _ollama_coding_agent(cmd_template, prompt, cwd, role, task_id, int(max_steps or 60), state_root, active_model, allowed_files=allowed_files)
        direct_oll = _native_direct_text_chat(state_root, cfg, cmd_template, prompt, role, task_id, detail, active_model, is_ollama=True, timeout_s=timeout_s, images=images)
        if direct_oll is not None:
            return direct_oll
    # 云端 DeepSeek：编码角色走原生直连编码引擎，规划/验收/诊断角色走原生直连文本接口（仅凭 1 个 API Key 即可零 CLI 跑通全流程）
    if cfg.get("use_native_deepseek_agent", True) and bin_lower == "deepseek" and not is_ollama_cmd:
        if "--read-only" not in cmd_template and role.upper().startswith(("L3", "L2-FIX", "UI")):
            native_res = _deepseek_coding_agent(
                cmd_template, prompt, cwd, role, task_id, int(max_steps or 60), state_root, active_model, cfg, allowed_files=allowed_files
            )
            if native_res is not None:
                return native_res
        else:
            native_txt = _native_direct_text_chat(state_root, cfg, cmd_template, prompt, role, task_id, detail, active_model, is_ollama=False, timeout_s=timeout_s, images=images)
            if native_txt is not None:
                return native_txt
    # agy / claude 等非流式深度思考型 CLI 在多文件编辑期间可能长时间无 stdout 输出，单独放宽阈值并启用磁盘改动心跳续期
    is_non_stream_coder = bin_lower in ("agy", "claude", "kimi", "codex") and role.upper().startswith(("L2-FIX", "L3", "UI"))
    if bin_lower in ("agy", "claude"):
        if is_non_stream_coder:
            timeout_s = max(timeout_s, 900)
        l1_idle = float(cfg.get("l1_idle_timeout_s", 300))
        if is_non_stream_coder:
            l1_idle = max(l1_idle, 420.0)
        idle_timeout_s = min(float(timeout_s), max(idle_timeout_s, l1_idle))
    elif "11434" in cmd_joined or "ollama" in cmd_joined:
        # 本地 Ollama 首次加载 18GB 模型与长上下文推理可能需要 120s+，适当放宽心跳阈值
        idle_timeout_s = min(float(timeout_s), max(idle_timeout_s, 240.0))
    reconnect_retries = int(cfg.get("reconnect_retries", 1))
    if role.upper().startswith("UI"):
        reconnect_retries = 0
    if bin_lower == "deepseek" and "11434" not in cmd_joined and "ollama" not in cmd_joined:
        # 云端 DeepSeek 按步计费，最多重连 1 次避免网络抖动烧 4 倍账单
        reconnect_retries = min(reconnect_retries, 1)
    backoffs = cfg.get("reconnect_backoff_s", [3, 8, 15])

    cmd = _render_cmd(cmd_template, prompt, max_steps, cwd=cwd)
    if images and bin_lower == "codex" and len(cmd) >= 2 and cmd[1] == "exec":
        img_flags: list[str] = []
        for ip in images[:4]:
            img_flags.extend(["-i", str(ip)])
        cmd = [cmd[0], cmd[1], *img_flags, *cmd[2:]]
    binary = cmd[0]
    resolved_binary = resolve_cli_binary(binary)
    if not resolved_binary:
        msg = (
            f"[{role}] 未找到命令 `{binary}`。\n"
            f"请安装 `{binary}`，或在「⚙ 设置 → API / CLI / 本地模型」中配置自定义 CLI 路径。"
        )
        debug_log(state_root, f"CLI_MISSING {role} ({task_id})", msg, task_id=task_id)
        sys.exit(msg)
    cmd[0] = resolved_binary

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
    acc_cost_usd = 0.0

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
            role in ("L3-code", "L3-fix")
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
                env=_build_cli_subprocess_env(cfg),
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

            # 磁盘改动心跳检测：agy/claude 等非流式编码 CLI 在修改多个文件期间不会打印 stdout，
            # 每 6 秒扫描一次工作区真实内容指纹，只要仍在持续改文件就自动续期心跳，绝不误杀！
            last_fs_check = t0
            last_ws_fp = _workspace_content_fingerprint(cwd) if is_non_stream_coder else ()
            while True:
                ret = proc.poll()
                if ret is not None:
                    code = ret
                    break
                now_m = time.monotonic()
                if is_non_stream_coder and (now_m - last_fs_check) >= 6.0:
                    last_fs_check = now_m
                    cur_ws_fp = _workspace_content_fingerprint(cwd)
                    if cur_ws_fp != last_ws_fp:
                        last_ws_fp = cur_ws_fp
                        with lock:
                            last_activity[0] = now_m
                        update_live_state(
                            state_root,
                            last_activity_at=time.time(),
                            last_line=f"[{role}] 正在写入代码文件（工作区已变动 {len(cur_ws_fp)} 个文件）",
                        )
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
                acc_prompt_tokens += int(cli_u.get("prompt_tokens", 0) or 0)
                acc_cache_hit += int(cli_u.get("cache_hit_tokens", 0) or 0)
                acc_cache_miss += int(cli_u.get("cache_miss_tokens", 0) or 0)
                acc_output_tokens += int(cli_u.get("output_tokens", 0) or 0)
                acc_cost_usd += float(cli_u.get("cost_usd", 0.0) or 0.0)
                acc_token_source = str(cli_u.get("token_source") or "cli_usage")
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
    if acc_prompt_tokens + acc_output_tokens > 0 or acc_cost_usd > 0:
        ev_payload.update({
            "prompt_tokens": acc_prompt_tokens,
            "cache_hit_tokens": acc_cache_hit,
            "cache_miss_tokens": acc_cache_miss,
            "output_tokens": acc_output_tokens,
            "token_source": acc_token_source or "transcript",
        })
        if acc_cost_usd > 0:
            ev_payload["cost_usd"] = round(acc_cost_usd, 6)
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


RUNTIME_NOISE_DIRS = {
    ".ai",
    "node_modules",
    ".venv",
    "venv",
    ".virtualenv",
    "__pycache__",
    ".pytest_cache",
    ".mypy_cache",
    ".ruff_cache",
    ".tox",
    ".nox",
    ".vite",
    ".turbo",
    ".parcel-cache",
    ".cache",
    ".next",
    ".nuxt",
    ".svelte-kit",
    ".output",
    "coverage",
    ".nyc_output",
    "dist",
    "target",
}
RUNTIME_NOISE_NAMES = {".DS_Store", "Thumbs.db"}
RUNTIME_NOISE_SUFFIXES = {".pyc", ".pyo", ".tsbuildinfo"}

MANIFEST_LOCKFILE_MAP: dict[str, tuple[str, ...]] = {
    "package.json": ("package-lock.json", "pnpm-lock.yaml", "yarn.lock", "bun.lock", "bun.lockb"),
    "pyproject.toml": ("uv.lock", "poetry.lock", "pdm.lock"),
    "Cargo.toml": ("Cargo.lock",),
    "go.mod": ("go.sum",),
    "Gemfile": ("Gemfile.lock",),
    "composer.json": ("composer.lock",),
}


def _norm_rel(path_str: str) -> str:
    return path_str[2:] if path_str.startswith("./") else path_str


def _is_runtime_noise(rel_path: str) -> bool:
    parts = Path(rel_path).parts
    if any(part in RUNTIME_NOISE_DIRS or part.endswith(".egg-info") for part in parts):
        return True
    name = parts[-1] if parts else rel_path
    if name in RUNTIME_NOISE_NAMES:
        return True
    return Path(name).suffix in RUNTIME_NOISE_SUFFIXES


def _git_status_exclude_pathspecs() -> list[str]:
    specs: list[str] = ["."]
    for d in sorted(RUNTIME_NOISE_DIRS):
        specs.append(f":(exclude){d}")
        specs.append(f":(glob,exclude)**/{d}/**")
    return specs


def get_changed_files(root: Path) -> list[tuple[str, str]]:
    """返回 [(status_xy, rel_path), ...]，包含未跟踪新建文件，自动跳过 .ai/、node_modules/、.venv/、dist/ 等依赖与运行缓存"""
    base_cmd = ["git", "--no-optional-locks", "status", "--porcelain", "-z", "-uall"]
    res = subprocess.run(
        [*base_cmd, "--", *_git_status_exclude_pathspecs()],
        cwd=str(root),
        stdin=subprocess.DEVNULL,
        capture_output=True,
    )
    if res.returncode != 0:
        res = subprocess.run(
            base_cmd,
            cwd=str(root),
            stdin=subprocess.DEVNULL,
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
    rel_p = Path(norm)
    for pat in allowed_patterns:
        pat_norm = _norm_rel(pat)
        if norm == pat_norm or fnmatch.fnmatch(norm, pat_norm):
            return True
        pat_p = Path(pat_norm)
        lock_names = MANIFEST_LOCKFILE_MAP.get(pat_p.name)
        if lock_names and rel_p.parent == pat_p.parent and rel_p.name in lock_names:
            return True
    return False


def _git_write_with_lock_retry(
    cmd: list[str],
    cwd: Path,
    attempts: int = 6,
    stale_lock_age_s: float = 30.0,
) -> tuple[int, str, str]:
    """执行需要写入 .git/index 的 Git 命令，遇瞬时 index.lock 冲突自动退避重试，陈旧死锁(>30s)自动清理后重试。"""
    backoffs = (0.3, 0.6, 1.0, 1.5, 2.0, 2.5)
    code, out, err = 0, "", ""
    for idx in range(max(1, attempts)):
        code, out, err = sh(cmd, cwd=cwd)
        if code == 0:
            return code, out, err
        combined = f"{err}\n{out}".lower()
        if "index.lock" not in combined:
            return code, out, err
        if idx >= 2:
            lc, lock_rel, _ = sh(["git", "--no-optional-locks", "rev-parse", "--git-path", "index.lock"], cwd=cwd)
            if lc == 0 and lock_rel:
                lock_path = Path(lock_rel) if Path(lock_rel).is_absolute() else (cwd / lock_rel)
                try:
                    if lock_path.exists():
                        age = time.time() - lock_path.stat().st_mtime
                        if age >= stale_lock_age_s:
                            lock_path.unlink(missing_ok=True)
                            print(
                                f"  ⚠️ [Git 锁清理] 检测到陈旧锁文件 {lock_path.name}（已静默 {int(age)}s），已自动清理并重试...",
                                flush=True,
                            )
                            continue
                except OSError:
                    pass
        if idx + 1 < attempts:
            time.sleep(backoffs[min(idx, len(backoffs) - 1)])
    return code, out, err


def rollback_changes(root: Path, changed: list[tuple[str, str]]) -> None:
    """精准回滚指定的变更文件列表：
    - 仅对传入文件做定向 git reset，绝不误清无关文件的暂存区；
    - 自动区分 HEAD 已跟踪文件（checkout 还原）与新增/未跟踪/intent-to-add 文件（从索引移除并删除），
      避免 git add -N 后的新文件执行 git checkout 失败残留。"""
    if not changed:
        return
    dedup_paths: list[str] = []
    seen: set[str] = set()
    for _xy, rel in changed:
        norm = _norm_rel(rel)
        if not norm or norm in seen or _is_runtime_noise(norm):
            continue
        seen.add(norm)
        dedup_paths.append(norm)
    if not dedup_paths:
        return

    has_head = has_head_commit(root)
    if has_head:
        _git_write_with_lock_retry(["git", "reset", "-q", "HEAD", "--", *dedup_paths], cwd=root)
        # 精确查询哪些路径存在于 HEAD：存在的用 checkout 还原，不存在的一律视为新增文件直接删除
        in_head: set[str] = set()
        res = subprocess.run(
            ["git", "--no-optional-locks", "ls-tree", "-z", "--name-only", "HEAD", "--", *dedup_paths],
            cwd=str(root),
            stdin=subprocess.DEVNULL,
            capture_output=True,
        )
        if res.returncode == 0:
            raw_tree = res.stdout.decode("utf-8", errors="replace")
            in_head = {_norm_rel(tok) for tok in raw_tree.split("\0") if tok}
        tracked_paths = [p for p in dedup_paths if p in in_head]
        new_paths = [p for p in dedup_paths if p not in in_head]
        if tracked_paths:
            _git_write_with_lock_retry(["git", "checkout", "--", *tracked_paths], cwd=root)
        for rel in new_paths:
            target = root / rel
            if target.is_file() or target.is_symlink():
                target.unlink(missing_ok=True)
    else:
        _git_write_with_lock_retry(["git", "rm", "-rf", "--cached", "--ignore-unmatch", "--", *dedup_paths], cwd=root)
        for rel in dedup_paths:
            target = root / rel
            if target.is_file() or target.is_symlink():
                target.unlink(missing_ok=True)


def get_filtered_diff(root: Path, changed: list[tuple[str, str]], cfg: dict[str, Any], truncate: bool = True) -> str:
    allowed_paths = [rel for _, rel in changed]
    untracked = [rel for xy, rel in changed if xy == "??"]
    if untracked:
        _git_write_with_lock_retry(["git", "add", "-N", "--", *untracked], cwd=root)

    excludes = [f":!{pat}" for pat in cfg.get("diff_exclude_globs", [])]
    base_args = ["git", "--no-optional-locks", "diff", "HEAD" if has_head_commit(root) else "--cached", "--", *allowed_paths, *excludes]
    _, stat_out, _ = sh(["git", "--no-optional-locks", "diff", "--stat", "HEAD" if has_head_commit(root) else "--cached", "--", *allowed_paths], cwd=root)
    _, diff_out, _ = sh(base_args, cwd=root)

    if untracked:
        _git_write_with_lock_retry(["git", "reset", "-q", "--", *untracked], cwd=root)

    max_chars = int(cfg.get("diff_max_chars", 12000))
    if truncate and len(diff_out) > max_chars:
        diff_out = diff_out[:max_chars] + "\n... [Diff 已截断以节省 Token]"
    return f"变更概览：\n{stat_out}\n\n详细 Diff：\n{diff_out}".strip()


def get_diff_for_review(
    root: Path,
    changed: list[tuple[str, str]],
    cfg: Optional[dict[str, Any]] = None,
    max_chars: int = 4000,
) -> str:
    """生成用于 L2/L1 排错与熔断诊断的精简现场 Diff（尊重 diff_exclude_globs，兼容未跟踪文件）。"""
    if not changed:
        return ""
    eff_cfg = dict(DEFAULT_CONFIG)
    if cfg:
        eff_cfg.update(cfg)
    eff_cfg["diff_max_chars"] = max(500, int(max_chars))
    return get_filtered_diff(root, changed, eff_cfg, truncate=True)


def get_business_focused_diff(
    root: Path,
    changed: list[tuple[str, str]],
    cfg: dict[str, Any],
) -> str:
    """为 L2 内容/体验验收生成聚焦业务与 UI 的 Diff：
    - 若同时改动了业务文件与测试文件，则完整保留业务/前端 Diff，测试文件压缩为 1 行统计摘要（单测已由本地门禁与 R 审计通过），
      既省掉 L2 (Kimi) 35%~50% 高价 Token，又避免测试样板把业务代码挤出截断上限；
    - 若任务只改动了测试文件，则原样返回完整 Diff。
    """
    if not changed:
        return ""
    biz_changed = [(xy, rel) for xy, rel in changed if not is_test_file(rel)]
    test_changed = [(xy, rel) for xy, rel in changed if is_test_file(rel)]
    if not biz_changed or not test_changed:
        return get_filtered_diff(root, changed, cfg, truncate=True)

    biz_diff = get_filtered_diff(root, biz_changed, cfg, truncate=True)
    test_names = ", ".join(rel for _, rel in test_changed[:8])
    extra_cnt = f" 等 {len(test_changed)} 个测试文件" if len(test_changed) > 8 else ""
    test_note = (
        f"\n\n[已省略测试文件样板 Diff（已通过本地单测与 R 代码审计，聚焦上方业务与体验改动）]\n"
        f"- 涉及测试文件：{test_names}{extra_cnt}"
    )
    return f"{biz_diff}{test_note}".strip()


_LINT_JS_EXTS = {".ts", ".tsx", ".js", ".jsx", ".mjs", ".cjs", ".vue", ".svelte"}


def _scope_lint_cmd_to_changed(
    root: Path,
    lint_cmd: str,
    changed: list[tuple[str, str]],
    allow_missing: bool = False,
) -> tuple[str, bool, str]:
    """将全仓型 linter（eslint . / ruff check . / flake8 .）自动收窄为只严查本次任务改动的文件，
    保证本任务新写/触碰的代码 100% 过检，同时绝不被老项目未动过的存量技术债死锁。
    返回 (effective_cmd, is_scoped, skip_note)：
    - 若 effective_cmd 为空且 is_scoped=True，表示本次改动不含该 linter 对应的语言文件，可直接跳过。
    - 非文件级 linter（如 tsc / typecheck / cargo check / go vet / 复合命令）原样返回。
    """
    cmd = (lint_cmd or "").strip()
    if not cmd or not changed:
        return cmd, False, ""
    if any(op in cmd for op in ("&&", "||", ";", "|")):
        return cmd, False, ""

    existing_changed: list[str] = []
    for xy, rel in changed:
        if "D" in str(xy or ""):
            continue
        norm = _norm_rel(rel)
        if not norm or any(ch in norm for ch in ("*", "?", "[")):
            if allow_missing:
                return cmd, False, ""
            continue
        if allow_missing or (root / norm).is_file():
            existing_changed.append(norm)
    if not existing_changed:
        return cmd, False, ""

    # 1. JS/TS package.json `lint` 脚本（如 pnpm/npm/yarn/bun run lint -> eslint .）或直接 `eslint .`
    pm_match = re.match(r"^(pnpm|npm|yarn|bun)\s+(?:run\s+)?lint(?:\s+--.*)?$", cmd)
    direct_eslint = re.match(r"^(?:(pnpm\s+exec|npx|yarn|bunx)\s+)?eslint\s+\.(?:\s+.*)?$", cmd)
    is_eslint_whole_repo = False
    eslint_runner = ""
    extra_flags: list[str] = []

    if pm_match:
        pm = pm_match.group(1)
        pkg_path = root / "package.json"
        if pkg_path.is_file():
            try:
                pkg = json.loads(pkg_path.read_text(encoding="utf-8", errors="replace"))
                lint_script = str(((pkg.get("scripts") or {}).get("lint")) or "").strip()
            except Exception:
                lint_script = ""
            # 仅当 scripts.lint 是纯 eslint 全仓命令（不含 && / tsc / next lint 等复合逻辑）时收窄
            if lint_script and not any(op in lint_script for op in ("&&", "||", ";", "|")):
                if re.match(r"^(?:npx\s+|pnpm\s+exec\s+)?eslint\b", lint_script):
                    is_eslint_whole_repo = True
                    eslint_runner = {
                        "pnpm": "pnpm exec eslint",
                        "yarn": "yarn eslint",
                        "bun": "bunx eslint",
                        "npm": "npx --no-install eslint",
                    }[pm]
                    mw = re.search(r"--max-warnings(?:=|\s+)\d+", lint_script)
                    if mw:
                        extra_flags.append(mw.group(0))
    elif direct_eslint:
        is_eslint_whole_repo = True
        prefix = (direct_eslint.group(1) or "").strip()
        eslint_runner = f"{prefix} eslint".strip() if prefix else "eslint"
        mw = re.search(r"--max-warnings(?:=|\s+)\d+", cmd)
        if mw:
            extra_flags.append(mw.group(0))

    if is_eslint_whole_repo:
        js_targets = [r for r in existing_changed if Path(r).suffix.lower() in _LINT_JS_EXTS]
        if not js_targets:
            return "", True, "本任务未改动 JS/TS 文件，跳过全仓 ESLint"
        quoted = " ".join(shlex.quote(r) for r in js_targets)
        flags_str = (" " + " ".join(extra_flags)) if extra_flags else ""
        return f"{eslint_runner}{flags_str} {quoted}", True, ""

    # 2. Python 全仓 ruff check . / flake8 .
    py_lint_m = re.match(r"^((?:\S+/)?(?:ruff\s+check|flake8)|python3?\s+-m\s+(?:ruff\s+check|flake8))\s+\.(\s+.*)?$", cmd)
    if py_lint_m:
        py_targets = [r for r in existing_changed if Path(r).suffix.lower() == ".py"]
        if not py_targets:
            return "", True, "本任务未改动 Python 文件，跳过全仓 Python Lint"
        quoted = " ".join(shlex.quote(r) for r in py_targets)
        tail_flags = (py_lint_m.group(2) or "").strip()
        tail_part = f" {tail_flags}" if tail_flags else ""
        return f"{py_lint_m.group(1)} {quoted}{tail_part}", True, ""

    return cmd, False, ""


def _scope_verify_cmd_lint_parts(
    root: Path,
    verify_cmd: str,
    changed: list[tuple[str, str]],
    allow_missing: bool = False,
) -> tuple[str, bool]:
    """当 verify_cmd 由 `&&` 串接且夹带全仓 linter（如 `pnpm run check && pnpm run lint && pnpm run build`）时，
    仅把其中的全仓 lint 子段自动收窄为本任务改动文件；typecheck / build / vitest / pytest 等其余段原样严格保留。
    """
    raw = (verify_cmd or "").strip()
    if not raw or not changed or any(op in raw for op in ("||", ";", "|", "\n", "(")):
        return raw, False
    parts = [p.strip() for p in raw.split("&&") if p.strip()]
    if not parts:
        return raw, False

    new_parts: list[str] = []
    any_scoped = False
    for part in parts:
        eff, is_scoped, _ = _scope_lint_cmd_to_changed(root, part, changed, allow_missing=allow_missing)
        if is_scoped:
            any_scoped = True
            if eff:
                new_parts.append(eff)
        else:
            new_parts.append(part)

    if not any_scoped or not new_parts:
        return raw, False
    return " && ".join(new_parts), True


def _lint_errors_are_all_untouched_legacy(
    root: Path,
    full_log: str,
    changed: list[tuple[str, str]],
    allowed_files: list[str],
) -> tuple[bool, list[str]]:
    """兜底核验：当自定义全仓 lint 失败时，解析日志中所有真实仓内报错文件路径。
    仅当：(1) 成功解析出至少 1 个真实仓内文件，且 (2) 100% 报错文件既不在本任务改动集合内、也不在白名单内
    时才判定为「纯未改动存量旧债」（绝不放过配置崩溃或本任务自身报错）。
    """
    clean = strip_ansi(full_log or "")
    root_res = root.resolve()
    root_str = root_res.as_posix().rstrip("/")
    reported: set[str] = set()

    def _try_add_path(raw_p: str) -> None:
        cand = raw_p.strip().strip("'\"`")
        if not cand or "://" in cand:
            return
        try:
            p = Path(cand)
            if p.is_absolute():
                pr = p.resolve()
                if pr == root_res or root_res not in pr.parents:
                    return
                if not pr.is_file():
                    return
                rel = pr.relative_to(root_res).as_posix()
            else:
                rel = _norm_rel(cand)
                if not rel or rel.startswith(".."):
                    return
                pr = (root_res / rel).resolve()
                if root_res not in pr.parents or not pr.is_file():
                    return
                rel = pr.relative_to(root_res).as_posix()
            if not rel.startswith(".ai/"):
                reported.add(rel)
        except Exception:
            pass

    for ln in clean.splitlines():
        s = ln.strip()
        if not s:
            continue
        # ESLint 独立文件路径行（绝对路径 /Users/.../foo.ts 或相对路径 src/foo.tsx）
        if root_str and s.startswith(root_str + "/"):
            # 去掉可能紧跟的 :line:col
            head_tok = re.split(r":\d+", s, maxsplit=1)[0]
            _try_add_path(head_tok)
            continue
        # 常见 linter 行首 `path/to/file.ext:12:5` 或 `path/to/file.ext(12,5)`
        m_rel = re.match(r"^([A-Za-z0-9_./-]+\.[A-Za-z0-9]{1,8})(?::\d+|\(\d+,\d+\))", s)
        if m_rel:
            _try_add_path(m_rel.group(1))

    if not reported:
        return False, []

    changed_set = {_norm_rel(rel) for _, rel in (changed or [])}
    allow_all = any(str(f).strip() in ("*", "**", "**/*") for f in (allowed_files or []))
    for rf in reported:
        if rf in changed_set:
            return False, sorted(reported)
        if not allow_all and allowed_files and is_allowed_file(rf, allowed_files):
            return False, sorted(reported)
    if allow_all:
        # 白名单为全仓（如 Quick 专职清理任务）：允许并要求修复存量报错，不跳过
        return False, sorted(reported)
    return True, sorted(reported)


def run_fast_static_precheck(root: Path, changed: list[tuple[str, str]]) -> tuple[bool, str]:
    """0-Token 极速静态预检（<0.2s）：在耗时的 verify_cmd 与付费 R/L2 审查之前，秒拦语法错、非法 JSON、残留临时文件与硬编码真实密钥。"""
    issues: list[str] = []
    node_bin = shutil.which("node")
    real_secret_re = re.compile(r"\b(sk-ant-[A-Za-z0-9_-]{20,}|sk-proj-[A-Za-z0-9_-]{20,}|sk-[A-Za-z0-9]{28,})\b")

    for xy, rel in changed:
        if xy.strip() == "D":
            continue
        p = root / rel
        if not p.is_file():
            continue
        low_name = p.name.lower()
        if ".tmp." in low_name or low_name.endswith(".tmp"):
            issues.append(f"- 残留临时文件：`{rel}`（请删除临时调试文件）")
            continue

        suf = p.suffix.lower()
        if suf == ".py":
            try:
                raw = p.read_text(encoding="utf-8", errors="replace")
                ast.parse(raw, filename=rel)
            except SyntaxError as exc:
                issues.append(f"- Python 语法错误：`{rel}` 第 {exc.lineno or '?'} 行：{exc.msg}")
        elif suf == ".json" and not rel.startswith(".ai/"):
            # TypeScript / ESLint / Babel / VS Code 配置文件属于允许注释与尾逗号的 JSONC，跳过严格 json.loads 避免误杀
            is_jsonc = (
                low_name.startswith(("tsconfig", "jsconfig"))
                or low_name in (".eslintrc.json", ".babelrc.json", "devcontainer.json")
                or "/.vscode/" in f"/{rel.replace(chr(92), '/')}"
            )
            if not is_jsonc:
                try:
                    json.loads(p.read_text(encoding="utf-8"))
                except Exception as exc:
                    issues.append(f"- JSON 格式错误：`{rel}`：{exc}")
        elif suf in (".js", ".mjs", ".cjs") and node_bin:
            try:
                res = subprocess.run([node_bin, "--check", str(p)], cwd=str(root), capture_output=True, text=True, timeout=8)
                if res.returncode != 0:
                    err_line = (res.stderr or res.stdout or "").strip().splitlines()[:4]
                    issues.append(f"- JS 语法错误：`{rel}`：{' | '.join(err_line)[:260]}")
            except Exception:
                pass

        # 非测试代码扫描硬编码真实 API Key（自动忽略测试文件与明显占位/fake/dummy/example）
        if not is_test_file(rel) and suf in (".py", ".js", ".ts", ".tsx", ".jsx", ".vue", ".mjs", ".html", ".json", ".yaml", ".yml", ".sh"):
            try:
                for lno, line in enumerate(p.read_text(encoding="utf-8", errors="replace").splitlines(), 1):
                    m = real_secret_re.search(line)
                    if not m:
                        continue
                    tok = m.group(1)
                    l_low = line.lower()
                    if any(k in l_low for k in ("example", "dummy", "fake", "mock", "placeholder", "xxxx", "your_", "test-key", "sk-test", "sk-mock")):
                        continue
                    if len(set(tok[3:])) <= 4:
                        continue
                    issues.append(f"- 疑似硬编码真实 API Key：`{rel}` 第 {lno} 行（请改用环境变量读取，严禁把真实密钥写入代码）")
                    break
            except Exception:
                pass

    if issues:
        return False, "0-Token 快速静态预检发现以下硬错误（请先修复）：\n" + "\n".join(issues[:8])
    return True, ""


def stage_and_commit(root: Path, changed: list[tuple[str, str]], message: str) -> bool:
    paths = [rel for _, rel in changed]
    if not paths:
        return False
    # 分批执行 git add -A（兼容大量新增/删除文件，避免超长命令行或删除文件漏暂存；遇锁冲突自动退避重试）
    for i in range(0, len(paths), 120):
        chunk = paths[i : i + 120]
        code, _, err = _git_write_with_lock_retry(["git", "add", "-A", "--", *chunk], cwd=root)
        if code != 0:
            raise RuntimeError(f"git add 失败：{err}")
    staged_code, _, _ = sh(["git", "--no-optional-locks", "diff", "--cached", "--quiet"], cwd=root)
    if staged_code == 0:
        return False
    code, out, err = _git_write_with_lock_retry(["git", "commit", "-m", message], cwd=root)
    if code != 0:
        raise RuntimeError(f"git commit 失败：{err or out}")
    return True


def extract_hard_rules(spec_text: str, max_chars: int = 1500, mode: str = "coding") -> str:
    """从 SPEC.md 中按角色场景精准提取高价值规范摘要，并按整行/整句边界截断（不再把句子腰斩成半截）。
    - mode="review" / "coding"：优先抽取「架构/模块/接口/规范/禁区/约定/校验/测试/命令」章节，避免把开篇产品简介灌给代码审计或纯逻辑任务；
    - mode="ui"：必保「视觉/设计/排版/Token」与「规范/禁区/校验」章节，确保前端任务不丢配色 Hex 与视觉约束；
    - 兜底：若蓝图不含标准二级标题，平滑回退到原文截取（绝不返回空串）。
    """
    if len(spec_text) <= max_chars:
        return spec_text
    lines = spec_text.splitlines()
    if mode == "ui":
        heading_keys = ("视觉", "设计", "排版", "Token", "规范", "禁区", "约定", "校验", "测试", "命令", "Design", "Rule", "Constraint", "Verify")
    else:
        heading_keys = ("架构", "模块", "接口", "规范", "禁区", "约定", "校验", "测试", "命令", "Rule", "Constraint", "Architecture", "Verify")

    keep: list[str] = []
    capturing = False
    for line in lines:
        if line.startswith("## ") or line.startswith("# "):
            capturing = any(k.lower() in line.lower() for k in heading_keys)
        if capturing:
            keep.append(line)
    summary = "\n".join(keep).strip()
    if not summary:
        summary = spec_text.strip()
    if len(summary) <= max_chars:
        return summary
    head = summary[:max_chars]
    min_keep = int(max_chars * 0.65)
    cut_nl = head.rfind("\n")
    if cut_nl >= min_keep:
        return head[:cut_nl].rstrip()
    for sep in ("。", "；", ";", "."):
        pos = head.rfind(sep)
        if pos >= min_keep:
            return head[: pos + 1].rstrip()
    return head.rstrip()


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
    """报错原文先剥离 ANSI 颜色码，未超长时直接全文内联（避免诱导 AI 白花步数去读 failures/*.log）；仅超长时才截断并附日志路径。"""
    clean_fb = strip_ansi(feedback or "")
    if len(clean_fb) <= max_chars:
        return clean_fb
    artifact = str(task.get("last_feedback_file") or "").strip()
    if artifact:
        candidate = (root / artifact).resolve()
        expected_parent = (task_folder(root, str(task.get("id") or "-")) / "failures").resolve()
        if candidate.parent == expected_parent and candidate.is_file():
            excerpt = trim_failure_log(clean_fb, "", max_chars)
            return (
                f"报错过长已截断（完整原文共 {len(clean_fb)} 字符，保存在 `{artifact}`，仅当下方摘要不足以定位时再读该文件；"
                "不得读取或修改 `.ai/` 中的其他文件）。\n"
                f"以下是首尾定位摘要：\n{excerpt}"
            )
    return trim_failure_log(clean_fb, "", max_chars)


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
    qa_history: list[dict[str, Any]],
    round_no: int,
    images: Optional[list[str]] = None,
) -> dict[str, Any]:
    """L1 单轮需求访谈：复述理解、提出带选项的关键问题（含 UI 呈现风格确认）、支持附带参考图片。"""
    repo_map = build_repo_map(root, cfg.get("ignore_dirs", []))
    memory = load_memory(root, max_chars=800)
    img_paths = resolve_attached_images(root, images)
    img_block = format_images_prompt_block(root, img_paths, purpose="reference")
    use_continue = round_no > 1 and Path(cfg["l1_cmd"][0]).name.lower() == "agy" and not img_paths
    cmd = _l1_continue_cmd(cfg["l1_cmd"]) if use_continue else cfg["l1_cmd"]

    if use_continue:
        last_reply = qa_history[-1]["user"] if qa_history else ""
        prompt = f"""用户的最新回复：
{last_reply}
{img_block}
请基于刚才的讨论继续判断是否已经足够清晰来起草完整的项目蓝图。
如果项目包含可视化界面且前面尚未确认「希望呈现什么样的 UI 风格/视觉布局」，请务必补问 1 个 UI 呈现风格问题（带 A/B/C 推荐选项及「直接贴参考截图」选项）。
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
用户想建造一个项目，但初始表达可能还不充分。你的首要任务是**先真正理解用户想做什么、主动启发他补充好点子、帮他明确方向、功能边界与界面呈现风格**，而不是急着盲猜写文档。

用户初始想法：{goal}
项目技术栈：{cfg.get("stacks", [])}
当前仓库文件树：
{repo_map}
{f"已有项目记忆：{memory}" if memory else ""}
{qa_text}{img_block}
请先做一轮高效的启发式沟通：
1. 用 2 句话复述你理解的「用户想造什么、解决什么痛点」（若用户附带了参考图片/设计稿，请先直接看图并在理解中体现图片风格与关键页面元素）；
2. 提出本轮最影响方向的 2~3 个关键问题，**每个问题给出 A/B/C 选项（并标出推荐项）**，方便用户快速选择；
   - **视觉呈现必问**：只要项目包含用户界面（Web / 桌面端 / 弹窗工具 / App / 仪表盘）且用户尚未指定视觉风格，**必须包含 1 个专门询问「你希望界面呈现什么样的视觉风格与排版气质？」的问题**，选项示例：`A. 🍎 macOS 极简原生（克制留白、柔和卡片与清晰层级，推荐）`、`B. 🖤 Linear 暗黑极客（深色磨砂与微光细边框）`、`C. ☀️ 温润纸感轻盈（暖白底色与柔和配色）`、`D. 🖼 我直接贴参考截图（按图设计）`；
3. **主动给用户 2~3 个产品建议或加分点子**（包括建议做什么亮点、以及建议一期先砍掉什么）；
4. 如果需求与 UI 风格都已经非常具体明确，可直接设 `ready_to_draft: true`。

只输出一个合法 JSON 对象：
{{"understanding":"2句话复述目前理解","ready_to_draft":false,"questions":[{{"q":"问题","options":["A. 选项1（推荐）","B. 选项2","C. 选项3"]}}],"suggestions":["主动建议1","主动建议2"],"north_star_notes":["已确认的核心原则"]}}"""

    code, out, err = run_cli(cmd, prompt, cwd=root, role="L1-discover", detail=f"第 {round_no} 轮需求对齐与产品建议", images=img_paths or None)
    if code != 0 or not out:
        sys.exit(f"[L1] 需求访谈调用失败：\n{err or out}")
    return extract_json(out, expect="dict")


def l1_refine_chat_turn(
    root: Path,
    cfg: dict[str, Any],
    message: str,
    chat_history: Optional[list[dict[str, Any]]] = None,
    images: Optional[list[str]] = None,
) -> dict[str, Any]:
    """L1 蓝图修订共创咨询：支持附带参考图/界面截图，先给出评估、产品建议与「拟改动清单预览」，用户确认后再落盘。"""
    paths = ai_paths(root)
    if not paths["spec"].exists():
        raise ValueError("当前项目尚无项目蓝图，请先和 L1 共创生成首版蓝图")
    cur_spec = paths["spec"].read_text(encoding="utf-8")
    cur_sum = load_blueprint_summary(root)
    sum_preview = json.dumps(cur_sum, ensure_ascii=False, indent=2)[:2500] if cur_sum else ""
    img_paths = resolve_attached_images(root, images)
    img_block = format_images_prompt_block(root, img_paths, purpose="reference")

    hist_lines: list[str] = []
    for h in (chat_history or [])[-8:]:
        role_lbl = "用户" if str(h.get("role")) == "user" else "L1"
        txt = str(h.get("text") or "").strip()[:500]
        if txt:
            hist_lines.append(f"- {role_lbl}：{txt}")
    hist_block = ("\n[本轮修订历史对话]\n" + "\n".join(hist_lines) + "\n") if hist_lines else ""

    prompt = f"""你是项目总管兼产品合伙人（L1 蓝图修订共创模式）。
用户正在基于**现有项目蓝图**提出修改或新增想法。请你先和用户对齐清楚，**给出你的专业评估、产品建议与具体的「拟改动清单」**（目前只是讨论与提案，尚未落盘），让用户一眼看懂你准备改什么，确认后再一键应用。

[现有产品导图摘要]
{sum_preview or "（见下方蓝图原文）"}

[现有蓝图原文节选]
{cur_spec[:10000]}
{hist_block}
[用户的最新想法]
{message}
{img_block}
要求：
1. 全部用直白好懂的产品人话表达，避免技术黑话；若用户附带了图片/截图，请先看图并把图片里的视觉风格、布局或问题提炼到方案与 `revision_brief` 里；
2. `proposed_changes` 列出具体的拟改动卡片（每条标明 `action`: `"add"` / `"modify"` / `"remove"`、`target`: 涉及模块名、`detail`: 一句人话说明）；若用户只是咨询/还没确定改动，可留空数组 `[]`；
3. `suggestions` 主动给 1~3 条有价值的产品建议或取舍提醒（例如某功能可以做得更顺手，或某需求会增加复杂度建议怎么简化）；
4. `questions` 仅在确实有关键分歧影响改法时提 1~2 个带 A/B 选项的问题，否则留空数组 `[]`；
5. `revision_brief` 汇总本轮已讨论清楚的完整修订说明（供用户点击「确认应用修订」时直接执行）。

只输出一个合法 JSON 对象：
{{"understanding":"1~2句话复述理解","analysis":"对照现有蓝图的简明评估与影响范围","proposed_changes":[{{"action":"add","target":"模块名","detail":"一句人话说明具体改什么"}}],"suggestions":["主动建议1"],"questions":[{{"q":"可选追问","options":["A. 推荐方案","B. 备选方案"]}}],"ready_to_apply":true,"revision_brief":"清晰完整的蓝图修订执行说明"}}"""

    code, out, err, _ = run_l1_plan_cli(
        cfg, prompt, cwd=root, role="L1-spec-chat", detail="L1 正在分析蓝图修订方案与产品建议", expect_json="dict", images=img_paths or None,
    )
    if code != 0 or not out:
        raise RuntimeError(f"[L1] 蓝图修订对话失败：{err or out}")
    res = extract_json(out, expect="dict")
    changes = [
        {
            "action": str(c.get("action") or "modify").lower(),
            "target": str(c.get("target") or "").strip(),
            "detail": str(c.get("detail") or "").strip(),
        }
        for c in (res.get("proposed_changes") or [])
        if isinstance(c, dict) and (c.get("target") or c.get("detail"))
    ]
    return {
        "understanding": str(res.get("understanding") or "").strip(),
        "analysis": str(res.get("analysis") or "").strip(),
        "proposed_changes": changes,
        "suggestions": [str(x).strip() for x in (res.get("suggestions") or []) if str(x).strip()][:4],
        "questions": res.get("questions") if isinstance(res.get("questions"), list) else [],
        "ready_to_apply": bool(res.get("ready_to_apply", bool(changes))),
        "revision_brief": str(res.get("revision_brief") or message).strip(),
    }


def l1_task_chat_turn(
    root: Path,
    cfg: dict[str, Any],
    message: str,
    chat_history: Optional[list[dict[str, Any]]] = None,
    images: Optional[list[str]] = None,
) -> dict[str, Any]:
    """L1 任务规划顾问对话：结合项目蓝图、当前任务进度与可选附带图片，给出调整提案，用户点击「确认应用」才改动 tasks.json。"""
    paths = ai_paths(root)
    spec_text = paths["spec"].read_text(encoding="utf-8") if paths["spec"].exists() else ""
    cur_sum = load_blueprint_summary(root)
    img_paths = resolve_attached_images(root, images)
    img_block = format_images_prompt_block(root, img_paths, purpose="reference")
    tasks_raw: list[dict[str, Any]] = []
    if paths["tasks"].exists():
        try:
            tasks_raw = json.loads(paths["tasks"].read_text(encoding="utf-8"))
        except Exception:
            tasks_raw = []

    done_tasks = [t for t in tasks_raw if t.get("status") == "done"]
    pending_tasks = [t for t in tasks_raw if t.get("status") != "done"]

    done_lines = [
        f"- [{t.get('id')}] (已完成·锁定) {t.get('title', '')} | files={t.get('files', [])[:3]}"
        for t in done_tasks
    ]
    pending_lines = [
        f"- [{t.get('id')}] ({t.get('status', 'todo')}, 重试{t.get('retries', 0)}次) {t.get('title', '')} | files={t.get('files', [])[:4]} | 验收={str(t.get('criteria', ''))[:100]}"
        for t in pending_tasks
    ]

    sum_ref = json.dumps(cur_sum, ensure_ascii=False)[:2200] if cur_sum else spec_text[:3500]
    hist_lines: list[str] = []
    for h in (chat_history or [])[-8:]:
        role_lbl = "用户" if str(h.get("role")) == "user" else "L1"
        txt = str(h.get("text") or "").strip()[:500]
        if txt:
            hist_lines.append(f"- {role_lbl}：{txt}")
    hist_block = ("\n[最近对话记录]\n" + "\n".join(hist_lines) + "\n") if hist_lines else ""
    code_health = audit_project_code_health(root, cfg)
    health_block = f"\n[⚠️ 0-Token 真实代码健康体检（基于当前磁盘真实源码扫描，非任务标题）]\n{code_health}\n" if code_health else ""

    prompt = f"""你是项目总管兼研发规划师（L1 任务规划顾问）。
用户正在和你在对话栏里讨论「当前任务进度与任务清单调整」。
请注意：**当前仅是讨论和给出方案，严禁假设已经修改了任务表**；请你根据当前真实进度与真实代码体检结果给出清晰分析与具体调整提案，用户满意后会点击「✅ 确认应用到任务看板」由系统落盘。

[产品蓝图核心摘要]
{sum_ref or "（当前尚无蓝图）"}

[已完成任务（共 {len(done_tasks)} 个，代码级锁定不可删改）]
{chr(10).join(done_lines) if done_lines else "（暂无已完成任务）"}

[当前未完成任务（共 {len(pending_tasks)} 个）]
{chr(10).join(pending_lines) if pending_lines else "（暂无待办任务）"}
{health_block}{hist_block}
[用户的最新消息]
{message}
{img_block}
要求：
1. 用简洁、有条理的人话先回答用户问题（若用户附带了截图/界面图，先直接看图把视觉问题或需求点说清并写进 `plan_instruction`）；
   - **严禁只凭已完成任务标题宣称“已完整覆盖无遗漏”**：如果上方「真实代码健康体检」报出了真实代码断链（例如 TSX 存在大量未定义 CSS 类名导致按钮隐身或排版崩坏），必须在回复中明确指出这些真实缺陷，并给出针对性修复建议或新增修复任务（或建议用户点击「🎨 UI 体检与精修」一键修复）；
2. **最小必要原则**：若无真实代码断链且现有任务已完备，不要无故编造凑数任务，把 `proposed_actions` 设为 `[]` 且 `can_apply` 设为 `false`；
3. 若建议调整任务看板，在 `proposed_actions` 里逐条列出具体建议（`action`: `"add"` / `"update"` / `"delete"` / `"split"`、`task_id`: 已有任务 ID 或 `"NEW"`、`title`: 简明标题、`reason`: 一句话说明原因）；绝不把已完成任务放进 `delete` 或 `update`；
4. `suggestions` 可给 1~3 条后续推进建议；`questions` 仅在有关键抉择时给 1~2 个带 A/B 选项的问题，否则 `[]`；
5. `plan_instruction`：如果 `can_apply` 为 true，写一段精确清晰的规划执行指令（列清要删除哪些 ID、修改/拆分哪些 ID、新增哪些功能，若含视觉修改请写明具体布局与样式要求），供用户点击「确认应用」时直接交给 L1 规划引擎落盘。

只输出一个合法 JSON 对象：
{{"reply":"清晰人话回复与进度点评","proposed_actions":[{{"action":"update","task_id":"T5","title":"任务标题","reason":"调整理由"}}],"suggestions":["推进建议1"],"questions":[{{"q":"可选问题","options":["A. 推荐","B. 备选"]}}],"can_apply":true,"plan_instruction":"精确的任务增/删/改执行指令"}}"""

    code, out, err, _ = run_l1_plan_cli(
        cfg, prompt, cwd=root, role="L1-plan-chat", detail="L1 正在分析任务进度并制定调整建议", expect_json="dict", images=img_paths or None,
    )
    if code != 0 or not out:
        raise RuntimeError(f"[L1] 任务规划对话失败：{err or out}")
    res = extract_json(out, expect="dict")
    actions = [
        {
            "action": str(a.get("action") or "update").lower(),
            "task_id": str(a.get("task_id") or "").strip(),
            "title": str(a.get("title") or "").strip(),
            "reason": str(a.get("reason") or "").strip(),
        }
        for a in (res.get("proposed_actions") or [])
        if isinstance(a, dict) and (a.get("title") or a.get("task_id") or a.get("reason"))
    ]
    return {
        "reply": str(res.get("reply") or "").strip(),
        "proposed_actions": actions,
        "suggestions": [str(x).strip() for x in (res.get("suggestions") or []) if str(x).strip()][:4],
        "questions": res.get("questions") if isinstance(res.get("questions"), list) else [],
        "can_apply": bool(res.get("can_apply", bool(actions))),
        "plan_instruction": str(res.get("plan_instruction") or message).strip(),
    }


BLUEPRINT_SUMMARY_START = "<!-- BLUEPRINT_SUMMARY_JSON_START -->"
BLUEPRINT_SUMMARY_END = "<!-- BLUEPRINT_SUMMARY_JSON_END -->"

_BLUEPRINT_SUMMARY_PROMPT_TAIL = f"""

最后，在整份蓝图末尾另起一段，按下方定界符附上一份**专门给人（非技术产品视角）3 秒看懂的极简产品摘要 JSON**（严禁出现文件路径、代码变量名、API 路径或数据库表名，全部用直白好懂的人话）：
{BLUEPRINT_SUMMARY_START}
{{"name":"简短产品名(4~14字)","tagline":"一句话说清这是干什么的(≤28字)","problem":"解决什么核心痛点(≤45字)","audience":"面向谁使用(≤24字)","features":[{{"icon":"单个emoji","title":"核心大功能(4~10字)","desc":"一句话人话说明(≤22字)","items":[{{"title":"子功能名(3~10字)","desc":"一句话说明(≤20字)"}}]}}],"user_flow":["第1步操作(≤12字)","第2步","第3步","第4步"],"non_goals":["本期明确不做什么(≤16字)"]}}
{BLUEPRINT_SUMMARY_END}"""

_SUMMARY_DEFAULT_ICONS = ["✨", "🧩", "⚡", "🎨", "🔊", "📊", "🛡️", "🚀"]


def _clean_human_text(text: str, max_len: int = 80) -> str:
    s = re.sub(r"`([^`]+)`", r"\1", str(text or ""))
    s = re.sub(r"\*\*([^*]+)\*\*", r"\1", s)
    s = re.sub(r"\[([^\]]+)\]\([^)]+\)", r"\1", s)
    s = re.sub(r"\s+", " ", s).strip(" -*•·：:;；。")
    return s[:max_len]


def normalize_blueprint_summary(raw: Any, fallback_name: str = "", source: str = "l1") -> dict[str, Any]:
    data = raw if isinstance(raw, dict) else {}
    name = _clean_human_text(data.get("name") or fallback_name or "项目产品蓝图", 40)
    tagline = _clean_human_text(data.get("tagline") or "", 80)
    problem = _clean_human_text(data.get("problem") or "", 120)
    audience = _clean_human_text(data.get("audience") or "", 60)

    raw_feats = data.get("features") if isinstance(data.get("features"), list) else []
    features: list[dict[str, Any]] = []
    for idx, f in enumerate(raw_feats[:8]):
        if not isinstance(f, dict):
            continue
        ftitle = _clean_human_text(f.get("title") or "", 32)
        if not ftitle:
            continue
        fdesc = _clean_human_text(f.get("desc") or "", 64)
        icon = str(f.get("icon") or "").strip()[:4] or _SUMMARY_DEFAULT_ICONS[idx % len(_SUMMARY_DEFAULT_ICONS)]
        raw_items = f.get("items") if isinstance(f.get("items"), list) else []
        items: list[dict[str, str]] = []
        for it in raw_items[:8]:
            if isinstance(it, str):
                t_clean = _clean_human_text(it, 36)
                if t_clean:
                    items.append({"title": t_clean, "desc": ""})
            elif isinstance(it, dict):
                it_title = _clean_human_text(it.get("title") or "", 36)
                it_desc = _clean_human_text(it.get("desc") or "", 56)
                if it_title:
                    items.append({"title": it_title, "desc": it_desc})
        features.append({
            "id": str(f.get("id") or f"f{idx + 1}"),
            "icon": icon,
            "title": ftitle,
            "desc": fdesc,
            "items": items,
        })

    raw_flow = data.get("user_flow") if isinstance(data.get("user_flow"), list) else []
    user_flow = [_clean_human_text(x, 36) for x in raw_flow if _clean_human_text(x, 36)][:6]

    raw_ng = data.get("non_goals") if isinstance(data.get("non_goals"), list) else []
    non_goals = [_clean_human_text(x, 48) for x in raw_ng if _clean_human_text(x, 48)][:6]

    return {
        "name": name,
        "tagline": tagline,
        "problem": problem,
        "audience": audience,
        "features": features,
        "user_flow": user_flow,
        "non_goals": non_goals,
        "source": str(data.get("source") or source),
    }


def extract_blueprint_summary_from_spec(spec_text: str, fallback_name: str = "") -> dict[str, Any]:
    """零 Token 兜底：从已有 .ai/SPEC.md 中自动过滤技术章节（架构/规范/测试命令），提炼给人看的极简产品摘要。"""
    text = (spec_text or "").replace("\r\n", "\n")
    if not text.strip():
        return normalize_blueprint_summary({}, fallback_name=fallback_name, source="auto_extracted")

    lines = text.splitlines()
    doc_title = ""
    sections: list[tuple[str, list[str]]] = []
    cur_title = ""
    cur_lines: list[str] = []
    in_code = False
    for ln in lines:
        s = ln.strip()
        if s.startswith("```"):
            in_code = not in_code
            continue
        if in_code:
            continue
        if not doc_title and re.match(r"^#\s+", s):
            doc_title = _clean_human_text(re.sub(r"^#\s+", "", s), 40)
            continue
        if re.match(r"^##\s+", s):
            if cur_title or cur_lines:
                sections.append((cur_title, cur_lines))
            cur_title = re.sub(r"^##\s+", "", s).strip()
            cur_lines = []
        else:
            cur_lines.append(ln)
    if cur_title or cur_lines:
        sections.append((cur_title, cur_lines))

    # 跳过纯技术工程章节（架构/目录/编码规范/禁区/测试校验命令）
    tech_kw = ("架构", "模块划分", "目录", "编码规范", "边界禁区", "校验", "测试命令", "architecture", "coding", "verify", "test command")
    pos_lines: list[str] = []
    feat_lines: list[str] = []
    flow_candidates: list[str] = []
    non_goals: list[str] = []

    for idx, (stitle, slines) in enumerate(sections):
        tl = stitle.lower()
        if any(k in tl for k in tech_kw):
            continue
        if not stitle or idx == 0 or any(k in tl for k in ("定位", "方向", "目标", "概览", "背景", "痛点", "vision", "overview")):
            pos_lines.extend(slines)
        elif any(k in tl for k in ("功能", "特性", "体验", "流程", "feature", "capability", "journey")):
            feat_lines.extend(slines)
        else:
            feat_lines.extend(slines)

    tagline = ""
    problem = ""
    audience = ""
    in_non_goals = False
    for ln in pos_lines:
        s = ln.strip()
        if not s:
            continue
        if re.match(r"^###\s+", s):
            in_non_goals = any(k in s.lower() for k in ("不做", "non-goal", "排除", "边界"))
            continue
        clean = _clean_human_text(re.sub(r"^[-*•\d.]+\s*", "", s), 110)
        if not clean:
            continue
        if in_non_goals or any(k in s for k in ("不做", "Non-Goal", "暂不", "排除")):
            item = re.sub(r"^(?:明确)?不做(?:什么)?[（(]?[^）)]*[）)]?[:：]?\s*", "", clean)
            if item and len(non_goals) < 5:
                non_goals.append(item[:44])
            continue
        if not problem and any(k in s for k in ("痛点", "解决", "问题", "现状")):
            problem = re.sub(r"^(?:解决(?:的)?(?:核心)?痛点|痛点|问题)[:：]?\s*", "", clean)[:90]
        elif not audience and any(k in s for k in ("面向", "用户", "人群", "给谁", "对象")):
            audience = re.sub(r"^(?:面向(?:人群|用户)?|目标用户|适用对象)[:：]?\s*", "", clean)[:52]
        elif not tagline:
            tagline = re.sub(r"^(?:项目定位|产品定位|定位|一句话定位|核心目标)[:：]?\s*", "", clean)[:64]

    if not tagline and problem:
        tagline = problem[:44]
    if not problem and tagline:
        problem = tagline

    # 从功能章节按 ### 子标题或顶级列表项抽取功能树
    features: list[dict[str, Any]] = []
    cur_feat: Optional[dict[str, Any]] = None
    in_flow_sub = False
    for ln in feat_lines:
        s = ln.strip()
        if not s:
            continue
        if re.match(r"^###\s+", s):
            sub_t = _clean_human_text(re.sub(r"^###\s+", "", s), 34)
            sub_t = re.sub(r"^[\d.、]+\s*", "", sub_t)
            if any(k in sub_t.lower() for k in ("流程", "路径", "步骤", "数据流", "journey", "flow")):
                in_flow_sub = True
                cur_feat = None
                continue
            in_flow_sub = False
            if sub_t and len(features) < 6:
                cur_feat = {
                    "id": f"f{len(features) + 1}",
                    "icon": _SUMMARY_DEFAULT_ICONS[len(features) % len(_SUMMARY_DEFAULT_ICONS)],
                    "title": sub_t,
                    "desc": "",
                    "items": [],
                }
                features.append(cur_feat)
            continue

        if in_flow_sub:
            if "→" in s or "->" in s:
                parts = [p.strip() for p in re.split(r"→|->", _clean_human_text(s, 200)) if p.strip()]
                if 2 <= len(parts) <= 6:
                    flow_candidates = [p[:24] for p in parts]
            elif re.match(r"^([-*]|\d+\.)\s+", s) and len(flow_candidates) < 5:
                step_txt = _clean_human_text(re.sub(r"^([-*]|\d+\.)\s+", "", s), 28)
                if step_txt:
                    flow_candidates.append(step_txt.split("：")[0].split(":")[0][:22])
            continue

        if re.match(r"^([-*]|\d+\.)\s+", s):
            body = _clean_human_text(re.sub(r"^([-*]|\d+\.)\s+", "", s), 90)
            if not body:
                continue
            # 拆出「标题：说明」
            parts = re.split(r"[:：—–]", body, maxsplit=1)
            it_title = parts[0].strip()[:26]
            it_desc = parts[1].strip()[:48] if len(parts) > 1 else ""
            if cur_feat is not None:
                if len(cur_feat["items"]) < 6:
                    cur_feat["items"].append({"title": it_title, "desc": it_desc})
            elif len(features) < 6:
                features.append({
                    "id": f"f{len(features) + 1}",
                    "icon": _SUMMARY_DEFAULT_ICONS[len(features) % len(_SUMMARY_DEFAULT_ICONS)],
                    "title": it_title,
                    "desc": it_desc,
                    "items": [],
                })
        elif cur_feat is not None and not cur_feat["desc"]:
            cur_feat["desc"] = _clean_human_text(s, 54)

    # 若未显式抽到流程，从文本里找 `A → B → C`
    if not flow_candidates:
        for ln in lines:
            if "→" in ln and not ln.strip().startswith("#"):
                parts = [p.strip() for p in re.split(r"→", _clean_human_text(ln, 200)) if p.strip()]
                if 3 <= len(parts) <= 6:
                    flow_candidates = [p[:22] for p in parts]
                    break

    return normalize_blueprint_summary(
        {
            "name": doc_title or fallback_name or "项目产品蓝图",
            "tagline": tagline or "面向真实用户价值的产品蓝图",
            "problem": problem,
            "audience": audience,
            "features": features,
            "user_flow": flow_candidates[:5],
            "non_goals": non_goals,
        },
        fallback_name=fallback_name,
        source="auto_extracted",
    )


def _split_spec_and_summary(raw_text: str, fallback_name: str = "") -> tuple[str, Optional[dict[str, Any]]]:
    """从 L1 一次双轨输出中无损分离纯 Markdown 蓝图（.ai/SPEC.md）与人话摘要 JSON。"""
    text = (raw_text or "").strip()
    m = re.search(
        re.escape(BLUEPRINT_SUMMARY_START) + r"([\s\S]*?)" + re.escape(BLUEPRINT_SUMMARY_END),
        text,
    )
    if not m:
        return text + "\n", None
    clean_spec = (text[: m.start()].rstrip() + "\n" + text[m.end() :].lstrip()).strip() + "\n"
    raw_json_block = m.group(1).strip()
    try:
        parsed = extract_json(raw_json_block, expect="dict")
        return clean_spec, normalize_blueprint_summary(parsed, fallback_name=fallback_name, source="l1")
    except Exception:
        return clean_spec, None


def save_blueprint_summary(root: Path, summary: dict[str, Any]) -> dict[str, Any]:
    norm = normalize_blueprint_summary(summary, fallback_name=root.name, source=str(summary.get("source") or "l1"))
    p = ai_paths(root)["blueprint_summary"]
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(norm, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return norm


def load_blueprint_summary(root: Path) -> dict[str, Any]:
    paths = ai_paths(root)
    spec_path = paths["spec"]
    sum_path = paths["blueprint_summary"]
    if sum_path.exists():
        try:
            data = json.loads(sum_path.read_text(encoding="utf-8"))
            if isinstance(data, dict) and (data.get("name") or data.get("features")):
                return normalize_blueprint_summary(data, fallback_name=root.name, source=str(data.get("source") or "l1"))
        except Exception:
            pass
    if spec_path.exists():
        spec_text = spec_path.read_text(encoding="utf-8")
        return extract_blueprint_summary_from_spec(spec_text, fallback_name=root.name)
    return normalize_blueprint_summary({}, fallback_name=root.name, source="empty")


def compute_summary_diff(old_sum: dict[str, Any], new_sum: dict[str, Any]) -> dict[str, Any]:
    """计算两版人话产品摘要之间的功能级变化（新增/调整/移除），用于人类一眼看懂蓝图改了什么。"""
    o = normalize_blueprint_summary(old_sum)
    n = normalize_blueprint_summary(new_sum)

    pos_labels = [("name", "产品名称"), ("tagline", "核心定位"), ("problem", "解决痛点"), ("audience", "目标用户")]
    positioning_changes: list[dict[str, str]] = []
    for k, lbl in pos_labels:
        ov, nv = (o.get(k) or "").strip(), (n.get(k) or "").strip()
        if ov != nv and (ov or nv):
            positioning_changes.append({"field": k, "label": lbl, "before": ov, "after": nv})

    old_fmap = {f["title"]: f for f in o.get("features", []) if f.get("title")}
    new_fmap = {f["title"]: f for f in n.get("features", []) if f.get("title")}

    added_features: list[dict[str, Any]] = []
    removed_features: list[dict[str, Any]] = []
    modified_features: list[dict[str, Any]] = []

    for title, nf in new_fmap.items():
        if title not in old_fmap:
            added_features.append({
                "icon": nf.get("icon", "✨"),
                "title": title,
                "desc": nf.get("desc", ""),
                "items": [it["title"] for it in nf.get("items", [])],
            })
        else:
            of = old_fmap[title]
            old_it = {it["title"]: it.get("desc", "") for it in of.get("items", [])}
            new_it = {it["title"]: it.get("desc", "") for it in nf.get("items", [])}
            add_items = [t for t in new_it if t not in old_it]
            del_items = [t for t in old_it if t not in new_it]
            mod_items = [t for t in new_it if t in old_it and new_it[t] != old_it[t]]
            desc_changed = (of.get("desc", "") != nf.get("desc", ""))
            if add_items or del_items or mod_items or desc_changed:
                modified_features.append({
                    "icon": nf.get("icon", "🧩"),
                    "title": title,
                    "desc_before": of.get("desc", "") if desc_changed else "",
                    "desc_after": nf.get("desc", "") if desc_changed else "",
                    "added_items": add_items,
                    "removed_items": del_items,
                    "modified_items": mod_items,
                })

    for title, of in old_fmap.items():
        if title not in new_fmap:
            removed_features.append({
                "icon": of.get("icon", "🗑️"),
                "title": title,
                "desc": of.get("desc", ""),
            })

    flow_changed = o.get("user_flow", []) != n.get("user_flow", [])
    old_ng, new_ng = set(o.get("non_goals", [])), set(n.get("non_goals", []))
    added_ng = [x for x in n.get("non_goals", []) if x not in old_ng]
    removed_ng = [x for x in o.get("non_goals", []) if x not in new_ng]

    has_changes = bool(
        positioning_changes or added_features or removed_features or modified_features or flow_changed or added_ng or removed_ng
    )
    return {
        "has_changes": has_changes,
        "positioning_changes": positioning_changes,
        "added_features": added_features,
        "removed_features": removed_features,
        "modified_features": modified_features,
        "flow_changed": flow_changed,
        "flow_before": o.get("user_flow", []) if flow_changed else [],
        "flow_after": n.get("user_flow", []) if flow_changed else [],
        "added_non_goals": added_ng,
        "removed_non_goals": removed_ng,
    }


def l1_distill_blueprint_summary(root: Path, cfg: dict[str, Any]) -> dict[str, Any]:
    """针对已有 .ai/SPEC.md 的老项目，让 L1 一键提炼出极简人话产品摘要（.ai/blueprint_summary.json），不改动 SPEC.md。"""
    spec_path = ai_paths(root)["spec"]
    if not spec_path.exists():
        raise ValueError("当前项目尚无 .ai/SPEC.md，请先生成项目蓝图")
    spec_text = spec_path.read_text(encoding="utf-8")
    prompt = f"""你是产品设计师（L1）。请把下方技术项目蓝图提炼成一份**专门给非技术用户 3 秒看懂的极简产品摘要 JSON**。
严格要求：
1. **彻底去掉技术术语**（严禁出现文件路径、函数名、API 路径、测试命令、代码规范）；
2. 语言像顶级消费产品官网一样简练好懂（每条描述 ≤ 22 字）；
3. `features` 提炼为 3~6 个核心大功能模块，每个模块下 2~5 个直观子功能；
4. 只输出一个合法 JSON 对象，不要任何多余解释：
{{"name":"产品名(4~14字)","tagline":"一句话说清这是干什么的(≤28字)","problem":"解决什么核心痛点(≤45字)","audience":"给谁用(≤24字)","features":[{{"icon":"单个emoji","title":"核心大功能(4~10字)","desc":"一句话人话说明(≤22字)","items":[{{"title":"子功能名(3~10字)","desc":"一句话说明(≤20字)"}}]}}],"user_flow":["步骤1","步骤2","步骤3","步骤4"],"non_goals":["本期不做(≤16字)"]}}

原始蓝图：
{spec_text[:6000]}"""
    code, out, err = run_cli(cfg["l1_cmd"], prompt, cwd=root, role="L1-summary", detail="正在将蓝图提炼为极简人话导图")
    if code != 0 or not out:
        raise RuntimeError(f"提炼人话导图失败：{err or out}")
    parsed = extract_json(out, expect="dict")
    return save_blueprint_summary(root, {**parsed, "source": "l1"})


def l1_generate_blueprint(
    root: Path,
    cfg: dict[str, Any],
    goal: str,
    qa_history: Optional[list[dict[str, Any]]] = None,
    images: Optional[list[str]] = None,
) -> str:
    """生成完整 .ai/SPEC.md 项目蓝图（含视觉设计系统与首屏排版规范），并同步产出极简人话 .ai/blueprint_summary.json。"""
    repo_map = build_repo_map(root, cfg.get("ignore_dirs", []))
    playbooks = load_playbooks(cfg.get("stacks", []))
    memory = load_memory(root, max_chars=1000)
    memory_block = f"历史经验与避坑：\n{memory}\n" if memory else ""
    all_imgs: list[str] = list(images or [])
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
            for hi in (h.get("images") or []):
                if hi and hi not in all_imgs:
                    all_imgs.append(str(hi))
        qa_block = "已与用户多轮对齐的产品共识（必须严格落实）：\n" + "\n".join(lines) + "\n\n"
    img_paths = resolve_attached_images(root, all_imgs)
    img_block = format_images_prompt_block(root, img_paths, purpose="reference")

    prompt = f"""你是项目总管兼产品总设计师（L1 决策层）。
你的核心使命不是只写技术文档，而是**带领下面的小 AI 团队做出一个真正能让人使用、并且既好用又好看的项目**。
项目需求/目标：{goal}

{qa_block}项目技术栈：{cfg.get("stacks", [])}
默认测试命令参考：{cfg.get("verify_cmd") or "由你根据项目确定"}
默认静态检查参考：{cfg.get("lint_cmd") or "无"}

当前仓库文件树（本地脚本生成，无需重复遍历）：
{repo_map}

{memory_block}{playbooks}{img_block}

请输出一份清晰、可执行、面向真实用户价值的项目设计蓝图（1600~2600 字），必须包含以下六个二级标题：
## 1. 项目定位、方向与目标
- 解决什么真实痛点、面向谁使用、什么场景下会觉得「真好用」
- 明确产品演进方向、本阶段核心目标，以及明确不做什么（Non-Goals）
## 2. 核心功能清单与用户体验流程
- 按优先级列出具体要实现的功能模块（每个功能写清用户操作/输入、系统输出、异常提示与好用标准）
- 描述端到端的用户使用路径或核心数据流
## 3. 视觉设计系统与首屏排版规范
- （若为纯命令行/后端无界面项目可写“无前端界面，省略视觉规范”）
- 明确整体视觉风格（落实用户选择的风格或参考图气质）、具体配色 Token（画布底色、卡片表面色、主强调色、文字主/次色、边框色 Hex 值）、字体层级与数字对齐（`tabular-nums`）以及推荐矢量图标库（如 `lucide-react` / 内联 SVG）
- 明确首屏排版重心（≥60% 空间留给核心内容/状态，新建/筛选表单单行紧凑或可折叠，严禁表单霸占半屏）
- 写死防丑铁律：指标分块带间距严禁文字黏连、输入框与主按钮单行内联、选项胶囊禁止孤立折行、滚动条贴容器边缘且细腻弱化
## 4. 核心架构与模块划分
- 关键目录/文件职责（含全局视觉 Design Tokens 样式文件位置）、核心接口与数据结构
## 5. 编码规范与边界禁区
- 必须包含：严禁修改 .ai/ 目录、严禁删改已有测试凑通过、严禁静默降级或敷衍实现
## 6. 统一校验与测试命令{_BLUEPRINT_SUMMARY_PROMPT_TAIL}"""

    code, out, err = run_cli(cfg["l1_cmd"], prompt, cwd=root, role="L1-spec", detail="正在起草完整项目蓝图、视觉规范与人话导图", images=img_paths or None)
    if code != 0 or not out:
        sys.exit(f"[L1] 生成设计蓝图失败：\n{err or out}")
    clean_spec, summary = _split_spec_and_summary(out, fallback_name=root.name)
    if summary:
        save_blueprint_summary(root, summary)
    else:
        save_blueprint_summary(root, extract_blueprint_summary_from_spec(clean_spec, fallback_name=root.name))
    return clean_spec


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


def save_spec_snapshot(
    root: Path,
    old_spec: str,
    new_spec: str,
    note: str = "",
    old_summary: Optional[dict[str, Any]] = None,
    new_summary: Optional[dict[str, Any]] = None,
) -> dict[str, Any]:
    """在蓝图发生修订/保存时记录版本快照到 .ai/spec_history/（含人话摘要快照，最多保留 25 版），返回本次变更摘要。"""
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
        v1_sum = old_summary or extract_blueprint_summary_from_spec(old_spec, fallback_name=root.name)
        (hist_dir / f"{v1_id}.summary.json").write_text(json.dumps(v1_sum, ensure_ascii=False, indent=2), encoding="utf-8")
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
    cur_sum = new_summary or load_blueprint_summary(root)
    (hist_dir / f"{vid}.summary.json").write_text(json.dumps(cur_sum, ensure_ascii=False, indent=2), encoding="utf-8")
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
            (hist_dir / f"{dropped.get('id')}.summary.json").unlink(missing_ok=True)
        versions = versions[-25:]
    idx_file.write_text(json.dumps(versions, ensure_ascii=False, indent=2), encoding="utf-8")
    return diff_info


def get_spec_history_and_diff(root: Path, base_ver: Optional[str] = None) -> dict[str, Any]:
    """读取蓝图版本列表及「当前蓝图 vs 指定历史版本（默认上一版）」的人话功能级 Diff + 行级 Diff。"""
    spec_path = ai_paths(root)["spec"]
    cur_spec = spec_path.read_text(encoding="utf-8") if spec_path.exists() else ""
    cur_summary = load_blueprint_summary(root) if cur_spec.strip() else normalize_blueprint_summary({}, fallback_name=root.name)
    empty_sum_diff = compute_summary_diff(cur_summary, cur_summary)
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
            "summary_diff": empty_sum_diff,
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
        bsf = hist_dir / f"{chosen_base['id']}.summary.json"
        if bsf.exists():
            try:
                base_sum = json.loads(bsf.read_text(encoding="utf-8"))
            except Exception:
                base_sum = extract_blueprint_summary_from_spec(base_text, fallback_name=root.name)
        else:
            base_sum = extract_blueprint_summary_from_spec(base_text, fallback_name=root.name)
        summary_diff = compute_summary_diff(base_sum, cur_summary)
    else:
        diff_info = {"has_changes": False, "added": 0, "removed": 0, "changed_sections": [], "section_stats": {}, "hunks": []}
        summary_diff = empty_sum_diff

    return {
        "version_count": len(versions),
        "current_version": str(latest.get("id") or ""),
        "latest_ts": str(latest.get("ts") or ""),
        "latest_note": str(latest.get("note") or ""),
        "base_version": str(chosen_base.get("id") or "") if chosen_base else "",
        "base_note": str(chosen_base.get("note") or "") if chosen_base else "",
        "versions": list(reversed(versions)),
        "diff": diff_info,
        "summary_diff": summary_diff,
    }


def build_blueprint_sync_scope(root: Path) -> str:
    """根据最新蓝图 Diff 自动拼装给 L1 的同步需求，让「修订蓝图 -> 同步任务看板」一键无缝打通。"""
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


def l1_refine_spec(root: Path, cfg: dict[str, Any], revision_note: str, images: Optional[list[str]] = None) -> str:
    """基于现有 .ai/SPEC.md 增量修订蓝图并同步更新人话摘要，支持附带参考图片，自动保存双轨版本快照。"""
    paths = ai_paths(root)
    if not paths["spec"].exists():
        sys.exit(f"缺少 {paths['spec']}，请先运行 `spec` 生成蓝图。")
    cur_spec = paths["spec"].read_text(encoding="utf-8")
    old_summary = load_blueprint_summary(root)
    img_paths = resolve_attached_images(root, images)
    img_block = format_images_prompt_block(root, img_paths, purpose="reference")
    prompt = f"""你是项目总管兼产品总设计师（L1 决策层）。
以下是当前项目设计蓝图（.ai/SPEC.md）：
{cur_spec}

用户提出的修订意见：
{revision_note}
{img_block}
修订纪律（必须严格遵守）：
1. **原地替换、清理废旧**：直接原地更新被本次修订推翻的旧条款并删除已废弃方案的残留段落，严禁把旧版与新版并列堆叠导致蓝图无限膨胀；
2. **绝不丢失已确认需求**：凡未被用户要求删除的既有核心功能、边界条件、接口契约与视觉 Design Tokens（含配色 Hex）必须完整保留，不得为缩短篇幅而删减已确认内容；
3. 保留清晰的分章节结构与视觉设计系统规范，精准落实用户的调整与参考图要求。

请直接输出修订后的完整项目蓝图。{_BLUEPRINT_SUMMARY_PROMPT_TAIL}"""
    code, out, err = run_cli(cfg["l1_cmd"], prompt, cwd=root, role="L1-refine", detail="正在按你的意见修订蓝图与人话导图", images=img_paths or None)
    if code != 0 or not out:
        sys.exit(f"[L1] 修订蓝图失败：\n{err or out}")
    updated, new_sum = _split_spec_and_summary(out, fallback_name=root.name)
    paths["spec"].write_text(updated, encoding="utf-8")
    if new_sum:
        saved_sum = save_blueprint_summary(root, new_sum)
    else:
        saved_sum = save_blueprint_summary(root, extract_blueprint_summary_from_spec(updated, fallback_name=root.name))
    save_spec_snapshot(root, cur_spec, updated, note=revision_note, old_summary=old_summary, new_summary=saved_sum)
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
    """为 deepseek 等支持 --read-only 的 CLI 自动加上只读标记，防止 L1 规划 / L2 验收时跑写操作。"""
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
    cmd_override: Optional[list[str]] = None,
    images: Optional[list[Path]] = None,
) -> tuple[int, str, str, bool]:
    """统一调用结构化决策/规划/验收 CLI（默认 L2，支持通过 cmd_override 指定 L1）；失败时如实返回。
    当 expect_json 指定时，无论使用哪家引擎（deepseek/ollama/kimi/agy/claude/codex），
    都强制注入严格 JSON 协议、对 deepseek 启用 --read-only 与低步数限制、对 Ollama 走零工具 JSON-Mode，
    并在首次输出非合法 JSON 时自动无工具重试 1 次。
    返回 (code, out, err, used_l1_fallback)；第四项保留兼容且恒为 False。
    """
    base_cmd = cmd_override if cmd_override is not None else cfg["l2_cmd"]
    eff_cmd = _ensure_read_only_cmd(base_cmd) if expect_json else list(base_cmd)
    eff_prompt = prompt
    eff_max_steps: Optional[int] = None
    has_imgs = bool(images)
    if expect_json:
        shape_desc = "JSON 数组 `[...]`" if expect_json == "list" else "JSON 对象 `{...}`"
        tier_desc = "L1 架构与任务规划" if role.upper().startswith("L1") else "L2 决策/验收"
        tool_rule = (
            "1. **仅允许查看下方附带的参考/实测图片**；严禁调用 Shell、搜索或读取其他无关文件。\n"
            if has_imgs
            else "1. **严禁调用任何工具、Shell、读文件或搜索命令**（所有必需上下文已提供）。\n"
        )
        header = (
            f"【严格 JSON 输出协议】你现在处于 {tier_desc}角色（{role}）。\n"
            f"{tool_rule}"
            f"2. **严禁输出任何思考过程、`[Plan step ...]`、Markdown 说明或寒暄**。\n"
            f"3. 直接且仅输出一个合法的 {shape_desc}。\n\n"
        )
        eff_prompt = header + prompt
        eff_max_steps = 8 if expect_json == "list" else (4 if has_imgs else 2)

    def _call_once(call_prompt: str, call_role: str, call_steps: Optional[int]) -> tuple[int, str, str]:
        if expect_json and not has_imgs:
            direct = _direct_json_chat(
                cwd, cfg, eff_cmd, call_prompt, call_role, task_id or "-", detail, expect_json=expect_json
            )
            if direct is not None:
                return direct
        return run_cli(
            eff_cmd, call_prompt, cwd=cwd, role=call_role, task_id=task_id,
            max_steps=call_steps, detail=detail, images=images,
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


def run_l1_plan_cli(
    cfg: dict[str, Any],
    prompt: str,
    cwd: Path,
    role: str,
    task_id: Optional[str] = "-",
    detail: str = "",
    expect_json: Optional[str] = None,
    images: Optional[list[Path]] = None,
) -> tuple[int, str, str, bool]:
    """使用 L1 强模型执行任务拆解/增量规划/二次拆细，复用严格 JSON 协议与自动重试。"""
    return run_l2_cli(
        cfg,
        prompt,
        cwd=cwd,
        role=role,
        task_id=task_id or "-",
        detail=detail,
        expect_json=expect_json,
        cmd_override=cfg["l1_cmd"],
        images=images,
    )


def _is_companion_asset_file(rel_path: str) -> bool:
    """样式表、HTML 壳、类型声明、配置及极简挂载入口属于组件伴生文件，不单独计为额外核心逻辑模块。"""
    p = Path(_norm_rel(str(rel_path or "")))
    name_low = p.name.lower()
    suf = p.suffix.lower()
    if suf in (".css", ".scss", ".less", ".sass", ".html", ".htm", ".json"):
        return True
    if name_low.endswith(".d.ts"):
        return True
    if name_low in ("main.tsx", "main.ts", "main.jsx", "main.js", "index.html"):
        return True
    return False


def _find_oversized_task_details(
    root: Path,
    tasks: list[dict[str, Any]],
    max_core_files: int = 3,
    max_biz_files: int = 5,
    max_total_lines: int = 2200,
) -> tuple[set[str], list[str]]:
    """精准检测真正超出 60 步预算的超大任务（返回 (oversized_ids, reasons)）：
    - 同组件伴生文件（.css/.html/main.tsx/.d.ts）不再误计为独立业务模块；
    - 彻底取消按分号数量误杀；
    - 严格拦截前后端混写、多独立 Vue 面板、核心逻辑文件 >3、业务文件 >5 或超大代码总量。
    """
    oversized_ids: set[str] = set()
    reasons: list[str] = []
    for t in tasks:
        tid = str(t.get("id") or "?")
        biz_files, _ = split_task_files(t.get("files") or [])
        core_logic_files = [f for f in biz_files if not _is_companion_asset_file(f)]
        if not core_logic_files and biz_files:
            core_logic_files = list(biz_files)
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
                    if n >= 1200 and not _is_companion_asset_file(f):
                        big_single.append(f"{Path(f).name}({n}行)")
                except Exception:
                    pass
        probs: list[str] = []
        if len(core_logic_files) > max_core_files:
            probs.append(f"核心逻辑文件 {len(core_logic_files)} 个>{max_core_files}")
        elif len(biz_files) > max_biz_files:
            probs.append(f"业务文件 {len(biz_files)} 个>{max_biz_files}")
        if len(vue_files) > 1:
            probs.append(f"同时改 {len(vue_files)} 个独立 Vue 面板({', '.join(Path(x).name for x in vue_files)})")
        if has_py and has_fe:
            probs.append("前后端混写(.py 与前端文件须拆成两个有 depends_on 的任务)")
        if total_lines > max_total_lines:
            probs.append(f"目标总行数约 {total_lines}>{max_total_lines}")
        if big_single and len(core_logic_files) > 1:
            probs.append(f"含超大单文件 {'、'.join(big_single)} 须单独成任务")
        if probs:
            oversized_ids.add(tid)
            reasons.append(f"- [{tid}] {t.get('title', '')}：{'；'.join(probs)}")
    return oversized_ids, reasons


def _find_oversized_tasks(
    root: Path,
    tasks: list[dict[str, Any]],
    max_biz_files: int = 5,
    max_total_lines: int = 2200,
) -> list[str]:
    _, reasons = _find_oversized_task_details(
        root, tasks, max_biz_files=max_biz_files, max_total_lines=max_total_lines
    )
    return reasons


def _merge_partial_split_tasks(
    original_tasks: list[dict[str, Any]],
    split_map: dict[str, list[dict[str, Any]]],
) -> list[dict[str, Any]]:
    """把局部二次拆分结果原地合并回任务表，原样保留未超标任务，并自动重写所有下游 depends_on 引用。"""
    if not split_map:
        return list(original_tasks)

    existing_ids = {str(t.get("id") or "") for t in original_tasks}
    # 校验每个被拆分条目至少产出 2 个有效子任务，并保证子任务 ID 唯一
    valid_map: dict[str, list[dict[str, Any]]] = {}
    terminal_ids_map: dict[str, list[str]] = {}
    used_ids = set(existing_ids) - set(split_map.keys())

    for old_id, raw_subs in split_map.items():
        if not isinstance(raw_subs, list) or len(raw_subs) < 2:
            continue
        orig_task = next((x for x in original_tasks if str(x.get("id") or "") == old_id), None)
        if orig_task is None:
            continue
        orig_deps = [str(d) for d in (orig_task.get("depends_on") or []) if str(d)]
        cleaned_subs: list[dict[str, Any]] = []
        sub_id_list: list[str] = []
        for idx, item in enumerate(raw_subs):
            if not isinstance(item, dict) or not str(item.get("title") or "").strip():
                continue
            sub = dict(item)
            cand_id = str(sub.get("id") or f"{old_id}{chr(ord('a') + idx)}").strip()
            if not cand_id or cand_id == old_id or cand_id in used_ids:
                suffix_idx = idx
                while True:
                    cand_id = f"{old_id}{chr(ord('a') + suffix_idx)}" if suffix_idx < 26 else f"{old_id}_{suffix_idx + 1}"
                    if cand_id not in used_ids and cand_id != old_id:
                        break
                    suffix_idx += 1
            sub["id"] = cand_id
            used_ids.add(cand_id)
            sub_id_list.append(cand_id)
            cleaned_subs.append(sub)
        if len(cleaned_subs) < 2:
            continue

        sub_id_set = set(sub_id_list)
        # 清理子任务对 old_id 的自引用；确保至少根子任务继承原任务的前置依赖
        has_any_orig_dep = False
        for sub in cleaned_subs:
            deps = [str(d) for d in (sub.get("depends_on") or []) if str(d) and str(d) != old_id and str(d) != sub["id"]]
            if any(d in orig_deps for d in deps):
                has_any_orig_dep = True
            sub["depends_on"] = list(dict.fromkeys(deps))
        if orig_deps and not has_any_orig_dep:
            root_subs = [s for s in cleaned_subs if not any(d in sub_id_set for d in s["depends_on"])]
            for rs in (root_subs or [cleaned_subs[0]]):
                rs["depends_on"] = list(dict.fromkeys(orig_deps + rs["depends_on"]))

        # 找出该组子任务的终点 ID（不被同组其他子任务依赖的子任务），用于重写下游任务的 depends_on
        depended_by_sibling: set[str] = set()
        for sub in cleaned_subs:
            for d in sub["depends_on"]:
                if d in sub_id_set:
                    depended_by_sibling.add(d)
        terminals = [sid for sid in sub_id_list if sid not in depended_by_sibling] or [sub_id_list[-1]]
        valid_map[old_id] = cleaned_subs
        terminal_ids_map[old_id] = terminals

    if not valid_map:
        return list(original_tasks)

    merged: list[dict[str, Any]] = []
    for t in original_tasks:
        tid = str(t.get("id") or "")
        if tid in valid_map:
            merged.extend(valid_map[tid])
        else:
            merged.append(dict(t))

    # 重写所有任务中对被拆分 old_id 的 depends_on 引用
    for t in merged:
        deps = t.get("depends_on")
        if not isinstance(deps, list) or not deps:
            continue
        new_deps: list[str] = []
        for d in deps:
            ds = str(d or "")
            if ds in terminal_ids_map:
                for td in terminal_ids_map[ds]:
                    if td != t.get("id") and td not in new_deps:
                        new_deps.append(td)
            elif ds and ds != t.get("id") and ds not in new_deps:
                new_deps.append(ds)
        t["depends_on"] = new_deps

    return merged


def _split_only_oversized_tasks(
    root: Path,
    cfg: dict[str, Any],
    task_list: list[dict[str, Any]],
    oversized_ids: set[str],
    reasons: list[str],
    detail_prefix: str = "检测到超大任务，仅局部拆细超标项",
) -> list[dict[str, Any]]:
    """只把真正超标的少数任务发给 L1 拆分（不把整张任务表塞回去重吐），大幅节省时间与输出 Token。"""
    target_tasks = [t for t in task_list if str(t.get("id") or "") in oversized_ids]
    if not target_tasks:
        return task_list

    sibling_index = "\n".join(
        f"- [{t.get('id')}] {t.get('title', '')}" + (" (需拆细)" if str(t.get("id") or "") in oversized_ids else " (合格·保持不变)")
        for t in task_list
    )
    split_prompt = (
        "以下仅是需要拆细的超大任务（其余合格任务已在本地保留，严禁重复输出未点名的任务！）：\n"
        + "\n".join(reasons)
        + "\n\n【全部任务 ID 参考（仅用于准确填写 depends_on）】\n"
        + sibling_index
        + "\n\n请只把下方超标任务拆成 2~3 个粒度适中的独立子任务（每个子任务 ≤3 个核心逻辑文件，同组件 `.css`/`.html`/`main.tsx` 与配对测试不计超标，严禁前后端混写）。\n"
        "【硬约束】严禁把组件 `.tsx/.jsx/.vue` 改类名与它对应的 `.css` 样式拆成两个任务！若多个子任务共用同一个 `.css` 文件，请按 `depends_on` 串行依赖顺序在各自子任务的 `files` 中同步带上对应 `.css`。\n"
        "字段要求极简不重复：criteria 60~120 字；spec_excerpt 180~340 字硬核接口/文件/边界契约；implementation_steps 2~4 条极简短语（每条≤30字）。\n"
        "只输出一个合法 JSON 对象，key 为被拆分的原任务 ID，value 为其替换后的子任务数组，例如：\n"
        '{"T8": [{"id":"T8a", ...}, {"id":"T8b", ...}]}\n\n'
        "【仅需拆细的超标任务原文】\n"
        + json.dumps(target_tasks, ensure_ascii=False, indent=2)
    )
    update_live_state(
        root,
        stage="plan_validate",
        flow_kind="plan",
        role="L1-plan-split",
        detail=f"{detail_prefix}（仅拆 {len(target_tasks)}/{len(task_list)} 个超标任务）...",
    )
    scode, sout, _, _ = run_l1_plan_cli(
        cfg,
        split_prompt,
        cwd=root,
        role="L1-plan-split",
        detail=f"{detail_prefix}（{len(target_tasks)} 个）",
        expect_json="dict",
    )
    if scode != 0 or not sout:
        return task_list
    try:
        parsed = extract_json(sout, expect="any")
    except ValueError:
        return task_list

    split_map: dict[str, list[dict[str, Any]]] = {}
    if isinstance(parsed, dict):
        for k, v in parsed.items():
            ks = str(k or "").strip()
            if ks in oversized_ids and isinstance(v, list):
                split_map[ks] = [x for x in v if isinstance(x, dict)]
    elif isinstance(parsed, list) and len(oversized_ids) == 1:
        only_id = next(iter(oversized_ids))
        split_map[only_id] = [x for x in parsed if isinstance(x, dict)]

    if not split_map:
        return task_list
    return _merge_partial_split_tasks(task_list, split_map)


def _compact_spec_for_incremental_plan(spec: str, scope_goal: str, max_chars: int = 2400) -> str:
    """增量规划按需精简蓝图：仅在同步/对齐蓝图时传完整 SPEC；具体增量指令只传目录结构、核心架构与边界规范摘要。"""
    goal = (scope_goal or "").strip()
    low = goal.lower()
    wants_full = (
        len(goal) < 30
        or any(k in low for k in ("蓝图", "spec", "同步", "对齐", "查漏", "补缺", "全量", "盘点", "缺口", "sync", "blueprint", "audit"))
    )
    if wants_full or len(spec) <= max_chars:
        return spec[:16000] + ("\n... (蓝图过长已截断)" if len(spec) > 16000 else "")

    kept_sections: list[str] = []
    cur_header = ""
    cur_lines: list[str] = []
    keep_kw = ("架构", "模块", "目录", "接口", "数据结构", "规范", "禁区", "校验", "测试命令", "architecture", "spec")

    def _flush() -> None:
        if not cur_lines:
            return
        if not cur_header or any(k in cur_header.lower() for k in keep_kw):
            kept_sections.append("\n".join(cur_lines))

    for ln in spec.splitlines():
        if ln.startswith("## "):
            _flush()
            cur_header = ln
            cur_lines = [ln]
        else:
            cur_lines.append(ln)
    _flush()

    compact = "\n\n".join(kept_sections).strip() or spec[:max_chars]
    if len(compact) > max_chars:
        compact = compact[:max_chars] + "\n... (增量模式已精简蓝图，仅保留核心架构与规范)"
    return compact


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


def _topo_sort_tasks(tasks: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """按 depends_on 对未完成任务做稳定拓扑排序（保留已完成任务在最前、独立任务保持原有相对顺序），
    避免被依赖的后置任务排在前面让用户误以为执行器“跳过了任务”。"""
    done_list = [t for t in tasks if t.get("status") == "done"]
    pending = [t for t in tasks if t.get("status") != "done"]
    if len(pending) <= 1:
        return done_list + pending
    done_ids = {str(t.get("id") or "") for t in done_list}
    pending_by_id = {str(t.get("id") or ""): t for t in pending}
    order_idx = {str(t.get("id") or ""): idx for idx, t in enumerate(pending)}
    in_deg: dict[str, int] = {tid: 0 for tid in pending_by_id}
    dependents: dict[str, list[str]] = {tid: [] for tid in pending_by_id}
    for t in pending:
        tid = str(t.get("id") or "")
        seen_d: set[str] = set()
        for d in (t.get("depends_on") or []):
            ds = str(d or "")
            if ds in pending_by_id and ds != tid and ds not in done_ids and ds not in seen_d:
                seen_d.add(ds)
                in_deg[tid] += 1
                dependents[ds].append(tid)
    ready = sorted([tid for tid, deg in in_deg.items() if deg == 0], key=lambda x: order_idx[x])
    sorted_pending: list[dict[str, Any]] = []
    placed: set[str] = set()
    while ready:
        cur = ready.pop(0)
        if cur in placed:
            continue
        placed.add(cur)
        sorted_pending.append(pending_by_id[cur])
        for nxt in dependents[cur]:
            in_deg[nxt] -= 1
            if in_deg[nxt] == 0:
                ready.append(nxt)
        ready.sort(key=lambda x: order_idx[x])
    for t in pending:
        tid = str(t.get("id") or "")
        if tid not in placed:
            sorted_pending.append(t)
    return done_list + sorted_pending


def _l1_smart_patch_plan(
    root: Path,
    cfg: dict[str, Any],
    scope_goal: str,
    existing_tasks: list[dict[str, Any]],
    spec: str,
    repo_map: str,
    memory: str,
) -> None:
    """【L1 智能增量规划（统一增/删/改补丁模式）】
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
    noise_keys = {
        "attempt_history", "last_feedback", "last_feedback_file", "escalation_advice",
        "retries", "esc_stage", "l2_guide_rounds", "escalation_auto_resumed", "allow_add_files",
    }
    compact_pending: list[dict[str, Any]] = []
    compact_mode = len(pending_tasks) > 4
    for pt in pending_tasks:
        clean_pt = {k: v for k, v in pt.items() if k not in noise_keys}
        if compact_mode:
            if isinstance(clean_pt.get("spec_excerpt"), str) and len(clean_pt["spec_excerpt"]) > 200:
                clean_pt["spec_excerpt"] = clean_pt["spec_excerpt"][:200] + "…"
            if isinstance(clean_pt.get("implementation_steps"), list) and len(clean_pt["implementation_steps"]) > 3:
                clean_pt["implementation_steps"] = clean_pt["implementation_steps"][:3]
        compact_pending.append(clean_pt)
    pending_json = json.dumps(compact_pending, ensure_ascii=False, indent=2) if compact_pending else "[]"
    spec_ref = _compact_spec_for_incremental_plan(spec, scope_goal)
    repo_ref = repo_map[:3000] + ("\n... (目录树已截断)" if len(repo_map) > 3000 else "")

    prompt = f"""你是项目总管兼架构规划师（L1 智能任务规划器）。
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
3. 凡新增或修改的任务，必须满足（**信息高密度、严禁三字段车轱辘重复复述**）：
   - 体量适中：每个任务聚焦 1 个功能切片，通常 **1~3 个核心逻辑文件**（同组件伴生的 `.css`/`.html`/`main.tsx` 与配对测试文件不计超标，最多 1 个独立 `.vue` 面板，严禁前后端 `.py` 与前端混写）；`files` 必须是非空真实代码/测试文件路径，**凡在 `criteria`/`spec_excerpt` 中要求新建或补齐的文件必须全部列入 `files`**；
   - **公共类型/接口改动联动既有单测**：仅当修改公共类型、Schema 或导出函数签名会导致 `verify_cmd`（如 `typecheck`/编译）直接报错时，把受编译报错直接影响的既有单测/调用点（通常 1~3 个）一并列入 `files`，严禁塞入无关的下游新功能文件；
   - **严禁把组件 `.tsx/.jsx/.vue` 改类名与它对应的 `.css` 样式拆成两个任务**：凡新增或重命名组件 `className` 的任务，必须把对应 `.css` 同步放进同一个任务的 `files`（`.css` 为伴生文件不计超标），并在同任务内原地替换/删除废旧类名，杜绝跨任务漏写 CSS 导致按钮 0px 隐身或文字黏连；
   - `criteria`：**60~120 字精炼验收标准**，只写交付结果与关键边界，不要复述代码细节；
   - `spec_excerpt`：**180~360 字硬核技术契约**（精简条目式），直给真实文件路径、函数/类/组件/IPC 签名与异常规则，严禁只写“复用 Txx”编号代指；
   - `implementation_steps`：**2~4 条极简步骤短语（每条 ≤30 字）**，只列落盘顺序，严禁把 `spec_excerpt` 重说一遍；
   - `verify_cmd` 聚焦本任务单测、类型检查或构建，**无需重复塞入全仓 `lint`**（系统独立静态检查门禁会自动增量检查改动文件）；且 **严禁**写 `server.py & sleep && curl ... && kill %1` 等裸后台启服务命令（会占住管道卡死超时并撞 8765/8000 端口）；静态页面/前端任务改用 `grep` 断言、`node --check`/`npm run build` 或无端口冲突的 `unittest`/`pytest`；
   - **严禁验证命令扫到下游未完成任务的测试造成循环死锁**：若某前置任务使用 `unittest discover` / `pytest <目录>`，必须确保该目录下没有归属于后续未完成任务（尤其是 `depends_on` 依赖本任务的集成/端到端测试）且当前必然失败的测试文件；否则必须显式列出本任务对应的测试文件或用 `--ignore` 排除下游任务测试！
   - **严禁**拆入长时间真机 GPU 跑图/跑视频（>2 分钟）或纯人工看页面写 `端到端验收记录.md` 这类非代码自动化任务。"""

    update_live_state(
        root,
        stage="plan_design",
        flow_kind="plan",
        role="L1-plan",
        detail="L1 正在对照蓝图智能判断需要增/删/改的任务...",
    )
    code, out, err, _ = run_l1_plan_cli(
        cfg, prompt, cwd=root, role="L1-plan", detail="L1 正在按需求智能判断增/删/改任务", expect_json="dict"
    )
    if code != 0 or not out:
        sys.exit(f"[L1] 智能规划任务失败：\n{err or out}")

    update_live_state(
        root,
        stage="plan_validate",
        flow_kind="plan",
        role="L1-plan",
        detail="正在执行去重边界拦截与单任务体量门禁检查...",
    )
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

    # 3. 仅对真正超标的新增任务做局部二次拆分（其余合格任务原样本地保留，绝不整表重吐）
    if add_list:
        oversized_ids, oversized = _find_oversized_task_details(root, add_list)
        if oversized:
            print(
                f"  ⚠️ [新增任务体量门禁] 检测到 {len(oversized_ids)}/{len(add_list)} 个超大任务，仅局部请 L1 拆细超标项：\n" + "\n".join(oversized),
                flush=True,
            )
            add2 = _split_only_oversized_tasks(
                root, cfg, add_list, oversized_ids, oversized, detail_prefix="新增任务局部二次拆细"
            )
            if len(add2) > len(add_list):
                add_list, dropped2 = _filter_redundant_added_tasks(
                    [x for x in add2 if isinstance(x, dict) and x.get("title")],
                    done_tasks + surviving_pending,
                    scope_goal=scope_goal,
                )
                for r in dropped2:
                    print(f"    - [二次拆分过滤] {r}", flush=True)

    # 若没有任何实质增删改，直接跳过归档与重写，避免产生空快照
    actual_del_hits = [t for t in pending_tasks if str(t.get("id") or "") in del_set]
    actual_upd_hits = [t for t in pending_tasks if str(t.get("id") or "") in upd_map]
    if not actual_del_hits and not actual_upd_hits and not add_list:
        print(
            f"[L1 智能规划完成] 现有任务已覆盖需求与蓝图，无需增删改任务（0 变动 | 已完成 {len(done_tasks)} / 待办 {len(pending_tasks)}）",
            flush=True,
        )
        if summary:
            print(f"  说明：{summary}", flush=True)
        return

    # 4. 自动归档备份原 tasks.json
    update_live_state(
        root,
        stage="plan_save",
        flow_kind="plan",
        role="L1-plan",
        detail="正在归档备份并更新任务看板...",
    )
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

    final_tasks = _topo_sort_tasks(done_tasks + kept_pending)
    paths["tasks"].write_text(json.dumps(final_tasks, ensure_ascii=False, indent=2), encoding="utf-8")
    print(
        f"[L1 智能规划完成] 删除 {len(deleted_actual)} 个{f'({deleted_actual})' if deleted_actual else ''}"
        f" | 修改 {len(updated_actual)} 个{f'({updated_actual})' if updated_actual else ''}"
        f" | 新增 {len(added_actual)} 个{f'({added_actual})' if added_actual else ''}"
        f" | 已完成锁定 {len(done_tasks)} 个（总计 {len(final_tasks)} 个）"
    )
    if summary:
        print(f"  说明：{summary}")


_l2_smart_patch_plan = _l1_smart_patch_plan


def l1_plan(root: Path, scope_goal: str, append: bool = False, replan: bool = False, fresh: bool = False) -> None:
    cfg = preflight_check_models(root, ensure_initialized(root), ["l1"])
    paths = ai_paths(root)
    if not paths["spec"].exists():
        sys.exit(f"缺少 {paths['spec']}，请先运行 `spec \"项目目标\"`。")

    print("\n>>> [L1 智能规划] 正在启动 L1 规划智能体，读取项目蓝图与现有任务...", flush=True)
    update_live_state(
        root,
        status="running",
        task_id="L1-plan",
        task_title=f"L1 任务规划：{(scope_goal or '对照蓝图同步')[:42]}",
        stage="plan_read",
        flow_kind="plan",
        role="L1-plan",
        detail="正在读取项目蓝图、仓库文件树与现有任务...",
        started_at=time.time(),
        last_activity_at=time.time(),
    )
    try:
        _l1_plan_impl(root, cfg, scope_goal, append=append, replan=replan, fresh=fresh)
    finally:
        clear_live_state(root)


l2_plan = l1_plan


def _l1_plan_impl(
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

    # 只要项目已有任务且非显式 --fresh 清空重拆，统一走「L1 智能增量规划（自主判断增/删/改）」
    if existing_tasks and not fresh:
        _l1_smart_patch_plan(root, cfg, scope_goal, existing_tasks, spec, repo_map, memory)
        return

    done_tasks: list[dict[str, Any]] = []
    pending_tasks: list[dict[str, Any]] = []
    next_index = 1
    existing_block = ""
    if False:  # 保留变量兼容下方全新拆解流程
        pass

    if replan:
        prompt = f"""你是项目总管兼架构规划师（L1 重组模式，**严禁擅自扩写或捏造新任务**）。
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
        prompt = f"""你是项目总管兼架构规划师（L1 决策与规划层）。
你的目标是把项目蓝图拆解成一步步能让用户真正用起来、并且好用的增量交付任务。
严格依据以下项目设计蓝图：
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
   - **禁止把多个独立交互面/面板塞进同一个任务**（例如禁止同时修改核心工具模块 + 两个互不相关的页面弹窗/抽屉）；如果多个组件都要用到同一校验/归一化逻辑，必须先拆成一个独立纯函数任务，再由各自组件任务复用。
   - 每个任务应是一个完整可验收的功能切片，`files` 通常控制在 **1~3 个核心逻辑文件**（同组件伴生的 `.css`/`.html`/`main.tsx` 与配对测试文件不计超标，业务文件总数 ≤5），严禁前后端 `.py` 与前端混写；仅当修改公共类型/接口/导出签名会导致 `verify_cmd`（如 `typecheck`/编译）直接报错时，把受编译报错直接影响的既有单测/调用点（通常 1~3 个）一并列入 `files`（严禁塞入无关下游新功能文件），方便 L3 一次性闭环并通过审查。
   - **前端/桌面 UI 项目视觉骨架先行 + TSX/CSS 同改不拆离**：若项目包含前端/桌面界面，**首个前端任务必须先落盘全局 CSS Design Tokens 样式文件（如 `tokens.css` / 主题变量）与清晰的主界面布局骨架**；**严禁把同一页面的 `.tsx/.jsx/.vue` 改类名与它对应的 `.css` 样式拆成两个任务**，必须把对应 `.css` 一并放进同一个任务的 `files` 同步更新并原地清理旧样式，彻底杜绝样式断链。
3. **每个任务提供高密度、无重复的技术说明书（严禁把同一内容在 3 个字段里车轱辘复述 3 遍）**：
   - `criteria`：**60~120 字精炼验收标准**，只写最终用户可见交付效果与关键异常边界，不要展开代码细节；
   - `spec_excerpt`：**180~360 字硬核技术契约（条目式精简表述）**：直给真实文件路径、模块/类/函数/组件/IPC 名称、关键字段与边界约束，去掉客套废话；**严禁只写“复用 Txx 已实现的 xxx”这类任务编号代指**；
   - `implementation_steps`：**2~4 条极简落盘步骤（每条 ≤30 字）**，只列操作顺序，严禁重复 `spec_excerpt` 里的签名细节。
4. 每个任务必须指定精确的 `files`（允许修改或新建的文件/glob），以及 `context_files`（只需阅读的参考文件）。
5. 若任务有先后依赖，填 `depends_on`（如 `["T1"]`）。
6. **严禁把「长时间重算力本地推理/渲染」或「纯人工肉眼看页面写验收文档」拆进自动编码任务清单**：
   - 严禁拆出依赖真实 GPU 长时间推理/渲染（>2 分钟）、真实外部付费 API 生成、或要求无浏览器 CLI 人工查看网页效果并撰写 `端到端验收记录.md` 这类**不改业务代码只写人工验收报告**的任务；
   - 所有自动闭环任务都必须是**确定性可自动验证的代码/测试交付**（使用本地快速单测、Stub/Fake Provider 集成测试、或 Playwright 自动化巡检），真实 GPU 出片和主观视觉/听感体验留给人类最后验收；
   - **`verify_cmd` 聚焦本任务单测、类型检查或构建，无需重复塞入全仓 `lint`**（系统独立静态检查门禁会自动增量检查改动文件）；且 **严禁写 `server.py & sleep && curl ... && kill %1` 这类裸后台启服务命令**（极易占住管道触发 90s 超时或撞 8765/8000 端口）：验证 HTML/CSS/JS 或接口请用 `grep` 断言、`node --check`/`npm run build`、或 `unittest`/`pytest`/`TestClient`（不绑固定端口）；
   - **`verify_cmd` 严禁扫到下游未完成任务的集成测试造成死锁**：若前置任务使用 `unittest discover` / `pytest <目录>`，必须确认不会误跑归属于后续未完成任务（如依赖本任务的 E2E 测试）的测试文件，否则应显式列出本任务对应的测试文件或加 `--ignore`。

字段格式严格如下：
[{{"id":"T{next_index}","title":"任务标题","criteria":"明确交付效果、正常/异常表现与验收标准","files":["允许修改的文件"],"context_files":["只读参考文件"],"spec_excerpt":"详尽的接口契约、函数/组件名、数据结构与边界约束","implementation_steps":["1. 在某文件实现某函数/接口...","2. 在某组件联动状态与异常提示...","3. 在某测试文件补充正常与异常单测..."],"verify_cmd":"测试命令","depends_on":[],"skip_review":false,"status":"todo","retries":0}}]"""

    update_live_state(
        root,
        stage="plan_design",
        flow_kind="plan",
        role="L1-plan",
        detail="L1 正在重组未完成任务清单..." if replan else "L1 正在按蓝图拆解可执行任务清单...",
    )
    code, out, err, _ = run_l1_plan_cli(
        cfg, prompt, cwd=root, role="L1-plan", detail="L1 正在重组未完成任务清单" if replan else "L1 正在拆解可执行任务清单", expect_json="list"
    )
    if code != 0 or not out:
        sys.exit(f"[L1] 拆解任务失败：\n{err or out}")

    update_live_state(
        root,
        stage="plan_validate",
        flow_kind="plan",
        role="L1-plan",
        detail="正在执行任务边界去重与单任务体量审查...",
    )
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
    oversized_ids, oversized = (set(), []) if (not tasks or is_pure_delete_replan) else _find_oversized_task_details(root, tasks)
    if oversized:
        print(
            f"  ⚠️ [拆任务体量门禁] 检测到 {len(oversized_ids)}/{len(tasks)} 个超大任务，仅局部请 L1 拆细超标项：\n" + "\n".join(oversized),
            flush=True,
        )
        tasks2 = _split_only_oversized_tasks(
            root, cfg, tasks, oversized_ids, oversized, detail_prefix="检测到超大任务，L1 局部二次拆细"
        )
        if len(tasks2) > len(tasks):
            tasks = tasks2
            still_big = _find_oversized_tasks(root, tasks)
            if still_big:
                print("  ⚠️ [体量提醒] 局部拆分后仍有较大任务，建议人工微调：\n" + "\n".join(still_big), flush=True)
            else:
                print(f"  ✓ [局部二次拆分完成] 仅拆细超标项，全部 {len(tasks)} 个任务体量均已达标！", flush=True)
    update_live_state(
        root,
        stage="plan_save",
        flow_kind="plan",
        role="L1-plan",
        detail="正在保存任务看板并准备独立功能分支...",
    )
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
        merged = _topo_sort_tasks(done_tasks + normalized)
        paths["tasks"].write_text(json.dumps(merged, ensure_ascii=False, indent=2), encoding="utf-8")
        print(f"[L1] 已锁定 {len(done_tasks)} 个已完成任务不动，并重写/拆细为 {len(normalized)} 个未完成任务（总计 {len(merged)} 个）到 {paths['tasks']}。")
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

    merged = _topo_sort_tasks(existing_tasks + normalized if append else normalized)
    paths["tasks"].write_text(json.dumps(merged, ensure_ascii=False, indent=2), encoding="utf-8")
    action_label = f"已追加 {len(normalized)} 个任务（总计 {len(merged)} 个）" if append else f"已生成 {len(normalized)} 个任务"
    print(f"[L1] {action_label}到 {paths['tasks']}，请核对后执行 `exec`。")

    # 非追加（全新拆解任务）时，自动创建并切换到独立功能分支，绝不污染 main/master！
    if not append:
        new_br = make_feature_branch_name(scope_goal)
        ok_br, br_name, br_msg = github_create_branch(root, new_br, cfg)
        if ok_br:
            print(f"[Git 分支] 新任务拆解已自动创建并切换到功能分支：`{br_name}`（保护 main/master）", flush=True)
        else:
            print(f"[Git 分支提示] 未能自动切换新分支（{br_msg}），执行 `exec` 时将再次自动隔离分支。", flush=True)


def _extract_plan_notes(stdout: str, max_chars: int = 1200) -> str:
    """从 L3 输出中优先提取最终诊断结论（[Guard Summary] / 末尾非工具正文），其次才是去重后的最后几条 [Plan step]，
    避免零改动停机或接力时把真正的诊断结论吞掉、只剩第 1 步“我先查看仓库结构”。"""
    raw = strip_ansi(stdout or "").strip()
    if not raw:
        return ""
    # 1. 最高优先级：截停护栏产生的 [Guard Summary] 完整诊断结论
    guard_hits = list(re.finditer(r"\[Guard Summary\]\s*", raw))
    if guard_hits:
        tail_guard = raw[guard_hits[-1].end() :].strip()
        if tail_guard:
            return tail_guard[:max_chars].strip()
    # 2. 次优先级：最后一个 [Worker step N] 之后模型输出的正文总结（如 BLOCKED_OUT_OF_SCOPE / NO_CHANGES_NEEDED / 最终答复）
    lines = raw.splitlines()
    last_worker_idx = -1
    for idx, ln in enumerate(lines):
        if ln.lstrip().startswith("[Worker step "):
            last_worker_idx = idx
    if last_worker_idx >= 0 and last_worker_idx + 1 < len(lines):
        after_lines = [
            ln.strip() for ln in lines[last_worker_idx + 1 :]
            if ln.strip() and not ln.lstrip().startswith(("[Plan step ", "[Worker step ", "[READ_LOOP_GUARD]", "[LOOP_GUARD]", "[SHELL_LOOP_GUARD]", "[EDIT_LOOP_GUARD]"))
        ]
        if after_lines:
            return "\n".join(after_lines).strip()[:max_chars]
    # 3. 回退：提取去重后的最后几条 [Plan step]
    matches = re.findall(r"\[Plan step \d+\][^\n]*(?:\n(?![\[])[^\n]+)?", raw)
    if matches:
        dedup: list[str] = []
        seen: set[str] = set()
        for m in matches:
            norm = re.sub(r"\[Plan step \d+\]\s*", "", m).strip()
            if norm and norm not in seen:
                seen.add(norm)
                dedup.append(m.strip())
        if dedup:
            return "\n".join(dedup[-4:]).strip()[-max_chars:]
    # 4. 最终兜底：过滤连续重复的 [Worker step N] 噪音行
    uniq_lines: list[str] = []
    seen_sig: set[str] = set()
    for ln in lines:
        s = ln.strip()
        if not s:
            continue
        sig = re.sub(r"\[Worker step \d+\]\s*", "", s)
        if sig in seen_sig:
            continue
        seen_sig.add(sig)
        uniq_lines.append(s)
    return "\n".join(uniq_lines[-10:]).strip()[-max_chars:]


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


def _extract_out_of_scope_excerpt(out: str, err: str, max_chars: int = 1600) -> str:
    """从未截断的 L3 完整输出中精准提取 `BLOCKED_OUT_OF_SCOPE:` 段落，杜绝被 head+tail 截断或末尾字数截断切丢关键上下文。"""
    for src in (err or "", out or ""):
        clean = strip_ansi(src).strip()
        if not clean:
            continue
        matches = list(re.finditer(r"blocked_out_of_scope\s*:", clean, flags=re.IGNORECASE))
        if matches:
            pos = matches[-1].start()
            after = clean[pos : pos + max_chars].strip()
            # 护栏：若 BLOCKED_OUT_OF_SCOPE: 写在末尾且后续内容过短（如被 max_tokens 截断在反引号处），
            # 自动把前文 [Guard Summary] 或末尾完整诊断段落一并保留，确保协调员能看到全部冲突文件路径！
            if len(after) < 120:
                guard_hits = list(re.finditer(r"\[Guard Summary\]\s*", clean[: pos + len(after)]))
                if guard_hits:
                    return clean[guard_hits[-1].end() : pos + len(after)][:max_chars].strip()
                # 否则回退到最后一个 [Worker step ...] 之后的正文全部内容
                worker_hits = list(re.finditer(r"(?m)^\[Worker step \d+\][^\n]*\n?", clean[:pos]))
                if worker_hits:
                    body = clean[worker_hits[-1].end() : pos + len(after)].strip()
                    if len(body) > len(after):
                        return body[:max_chars].strip()
                if len(clean) <= max_chars:
                    return clean
                return clean[max(0, pos + len(after) - max_chars) : pos + len(after)].strip()
            return after
    fallback = strip_ansi((err or "").strip() or (out or "").strip())
    return fallback[-max_chars:].strip()


def _record_l3_run(task_id: str, tag: str, code: int, out: str, err: str, dur: float) -> None:
    """记录最近一次 L3 调用的退出码/耗时/输出尾部，供「零改动」门禁诊断真实原因（不再把 CLI 故障当成“模型没改代码”重复空转）。"""
    raw_full = (err or "") + "\n" + (out or "")
    raw_low = raw_full.lower()
    oos_text = _extract_out_of_scope_excerpt(out or "", err or "", 1600) if (code == 126 or "blocked_out_of_scope:" in raw_low) else ""
    with _L3_LAST_RUN_LOCK:
        bucket = _L3_LAST_RUN.setdefault(task_id, [])
        bucket.append({
            "tag": tag, "code": code, "dur": round(dur, 1),
            "out_chars": len(out or ""), "tail": trim_failure_log(out or "", err or "", 700),
            "raw": raw_low,
            "oos_text": oos_text,
        })
        del bucket[:-4]


def reset_l3_runs(task_id: str) -> None:
    with _L3_LAST_RUN_LOCK:
        _L3_LAST_RUN[task_id] = []


def last_l3_run_tag(task_id: str) -> str:
    with _L3_LAST_RUN_LOCK:
        runs = _L3_LAST_RUN.get(task_id) or []
        return str(runs[-1].get("tag") or "") if runs else ""


def get_last_l3_run(task_id: str) -> Optional[dict[str, Any]]:
    with _L3_LAST_RUN_LOCK:
        runs = _L3_LAST_RUN.get(task_id) or []
        return dict(runs[-1]) if runs else None


_ZERO_DIFF_CONFIRM_MARKERS = (
    "no_changes_needed", "no changes needed", "no modifications needed", "nothing to change",
    "already satisfied", "无需改动", "无需修改", "无需任何改动", "无需任何修改",
    "无需补齐", "均已满足", "全部满足", "已完全满足", "零残留", "无缺口", "未发现缺口",
)
_AUDIT_TASK_MARKERS = (
    "核查", "检查", "确认", "盘点", "清空", "清理", "回归", "验收", "冒烟", "audit", "verify", "check", "cleanup",
)


def _is_verified_zero_diff_candidate(
    task: dict[str, Any],
    last_run: Optional[dict[str, Any]],
    verify_cmd: str,
    hit_max_steps: bool,
    no_review: bool = False,
) -> tuple[bool, str]:
    """判断一次 0 代码改动是否属于「合法核查通过候选」（绝不放行崩溃/撞步数/空退/敷衍偷懒）。
    条件：
    1. L3 正常退出 (code=0, 未撞步数上限、未触发循环熔断、输出 >= 20 字符)；
    2. 任务显式声明 allow_empty_diff，或存在可执行 verify_cmd 且 L3 明确输出核查通过/无需改动结论；
    3. 若关闭了 L2 验收 (no_review)，则仅允许 allow_empty_diff 或明确核查/清理/回归类任务走 0 改动通道。
    """
    if not last_run:
        return False, ""
    if hit_max_steps or int(last_run.get("code", 1)) != 0:
        return False, ""
    raw = str(last_run.get("raw") or "")
    tail = str(last_run.get("tail") or "").strip()
    if any(m in raw for m in ("max steps reached", "repeated identical tool call", "read-only loop guard")):
        return False, ""
    if int(last_run.get("out_chars", 0)) < 20:
        return False, ""
    allow_empty = bool(task.get("allow_empty_diff", False))
    has_confirm = any(m in raw for m in _ZERO_DIFF_CONFIRM_MARKERS)
    if not allow_empty:
        if not verify_cmd or not has_confirm:
            return False, ""
        if no_review:
            title_and_crit = f"{task.get('title', '')} {task.get('criteria', '')}".lower()
            if not any(k in title_and_crit for k in _AUDIT_TASK_MARKERS):
                return False, ""
    return True, tail[-1200:]


def _is_out_of_scope_report(last_run: Optional[dict[str, Any]]) -> tuple[bool, str]:
    """检测 L3 是否显式上报了白名单/下游测试冲突（exit_code=126 或输出含 BLOCKED_OUT_OF_SCOPE:）。"""
    if not last_run:
        return False, ""
    raw = str(last_run.get("raw") or "")
    oos_text = str(last_run.get("oos_text") or "").strip()
    tail = str(last_run.get("tail") or "").strip()
    if int(last_run.get("code", 0)) == 126 or "blocked_out_of_scope:" in raw:
        return True, oos_text or tail[-1400:] or "L3 上报失败根因位于当前任务白名单外或与下游任务测试冲突"
    return False, ""


_OOS_ENV_KEYWORDS = (
    "package.json", "requirements.txt", "pyproject.toml", "tsconfig",
    "verify_cmd", "lint_cmd", "eslint", "vitest", "pytest",
    "未安装", "缺失依赖", "缺少依赖", "端口", "命令", "下游", "上游",
    "not installed", "module not found", "cannot find module", "no such file",
)
_OOS_CODE_EXTS = {
    ".ts", ".tsx", ".js", ".jsx", ".mjs", ".cjs", ".py", ".css", ".scss", ".less",
    ".html", ".vue", ".svelte", ".json", ".md", ".sql", ".go", ".rs", ".java",
    ".swift", ".kt", ".sh", ".yaml", ".yml", ".toml",
}


def _oos_report_only_mentions_allowed_files(oos_report: str, allowed_files: list[str]) -> list[str]:
    """0-Token 拦截 L3 误报：仅当 BLOCKED_OUT_OF_SCOPE 报告明确提及 ≥1 个源码路径、
    不涉及环境/依赖/命令冲突、且提及的全部文件都已在当前白名单内时，返回这些文件列表。"""
    if not oos_report or not allowed_files:
        return []
    if any(str(p).strip() in ("*", "**", "**/*") for p in allowed_files):
        return []
    low = oos_report.lower()
    if any(kw in low for kw in _OOS_ENV_KEYWORDS):
        return []
    candidates: list[str] = []
    seen: set[str] = set()
    for m in re.finditer(r"(?<![A-Za-z0-9_/@:-])(?:\./)?([A-Za-z0-9_.-]+(?:/[A-Za-z0-9_.-]+)*\.[A-Za-z0-9]{1,8})\b", oos_report):
        raw_p = m.group(1)
        norm = _norm_rel(raw_p)
        ext = Path(norm).suffix.lower()
        if ext not in _OOS_CODE_EXTS:
            continue
        if norm not in seen:
            seen.add(norm)
            candidates.append(norm)
    if not candidates:
        return []
    if all(is_allowed_file(p, allowed_files) for p in candidates):
        return candidates
    return []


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
                with p.open("r", encoding="utf-8", errors="replace") as fh:
                    n = sum(1 for _ in fh)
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


def _collect_downstream_owned_tests(task: dict[str, Any], all_tasks: Optional[list[dict[str, Any]]]) -> dict[str, str]:
    """收集归属于「未完成下游任务（或非前置兄弟任务专属 E2E/集成测试）」的测试文件映射：norm_rel -> owner_task_id。
    排除当前任务自己允许修改的 files，避免前置任务的目录通配验证命令误扫下游测试造成循环死锁。"""
    if not all_tasks:
        return {}
    cur_id = str(task.get("id") or "")
    if not cur_id:
        return {}
    by_id = {str(t.get("id") or ""): t for t in all_tasks if t.get("id")}
    # 1. BFS 计算所有直接或间接依赖 cur_id 的下游未完成任务
    downstream_ids: set[str] = set()
    frontier = [cur_id]
    while frontier:
        parent = frontier.pop(0)
        for other in all_tasks:
            oid = str(other.get("id") or "")
            if not oid or oid == cur_id or oid in downstream_ids or other.get("status") == "done":
                continue
            deps = [str(d) for d in (other.get("depends_on") or [])]
            if parent in deps:
                downstream_ids.add(oid)
                frontier.append(oid)
    # 2. 计算 cur_id 的前置祖先任务（前置任务的测试不应排除）
    ancestor_ids: set[str] = set()
    a_front = [str(d) for d in (task.get("depends_on") or [])]
    while a_front:
        aid = a_front.pop(0)
        if aid in ancestor_ids or aid not in by_id:
            continue
        ancestor_ids.add(aid)
        a_front.extend(str(d) for d in (by_id[aid].get("depends_on") or []))

    cur_allowed = list(task.get("files") or [])
    owned: dict[str, str] = {}
    for other in all_tasks:
        oid = str(other.get("id") or "")
        if not oid or oid == cur_id or other.get("status") == "done" or oid in ancestor_ids:
            continue
        is_downstream = oid in downstream_ids
        for f in (other.get("files") or []):
            rel = _norm_rel(str(f))
            if not rel or "*" in rel or "?" in rel:
                continue
            if not is_test_file(rel):
                continue
            if is_allowed_file(rel, cur_allowed):
                continue
            # 下游任务显式拥有的任何测试文件，或非祖先未完成任务显式拥有的 e2e/integration 测试文件
            low_name = Path(rel).name.lower()
            if is_downstream or any(k in low_name for k in ("e2e", "integration", "end_to_end")):
                owned.setdefault(rel, oid)
    return owned


def _auto_heal_downstream_test_deadlock(
    root: Path, task: dict[str, Any], all_tasks: Optional[list[dict[str, Any]]]
) -> tuple[bool, str]:
    """0-Token 确定性死锁自愈：
    若当前任务的 verify_cmd 使用目录全量发现（`unittest discover -s <dir>` 或 `pytest <dir>`），
    且会扫到归属于下游未完成任务（依赖当前任务）的专属测试文件，自动在当前任务的 verify_cmd 中精准排除该下游测试文件
    （保留当前任务目录内全部其他测试 100% 运行，下游测试交由对应下游任务独立验收），彻底消灭循环死锁！"""
    verify_cmd = str(task.get("verify_cmd") or "").strip()
    if not verify_cmd or not all_tasks:
        return False, ""
    downstream_tests = _collect_downstream_owned_tests(task, all_tasks)
    if not downstream_tests:
        return False, ""

    # 按 && 拆分保留连接符（仅安全改写含 unittest discover 或目录级 pytest 的单段）
    parts = re.split(r"(\s*&&\s*)", verify_cmd)
    cur_cwd = root
    changed_notes: list[str] = []
    healed = False

    for idx in range(0, len(parts), 2):
        seg = parts[idx].strip()
        if not seg:
            continue
        cd_m = re.match(r"^cd\s+([^\s]+)$", seg)
        if cd_m:
            cand = (cur_cwd / cd_m.group(1).strip("\"'")).resolve()
            if cand.is_dir():
                cur_cwd = cand
            continue

        # Case A: python -m unittest discover -s <dir> [-p <pattern>] [-v]
        u_m = re.match(
            r"^(?P<py>\S+)\s+-m\s+unittest\s+discover\b(?P<args>.*)$",
            seg,
        )
        if u_m:
            py_bin = u_m.group("py")
            raw_args = u_m.group("args") or ""
            try:
                toks = shlex.split(raw_args)
            except Exception:
                toks = raw_args.split()
            start_dir = "."
            pattern = "test*.py"
            verbose = False
            i = 0
            while i < len(toks):
                tk = toks[i]
                if tk in ("-s", "--start-directory") and i + 1 < len(toks):
                    start_dir = toks[i + 1]
                    i += 2
                    continue
                if tk in ("-p", "--pattern") and i + 1 < len(toks):
                    pattern = toks[i + 1]
                    i += 2
                    continue
                if tk in ("-v", "--verbose"):
                    verbose = True
                i += 1
            scan_dir = (cur_cwd / start_dir).resolve()
            if scan_dir.is_dir():
                matched_files = sorted(
                    p for p in scan_dir.rglob("*")
                    if p.is_file() and fnmatch.fnmatch(p.name, pattern)
                )
                excluded: list[tuple[str, str]] = []
                kept: list[str] = []
                for mp in matched_files:
                    try:
                        rel_root = _norm_rel(mp.relative_to(root.resolve()).as_posix())
                        rel_cwd = mp.relative_to(cur_cwd.resolve()).as_posix()
                    except Exception:
                        continue
                    if rel_root in downstream_tests:
                        excluded.append((rel_root, downstream_tests[rel_root]))
                    else:
                        kept.append(rel_cwd)
                if excluded and kept:
                    v_flag = " -v" if verbose else ""
                    new_seg = f"{py_bin} -m unittest " + " ".join(shlex.quote(k) for k in kept) + v_flag
                    parts[idx] = new_seg
                    healed = True
                    ex_desc = "、".join(f"{r}(归属 {tid})" for r, tid in excluded)
                    changed_notes.append(
                        f"自动将 `unittest discover -s {start_dir}` 精确展开为本任务 {len(kept)} 个单测文件，排除下游任务测试：{ex_desc}"
                    )
                    continue

        # Case B: pytest [flags] [<dir>]（目录级或整仓运行，且尚未 --ignore 该下游测试）
        if re.search(r"(?:^|\s)(?:\S*pytest)\b", seg):
            try:
                toks = shlex.split(seg)
            except Exception:
                toks = seg.split()
            target_dirs: list[Path] = []
            has_explicit_file = False
            for tk in toks[1:]:
                if tk.startswith("-"):
                    continue
                cand = (cur_cwd / tk).resolve()
                if cand.is_file():
                    has_explicit_file = True
                elif cand.is_dir():
                    target_dirs.append(cand)
            if not has_explicit_file:
                if not target_dirs:
                    target_dirs = [cur_cwd.resolve()]
                to_ignore: list[tuple[str, str, str]] = []
                for rel_root, owner_id in sorted(downstream_tests.items()):
                    abs_f = (root / rel_root).resolve()
                    if not abs_f.is_file():
                        continue
                    if any(td == abs_f.parent or td in abs_f.parents for td in target_dirs):
                        try:
                            rel_cwd = abs_f.relative_to(cur_cwd.resolve()).as_posix()
                        except Exception:
                            rel_cwd = rel_root
                        if f"--ignore={rel_cwd}" not in seg and f"--ignore={rel_root}" not in seg:
                            to_ignore.append((rel_root, rel_cwd, owner_id))
                if to_ignore:
                    ign_flags = " ".join(f"--ignore={shlex.quote(rc)}" for _, rc, _ in to_ignore)
                    parts[idx] = f"{seg} {ign_flags}"
                    healed = True
                    ex_desc = "、".join(f"{rr}(归属 {oid})" for rr, _, oid in to_ignore)
                    changed_notes.append(f"为目录级 pytest 自动追加 `--ignore` 排除下游任务测试：{ex_desc}")

    if not healed:
        return False, ""
    new_cmd = "".join(parts)
    task["verify_cmd"] = new_cmd
    return True, "；".join(changed_notes)


def preflight_task_feasibility(
    root: Path,
    task: dict[str, Any],
    cfg: Optional[dict[str, Any]] = None,
    all_tasks: Optional[list[dict[str, Any]]] = None,
) -> list[dict[str, str]]:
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

    # 7. verify_cmd 含裸后台 `&` 启动服务（极易占住 stdout 管道卡死 90s 超时或与本机 8765/8000 端口冲突）
    has_bare_bg = bool(re.search(r"(?<![>&])&(?![>&])", verify_cmd))
    if has_bare_bg and any(k in verify_cmd.lower() for k in ("server", "uvicorn", "flask", "vite", "http.server", "sleep ", "curl ", "kill %")):
        findings.append({
            "code": "unsafe_background_verify_cmd",
            "detail": (
                f"verify_cmd `{verify_cmd}` 包含裸后台 `&` 启动服务并 curl/kill，极易占住管道触发 90s 超时或与本机端口（如 8765）冲突；"
                "请改为无端口冲突的静态断言（如 grep / node --check）或 unittest/pytest 测试命令"
            ),
        })

    # 8. 检测 verify_cmd 是否仍直接显式引用了归属下游未完成任务的测试文件（例如未通过 discover 自动排除的显式测试路径）
    if all_tasks and verify_cmd:
        ds_tests = _collect_downstream_owned_tests(task, all_tasks)
        for rel_t, owner_id in ds_tests.items():
            if rel_t in verify_cmd or Path(rel_t).name in verify_cmd:
                if f"--ignore={rel_t}" not in verify_cmd and f"--ignore={Path(rel_t).name}" not in verify_cmd:
                    findings.append({
                        "code": "downstream_test_deadlock",
                        "detail": (
                            f"verify_cmd 引用了归属于下游未完成任务 [{owner_id}] 的测试文件 `{rel_t}`，"
                            f"会形成循环死锁（[{owner_id}] 尚未执行，而本任务白名单不含该测试依赖的下游文件）"
                        ),
                    })

    return findings


def classify_failure(feedback: str) -> str:
    """区分环境/编排阻塞、确定性报错和跨文件设计问题，避免只按次数浪费模型调用。"""
    text = (feedback or "").lower()
    if any(p in text for p in (
        "econnrefused", "eaddrinuse", "address already in use", "errno 48", "errno 98",
        "invalid api key", "unauthorized", "rate limit", "connection timed out", "network unreachable",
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
            existing_allowed = {str(x).strip() for x in (task.get("files") or [])}
            existing_parents = {Path(x).parent.as_posix() for x in existing_allowed if x and "*" not in x}
            newly_added_count = 0
            for f in files_val:
                fs = f.strip()
                p = Path(fs)
                if fs in ("*", "**", "**/*", "") or p.is_absolute() or ".." in p.parts or fs.startswith(("~", "/")):
                    errors.append(f"task_patch.files 含非法路径 `{f}`（禁止绝对路径、全局通配与越界路径）")
                    continue
                if any(part in (".ai", ".git", "node_modules") for part in p.parts) or p.name in (".env", "package-lock.json"):
                    errors.append(f"task_patch.files 含受保护禁区路径 `{f}`")
                    continue
                if fs not in existing_allowed:
                    newly_added_count += 1
                    # 允许增补已存在文件，也允许在「已存在的仓库目录」内增补任务明确需要新建的文件（如缺失的组件/测试文件）
                    if "*" in fs or "?" in fs:
                        base_dir = Path(re.split(r"[*?]", fs, maxsplit=1)[0]).parent
                        if not (root / base_dir).is_dir():
                            errors.append(f"task_patch.files 通配路径 `{f}` 所在目录不存在")
                    elif not (root / fs).is_file():
                        parent_ok = (root / p.parent).is_dir() or (p.parent.as_posix() in existing_parents)
                        if not parent_ok:
                            errors.append(f"task_patch.files 引用不存在的文件且其父目录 `{p.parent.as_posix()}` 也不存在：`{f}`")
            if newly_added_count > 6:
                errors.append(f"task_patch.files 单次新增文件过多（{newly_added_count} > 6），疑似需拆分任务或人工确认")
    verify_val = patch.get("verify_cmd")
    if verify_val is not None and (
        not isinstance(verify_val, str) or not verify_val.strip() or len(verify_val) > 1200 or "\n" in verify_val
    ):
        errors.append("task_patch.verify_cmd 必须是单行非空字符串（≤1200 字符）")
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


def run_coordinator(
    root: Path,
    cfg: dict[str, Any],
    task: dict[str, Any],
    issue_text: str,
    detail: str = "",
    all_tasks: Optional[list[dict[str, Any]]] = None,
) -> dict[str, Any]:
    """【环境／编排协调员】只在确定性检查或 L3 白名单冲突上报时调用；复用独立终审会话（final_review_cmd），不调用 L1。
    只诊断与调整任务编排，绝不修改业务代码；调用失败/超时/非法 JSON 一律返回 human_needed，绝不擅自放行。"""
    model_feedback = feedback_for_model(root, task, issue_text)
    task_brief = {
        "id": task.get("id"),
        "title": task.get("title"),
        "criteria": task.get("criteria"),
        "files": task.get("files"),
        "verify_cmd": task.get("verify_cmd"),
        "lint_cmd": task.get("lint_cmd"),
        "depends_on": task.get("depends_on", []),
    }
    siblings_block = ""
    if all_tasks:
        sib_lines = [
            f"- [{ot.get('id')}] ({ot.get('status', 'todo')}) deps={ot.get('depends_on', [])} files={ot.get('files', [])[:4]} | {str(ot.get('title') or '')[:45]}"
            for ot in all_tasks
            if str(ot.get("id") or "") != str(task.get("id") or "") and ot.get("status") != "done"
        ]
        if sib_lines:
            siblings_block = "\n[同项目其他未完成任务（用于识别下游任务专属测试/文件归属，避免循环死锁）]\n" + "\n".join(sib_lines[:18]) + "\n"
    prompt = f"""你是环境／编排协调员（Coordinator）。执行层在任务推进中遇到疑似环境/编排/白名单冲突问题，请你只做**诊断和任务编排调整**，严禁编写或修改任何业务代码，严禁调用 L1。

[当前任务编排]
{json.dumps(task_brief, ensure_ascii=False, indent=1)}
{siblings_block}
[待诊断问题（完整日志已落盘，这里默认只有摘要与文件路径）]
{model_feedback}

[铁律]
1. 只允许调整任务编排字段：criteria（验收口径）、verify_cmd（验收命令）、files（允许修改的文件清单）；task_patch 中绝不允许出现任何业务源码。
2. 若当前任务的 verify_cmd 扫到了归属于其他未完成下游任务的测试文件（例如 `unittest discover` 扫到下游 E2E 测试），可通过 `task_patch.verify_cmd` 精确列出当前任务自己的测试文件或用 `--ignore` 排除下游测试，同时保留当前任务自己的全部单测。
3. 若根因确实在 1~6 个直接关联文件被遗漏在 `files` 外（包括已存在的接线文件，或验收标准明确要求在**已有目录内新建**的组件/测试文件），可在 `task_patch.files` 中增补（须保留原 `files`，禁止修改 `.ai/`/`.env`）；但若需要新增第三方依赖、修改产品需求、或大范围改动无关业务模块，必须 action="human_needed"。
4. 绝不允许为了让任务通过而删除断言、降低验收标准或跳过 R/Kimi 审查；绝不允许修改 status/retries/skip_review，也不允许把任务标记为 done。
5. 若判断其实是当前白名单内就能修的普通代码缺陷，kind="code" 且 action="retry_l3"、task_patch 为空。

只输出一个合法 JSON 对象（不要输出任何其他文字）：
{{"kind": "code|environment|task_conflict|test_conflict|too_large|uncertain",
  "action": "retry_l3|update_task|retry_gate|human_needed",
  "summary": "简短根因",
  "evidence": ["实际检查证据"],
  "task_patch": {{}},
  "resume_stage": "gates|r_review|l2_review"}}"""
    code, out, err, _ = run_l2_cli(
        cfg, prompt, cwd=root, role="Coordinator",
        task_id=str(task.get("id") or "-"), detail=detail or "协调员诊断环境/编排问题",
        expect_json="dict", cmd_override=cfg["final_review_cmd"],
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
    is_custom = bool(cfg.get("l3_custom"))
    if prefer_standard_l3:
        if is_custom:
            std_cmd = list(cfg.get("l3_retry_cmd") or cfg["l3_cmd"])
        else:
            std_cmd = list(cfg.get("l3_deepseek_cmd") or cfg.get("l3_retry_cmd") or cfg["l3_cmd"])
        return std_cmd, "L3-fix", True
    deepseek_threshold = {"local": 2, "hybrid": 1, "cloud": 0}.get(mode, 1)
    kimi_threshold = {"local": 4, "hybrid": 3, "cloud": 3}.get(mode, 3)
    category = classify_failure(feedback or "")
    if failures >= kimi_threshold:
        return list(cfg.get("l3_kimi_cmd") or DEFAULT_CONFIG["l3_kimi_cmd"]), "L3-kimi", True
    if is_custom:
        if failures == 0:
            return list(cfg["l3_cmd"]), "L3-code", False
        return list(cfg.get("l3_retry_cmd") or cfg["l3_cmd"]), "L3-fix", True
    if mode == "cloud" and failures == 0:
        return list(cfg.get("l3_deepseek_cmd") or cfg["l3_cmd"]), "L3-code", False
    if category == "architecture" or (failures >= 1 and is_syntax_or_export_error(feedback or "")):
        selected = (list(cfg.get("l3_deepseek_cmd") or cfg.get("l3_retry_cmd") or DEFAULT_CONFIG["l3_cmd"]), "L3-fix", True)
    elif category == "deterministic" and mode in ("local", "hybrid") and failures < 2:
        selected = (list(cfg.get("l3_local_cmd") or cfg["l3_cmd"]), "L3-code", False)
    elif failures >= deepseek_threshold:
        selected = (list(cfg.get("l3_deepseek_cmd") or cfg.get("l3_retry_cmd") or DEFAULT_CONFIG["l3_cmd"]), "L3-fix", True)
    else:
        selected = (list(cfg.get("l3_local_cmd") or cfg["l3_cmd"]), "L3-code", False)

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


def _extract_file_skeleton(path: Path) -> tuple[int, list[str]]:
    """0-Token 本地快速提取单文件的总行数与核心类/函数/组件行号索引，帮助 L3 第 1 步直达目标行号。"""
    try:
        raw = path.read_text(encoding="utf-8", errors="replace")
    except Exception:
        return 0, []
    lines = raw.splitlines()
    total = len(lines)
    if total == 0:
        return 0, []
    suffix = path.suffix.lower()
    symbols: list[str] = []

    if suffix == ".py":
        try:
            tree = ast.parse(raw)
            for node in tree.body:
                if isinstance(node, ast.ClassDef):
                    methods = [
                        f"{m.name}(L{m.lineno})"
                        for m in node.body
                        if isinstance(m, (ast.FunctionDef, ast.AsyncFunctionDef))
                    ][:8]
                    m_txt = f"[{', '.join(methods)}]" if methods else ""
                    symbols.append(f"class {node.name}(L{node.lineno}){m_txt}")
                elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    end_l = getattr(node, "end_lineno", None)
                    span = f"L{node.lineno}-{end_l}" if end_l and end_l > node.lineno else f"L{node.lineno}"
                    symbols.append(f"{node.name}({span})")
        except SyntaxError:
            for idx, ln in enumerate(lines, 1):
                m = re.match(r"^(class\s+\w+|(?:async\s+)?def\s+\w+)", ln)
                if m:
                    symbols.append(f"{m.group(1)}(L{idx})")
    elif suffix == ".vue":
        in_script = False
        for idx, ln in enumerate(lines, 1):
            st = ln.strip()
            if st.startswith("<template"):
                symbols.append(f"<template>(L{idx})")
            elif st.startswith("<script"):
                in_script = True
                symbols.append(f"<script>(L{idx})")
            elif st.startswith("</script"):
                in_script = False
            elif st.startswith("<style"):
                symbols.append(f"<style>(L{idx})")
            elif in_script:
                m = re.match(r"^(?:export\s+)?(?:async\s+)?function\s+(\w+)|^(?:export\s+)?const\s+(\w+)\s*=\s*(?:async\s*\(|computed\(|ref\(|reactive\(|watch\()", st)
                if m:
                    name = m.group(1) or m.group(2)
                    symbols.append(f"{name}(L{idx})")
    elif suffix in (".js", ".mjs", ".cjs", ".ts", ".tsx", ".jsx"):
        for idx, ln in enumerate(lines, 1):
            m = re.match(
                r"^(?:export\s+(?:default\s+)?)?(?:(?:async\s+)?function\s+(\w+)|class\s+(\w+)|(?:const|let)\s+(\w+)\s*=\s*(?:async\s*)?(?:\([^)]*\)|[a-zA-Z0-9_]+)\s*=>|(?:interface|type)\s+(\w+))",
                ln.strip(),
            )
            if m:
                name = next((g for g in m.groups() if g), "")
                if name:
                    symbols.append(f"{name}(L{idx})")
    elif suffix in (".html", ".htm"):
        for idx, ln in enumerate(lines, 1):
            st = ln.strip().lower()
            if st.startswith("<style") or st.startswith("<script") or st.startswith("<header") or st.startswith("<main"):
                tag = st.split()[0].rstrip(">") + ">"
                symbols.append(f"{tag}(L{idx})")
            else:
                m = re.match(r"^(?:async\s+)?function\s+(\w+)\s*\(", ln.strip())
                if m:
                    symbols.append(f"fn {m.group(1)}(L{idx})")

    return total, symbols


def build_code_skeleton_index(
    root: Path,
    task: dict[str, Any],
    max_chars: int = 1200,
    only_paths: Optional[list[str]] = None,
    min_lines_for_symbols: int = 40,
) -> str:
    """0-Token 扫描任务目标文件与参考文件，生成紧凑的函数/组件行号索引，砍掉 L3 前 10~15 步盲目 grep/sed。"""
    candidates: list[str] = []
    raw_list = only_paths if only_paths is not None else (list(task.get("files") or []) + list(task.get("context_files") or []))
    seen: set[str] = set()
    for raw in raw_list:
        rel = _norm_rel(str(raw or "").strip())
        if not rel or rel in seen or rel.endswith("/") or any(ch in rel for ch in ("*", "?", "[")):
            continue
        seen.add(rel)
        candidates.append(rel)
        if len(candidates) >= 8:
            break

    rows: list[str] = []
    used = 0
    for rel in candidates:
        p = root / rel
        if not p.is_file():
            continue
        try:
            if p.stat().st_size > 1_500_000:
                continue
        except OSError:
            continue
        total, syms = _extract_file_skeleton(p)
        if total <= 0:
            continue
        if total >= min_lines_for_symbols and syms:
            sym_txt = ", ".join(syms[:16]) + (f" …(+{len(syms) - 16})" if len(syms) > 16 else "")
            line = f"- {rel} ({total}行): {sym_txt}"
        else:
            line = f"- {rel} ({total}行)"
        if used + len(line) + 1 > max_chars:
            if not rows:
                rows.append(line[:max_chars])
            break
        rows.append(line)
        used += len(line) + 1
    if not rows:
        return ""
    return "[🗺 目标文件行号索引（0-Token 预扫，直接按行号精准读改，勿重复 wc -l / grep 摸目录）]\n" + "\n".join(rows) + "\n"


def extract_error_code_context(
    root: Path,
    feedback: str,
    candidate_files: Optional[list[str]] = None,
    radius: int = 20,
    max_chars: int = 2200,
) -> str:
    """0-Token 自动从报错/堆栈/R 审查意见中提取精确的「文件路径 + 行号」，直接摘录出错行前后 ±20 行代码贴给 L3-fix，
    让 L3 第 1 步直接看清报错现场并动刀，砍掉 3~5 步盲目 sed/read_file 滚雪球。
    """
    if not feedback or not feedback.strip():
        return ""
    root_res = root.resolve()
    known_rel: list[str] = []
    for f in (candidate_files or []):
        nr = _norm_rel(str(f or "").strip())
        if nr and "*" not in nr and (root / nr).is_file():
            known_rel.append(nr)

    hits: list[tuple[str, int]] = []
    seen_hits: set[tuple[str, int]] = set()

    def _add_hit(raw_path: str, line_no: int) -> None:
        if line_no <= 0:
            return
        raw_path = raw_path.strip().strip('"\'`()[]')
        if not raw_path or any(bad in raw_path for bad in (".venv/", "site-packages/", "node_modules/", ".ai/", "/Library/")):
            return
        p = Path(raw_path)
        resolved: Optional[Path] = None
        if p.is_absolute():
            try:
                p_res = p.resolve()
                if root_res in p_res.parents and p_res.is_file():
                    resolved = p_res
            except Exception:
                pass
        else:
            cand = (root / _norm_rel(raw_path))
            if cand.is_file():
                resolved = cand.resolve()
            else:
                # 尝试按文件名匹配白名单/已改文件
                base = Path(raw_path).name
                for kr in known_rel:
                    if Path(kr).name == base and (root / kr).is_file():
                        resolved = (root / kr).resolve()
                        break
        if not resolved:
            return
        try:
            rel = resolved.relative_to(root_res).as_posix()
        except Exception:
            return
        key = (rel, line_no // 15)  # 同文件 15 行内合并为一个窗口
        if key not in seen_hits:
            seen_hits.add(key)
            hits.append((rel, line_no))

    # 1. Python traceback: File "/abs/or/rel/path.py", line 235
    for m in re.finditer(r'File\s+"([^"]+\.(?:py|js|ts|tsx|jsx|vue|mjs))",\s+line\s+(\d+)', feedback):
        _add_hit(m.group(1), int(m.group(2)))
    # 2. Generic path:line (pytest / node / tsc / vite / R review)
    for m in re.finditer(r'([A-Za-z0-9_./-]+\.(?:py|js|mjs|ts|tsx|jsx|vue|html|css)):(\d+)', feedback):
        _add_hit(m.group(1), int(m.group(2)))
    # 3. Chinese reference: foo.py 第 123 行
    for m in re.finditer(r'([A-Za-z0-9_./-]+\.(?:py|js|mjs|ts|tsx|jsx|vue))\s*(?:第\s*|line\s+)(\d+)\s*行?', feedback, re.I):
        _add_hit(m.group(1), int(m.group(2)))

    if not hits:
        return ""

    # 优先保留靠近堆栈末尾（最直接报错点）的最多 3 处位置
    selected = hits[-3:]
    blocks: list[str] = []
    used = 0
    for rel, lno in selected:
        p = root / rel
        try:
            lines = p.read_text(encoding="utf-8", errors="replace").splitlines()
        except Exception:
            continue
        if not lines:
            continue
        s = max(1, lno - radius)
        e = min(len(lines), lno + radius)
        snippet_lines = [
            f"{'>>>' if i == lno else '   '} L{i}: {lines[i - 1][:160]}"
            for i in range(s, e + 1)
        ]
        blk = f"--- {rel} (报错行 L{lno} 周边 L{s}-L{e}) ---\n" + "\n".join(snippet_lines)
        if used + len(blk) + 2 > max_chars:
            rem = max_chars - used
            if rem > 260:
                blocks.append(blk[:rem] + "\n... (已截断)")
            break
        blocks.append(blk)
        used += len(blk) + 2

    if not blocks:
        return ""
    return "[🎯 报错行号现场代码（0-Token 自动摘录，可直接据此定位动刀，无需再花步数 sed）]\n" + "\n\n".join(blocks) + "\n"


def _build_l3_self_test_instruction(task: dict[str, Any]) -> str:
    """区分目标单测与全量回归，并按实际测试框架给出精简输出参数（pytest 用 -q --tb=short，vitest 用 --reporter=dot）。"""
    vcmd = str(task.get("verify_cmd") or "").strip()
    vlow = vcmd.lower()
    files = [str(f) for f in (task.get("files") or [])]
    test_files = [f for f in files if is_test_file(f)]
    py_tests = [f for f in test_files if f.endswith(".py")]
    is_full_pytest = bool(
        "pytest" in vlow
        and py_tests
        and not any(Path(f).name in vcmd for f in py_tests)
    )
    if is_full_pytest:
        short_paths = [re.sub(r"^backend/", "", f) for f in py_tests[:3]]
        return (
            f"自测只跑本任务目标单测（`{' '.join(short_paths)}` 加 `-q --tb=short`，严禁 `-vv` 刷屏成功日志）；"
            "**严禁在对话内跑全量 `pytest`**（你退出后本地门禁会自动跑全量回归），目标单测全绿后立刻结束，无需再跑 `git status` / `py_compile`。"
        )
    if "vitest" in vlow or any(f.endswith((".ts", ".tsx", ".js", ".jsx", ".mjs")) for f in files) and "pytest" not in vlow:
        return f"自测聚焦本任务目标用例（vitest 请用 `--reporter=dot` 保持输出精简，不要传 `-q`），通过后跑 1 次 `{vcmd}` 全绿立刻结束，无需再跑 `git status`。"
    if "pytest" in vlow or any(f.endswith(".py") for f in files):
        return f"自测聚焦本任务目标用例（pytest 务必加 `-q --tb=short` 精简输出，避免刷屏成功日志），通过后跑 1 次 `{vcmd}` 全绿立刻结束，无需再跑 `git status`。"
    return f"自测聚焦本任务目标用例（保持输出精简），通过后跑 1 次 `{vcmd}` 全绿立刻结束，无需再跑 `git status`。"


def _missing_target_files(root: Path, task: dict[str, Any]) -> list[str]:
    """返回任务白名单中尚未在仓库创建的明确目标文件（跳过通配符和目录前缀），用于判断第 1 轮是否未写完。"""
    missing: list[str] = []
    for raw in task.get("files") or []:
        rel = _norm_rel(str(raw).strip())
        if not rel or rel.endswith("/") or any(ch in rel for ch in ("*", "?", "[")):
            continue
        if not (root / rel).exists():
            missing.append(rel)
    return missing


def _prepare_task_verify_context(root: Path, task: dict[str, Any]) -> tuple[list[str], str, dict[str, Any], str]:
    """L3 编码与 L2 亲自接管共用的单源任务验收命令组装器（彻底消灭改 L3 漏 L2 的复制粘贴隐患）：
    返回 (task_files_list, eff_task_vcmd, task_for_prompt, self_test_rule)。"""
    task_files_list = [str(f) for f in (task.get("files") or [])]
    raw_task_vcmd = str(task.get("verify_cmd") or "")
    target_pairs = [(" M", f) for f in task_files_list if f and not any(ch in f for ch in ("*", "?", "["))]
    eff_task_vcmd, _ = _scope_verify_cmd_lint_parts(root, raw_task_vcmd, target_pairs, allow_missing=True)
    task_for_prompt = task if eff_task_vcmd == raw_task_vcmd else {**task, "verify_cmd": eff_task_vcmd}
    self_test_rule = _build_l3_self_test_instruction(task_for_prompt)
    return task_files_list, eff_task_vcmd, task_for_prompt, self_test_rule


def l3_code(
    root: Path,
    cfg: dict[str, Any],
    task: dict[str, Any],
    feedback: Optional[str],
    l2_plan: Optional[str] = None,
    prefer_standard_l3: bool = False,
    surgical_diagnosis: Optional[str] = None,
    prev_incomplete: bool = False,
    all_tasks: Optional[list[dict[str, Any]]] = None,
) -> tuple[bool, str, str]:
    paths = ai_paths(root)
    existing_changed = get_changed_files(root)
    missing_targets = _missing_target_files(root, task)
    is_surgical_fix = bool(surgical_diagnosis and surgical_diagnosis.strip())
    # 精确三分流：
    # 1) 已有代码改动且不缺新建目标文件、且上轮未撞步数 -> 极简纯修错（is_incremental_fix）；
    # 2) 已有代码改动且不缺新建目标文件、但上轮撞步数（prev_incomplete）-> 精简续修 + 保留完整验收标准与设计契约（is_max_steps_resume，绝不漏需求、也不重灌 4500 字通用规范）；
    # 3) 首轮 / 零改动 / 缺新建目标文件 -> 完整 L3-code 提示词。
    has_written_targets = bool(existing_changed) and not bool(missing_targets)
    is_max_steps_resume = (not is_surgical_fix) and bool(feedback or l2_plan) and has_written_targets and bool(prev_incomplete)
    is_incremental_fix = is_surgical_fix or (bool(feedback or l2_plan) and has_written_targets and not prev_incomplete)
    use_lean_prompt = is_incremental_fix or is_max_steps_resume
    hist = task.get("attempt_history") or []
    last_stage = str(hist[-1].get("stage") or "") if hist else ""
    model_feedback = feedback_for_model(root, task, feedback) if feedback else ""
    base_max_steps = int(cfg.get("l3_max_steps", 60))
    if use_lean_prompt:
        max_steps = min(base_max_steps, max(12, int(cfg.get("l3_retry_max_steps", 40))))
        edit_deadline = min(8, max(4, max_steps // 4))
        read_budget = max(3, edit_deadline - 1)
    else:
        max_steps = base_max_steps
        edit_deadline = min(20, max(8, max_steps // 4))
        read_budget = max(5, edit_deadline - 2)

    tasks_for_css_check = all_tasks
    if tasks_for_css_check is None and not use_lean_prompt and paths["tasks"].exists():
        try:
            raw_tasks = json.loads(paths["tasks"].read_text(encoding="utf-8"))
            if isinstance(raw_tasks, list):
                tasks_for_css_check = raw_tasks
        except Exception:
            tasks_for_css_check = None
    defer_css = (not use_lean_prompt) and _task_has_pending_downstream_css(task, tasks_for_css_check)

    task_files_list = [str(f) for f in (task.get("files") or [])]
    touches_ui = any(Path(f).suffix.lower() in (_UI_COMPONENT_EXTS | _UI_STYLE_EXTS) for f in task_files_list)
    spec_text = "" if use_lean_prompt else (paths["spec"].read_text(encoding="utf-8") if paths["spec"].exists() else "")
    hard_rules = "" if use_lean_prompt else extract_hard_rules(
        spec_text,
        min(900, int(cfg.get("spec_hard_rules_max_chars", 900))),
        mode="ui" if touches_ui else "review",
    )
    memory = "" if use_lean_prompt else load_memory(root, max_chars=min(900, int(cfg.get("memory_max_chars", 900))), task=task)
    memory_block = f"[项目避坑铁律]\n{memory}\n" if memory else ""
    skill_rules = "" if use_lean_prompt else load_role_playbooks(
        "l3",
        task=task,
        stacks=cfg.get("stacks", []),
        is_retry=bool(feedback),
        max_chars=1100,
        defer_css_to_downstream=defer_css,
    )
    skill_block = f"[本任务专项技能规范]\n{skill_rules}\n" if skill_rules else ""
    ledger = "" if use_lean_prompt else format_attempt_ledger(hist, exclude_latest=bool(feedback))

    impl_steps = [] if use_lean_prompt else (task.get("implementation_steps") or [])
    impl_steps_block = ""
    if impl_steps:
        impl_steps_block = "- 推荐实现步骤：\n" + "\n".join(f"  {s}" for s in impl_steps) + "\n"

    task_files_list, eff_task_vcmd, task_for_prompt, self_test_rule = _prepare_task_verify_context(root, task)
    error_ctx_block = (
        extract_error_code_context(
            root,
            f"{surgical_diagnosis or ''}\n{model_feedback or ''}",
            candidate_files=[rel for _, rel in existing_changed] + list(task.get("files") or []),
            max_chars=2200,
        )
        if use_lean_prompt
        else ""
    )
    skeleton_block = (
        build_code_skeleton_index(root, task, max_chars=450, only_paths=[rel for _, rel in existing_changed[:5]], min_lines_for_symbols=250)
        if use_lean_prompt
        else build_code_skeleton_index(root, task, max_chars=1200)
    )
    big_files_note = big_file_hint(root, task, int(cfg.get("big_file_lines", 1500)))
    big_inline = ""
    if big_files_note:
        big_m = re.search(r"涉及大文件：([^。]+)", big_files_note)
        if big_m:
            big_inline = f"（含大文件：{big_m.group(1)}）"

    l3_exec_cmd, l3_role_label, is_cloud_retry = select_l3_cmd(
        cfg, task, feedback, prefer_standard_l3=prefer_standard_l3
    )

    if is_surgical_fix:
        # 熔断后自动/手动带诊断续跑：极简纯修错提示词（不重灌全量蓝图、Playbook、实现步骤与旧历史账本，大幅省 Token！）
        _, diff_stat, _ = sh(["git", "diff", "--stat"], cwd=root)
        changed_preview = ", ".join(rel for _, rel in existing_changed[:8]) or "（尚未产生改动）"
        diag_clean = (surgical_diagnosis or "").strip()[:1800]
        err_clean = (model_feedback or "").strip()
        if diag_clean and diag_clean[:80] in err_clean:
            err_clean = ""
        err_section = f"\n\n[🚨 最后一次报错现场]\n{err_clean[:1200]}" if err_clean else ""
        prompt = f"""你是精准排错工程师（熔断诊断定点修错模式）。
工作区已保留上一轮全部改动，**严禁推倒重写、严禁通读无关文件，只按下方根因诊断精准修掉报错并跑通验收！**

[🚨 熔断根因诊断与精准修复指引]
{diag_clean}{err_section}

[⚡ 极简修错边界 · 共 {max_steps} 步]
- 仓库绝对根目录（严禁 `cd /app` 或 `cd ~`）：{root}
- 任务：[{task['id']}] {task['title']}
- 当前已改文件：{changed_preview}
{f"- 改动统计：{chr(10)}{diff_stat.strip()[:300]}{chr(10)}" if diff_stat.strip() else ""}- 允许修改的文件（严禁改其他文件）：{task['files']}
- 验收命令：{task_for_prompt['verify_cmd']}
- 第 1~{read_budget} 步按诊断定位报错行号，第 {edit_deadline} 步前直接 `edit_file`/`apply_patch` 修根因；除报错指定的 `failures/*.log` 外严禁翻 `.ai/`；严禁用 `python - <<'PY'` 反复改文件。
- {self_test_rule}{f"{chr(10)}{chr(10)}{error_ctx_block.strip()}" if error_ctx_block else ""}"""
    elif is_incremental_fix or is_max_steps_resume:
        _, diff_stat, _ = sh(["git", "diff", "--stat"], cwd=root)
        changed_preview = ", ".join(rel for _, rel in existing_changed[:8])
        # 第 2 轮+ 极简纯修错 / 撞步数精简续修模式：
        # 不重灌 4500 字通用蓝图/Playbook/避坑长文与旧历史账本；
        # 若上轮因撞步数提前结束（is_max_steps_resume），强制保留完整验收标准 + 设计契约防漏需求！
        top_fix_parts: list[str] = []
        if l2_plan and l2_plan.strip():
            top_fix_parts.append(f"[📋 上级指定的精准修复方案（请严格按此执行）]\n{l2_plan.strip()}")
        if model_feedback:
            repeat_verify = len(hist) >= 2 and hist[-1].get("stage") == "verify" and hist[-1].get("sig") and hist[-1].get("sig") == hist[-2].get("sig")
            if repeat_verify:
                top_fix_parts.append("[🚨 强制止损：连续倒在相同验证错误，严禁原样重提！第一步直接定位报错行号修根因并亲跑验收确认全绿]")
            top_fix_parts.append(f"[🚨 本轮首要任务：必须修复以下打回 / 报错]\n{model_feedback}")
        top_fix_block = "\n\n".join(top_fix_parts)
        if is_max_steps_resume:
            spec_exc = str(task.get("spec_excerpt") or "").strip()
            spec_part = f"\n- 详细设计与接口契约：{spec_exc}" if spec_exc else ""
            l2_criteria_block = (
                f"\n\n[🎯 上轮撞步数续修必核（请核对是否有未补完功能，严禁遗漏需求）]\n"
                f"- 完整验收标准：{str(task.get('criteria') or '')}{spec_part}"
            )
            role_lead = (
                "你是精准排错与续修工程师（撞步数精简续修模式）。"
                "上一轮已修改目标文件并保留在工作区，但因达到步数上限提前中止；"
                "**严禁推倒重写已完成部分、严禁通读无关文件**，请结合下方报错与完整验收标准补齐缺口并跑通验收！"
            )
        else:
            l2_criteria_block = (
                f"\n\n[验收标准参考（L2 内容验收对齐用）]\n{str(task.get('criteria') or '')[:400]}"
                if last_stage == "l2_review" and task.get("criteria")
                else ""
            )
            role_lead = (
                "你是精准排错工程师（极简纯修错模式）。"
                "工作区已保留上一轮代码，**严禁推倒重写、严禁通读无关文件，只针对下方报错做最小精确修复并跑通验收！**"
            )
        prompt = f"""{role_lead}

{top_fix_block}

[⚡ 极简修错边界 · 共 {max_steps} 步]
- 仓库绝对根目录（严禁 `cd /app` 或 `cd ~`）：{root}
- 任务：[{task['id']}] {task['title']}
- 当前已改文件：{changed_preview}
{f"- 改动统计：{chr(10)}{diff_stat.strip()[:300]}{chr(10)}" if diff_stat.strip() else ""}- 允许修改的文件（严禁改其他文件）：{task['files']}
- 验收命令：{task_for_prompt['verify_cmd']}
- 第 1~{read_budget} 步按报错行号精准定位，第 {edit_deadline} 步前直接 `edit_file`/`apply_patch` 修复（同文件多处改动可用 `edits` 数组 1 步原子完成）；除报错指定的 `failures/*.log` 外严禁翻 `.ai/`；严禁用 `python - <<'PY'` 反复改文件或插 `print()`；后台服务须重定向全部句柄（`nohup <cmd> </dev/null >/tmp/svc.log 2>&1 &`）。
- {self_test_rule}{f"{chr(10)}{chr(10)}{error_ctx_block.strip()}" if error_ctx_block else ""}{f"{chr(10)}{chr(10)}{skeleton_block.strip()}" if skeleton_block else ""}{l2_criteria_block}"""
    else:
        need_bg_svc_hint = bool(
            re.search(
                r"\b(?:uvicorn|fastapi|flask|django|server|express|vite|next|http|service|daemon)\b",
                f"{' '.join(cfg.get('stacks', []))} {task.get('verify_cmd', '')} {' '.join(task_files_list)}",
                re.IGNORECASE,
            )
        )
        bg_svc_line = (
            "- **防后台服务卡死管道**：若需在 shell 启动后台服务（如 uvicorn/vite/node server），**必须重定向全部句柄**（`nohup <cmd> </dev/null >/tmp/svc.log 2>&1 &`），防止占住管道超时。\n"
            if need_bg_svc_hint
            else ""
        )
        budget_block = (
            f"[🚨 硬性步数预算：共 {max_steps} 步{big_inline}，到点强杀]\n"
            "- **第 1~8 步（精准读取）**：优先用内置读/搜文件工具（大文件按 200~260 行分片读取，严禁碎片化几十次小切片或 `git log`/`git show` 考古；除报错指定的 `failures/*.log` 外严禁翻 `.ai/`）。\n"
            "- **第 10 步前必须动刀或收口**：看清签名后立刻用内置文件编辑工具落地代码与测试（同文件多处改动尽量合并 1 步完成；严禁用 `python - <<'PY'` 反复改文件、插临时 `print()` 或建 `*.tmp.*`）。若核查类任务实测已 100% 达标且零缺口，直接停工具回复结论并注明 `NO_CHANGES_NEEDED`；若验收报错根因完全在白名单外（如归属下游任务的文件/测试），立即停工具并回复 `BLOCKED_OUT_OF_SCOPE: <根因与冲突文件路径>`。\n"
            f"{bg_svc_line}"
            f"- **高效自测**：{self_test_rule}"
        )
        lead_fix = ""
        if existing_changed and (prev_incomplete or missing_targets):
            changed_preview = ", ".join(rel for _, rel in existing_changed[:8])
            miss_txt = f"；尚未创建的目标文件：{missing_targets}" if missing_targets else ""
            lead_fix += (
                f"\n[⚠️ 上一轮未写完/中断续写提示]\n"
                f"工作区已保留部分改动（{changed_preview}）{miss_txt}。请基于现有代码继续补齐剩余功能与测试，**不要推倒重写已完成部分**！\n"
            )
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
- 最终门禁验收命令（全量回归由门禁自动跑）：{task_for_prompt['verify_cmd']}
{f"{chr(10)}{skeleton_block}" if skeleton_block else ""}"""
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
    ws_fp_before_l3 = _workspace_content_fingerprint(root)
    code, out, err = run_cli(
        l3_exec_cmd,
        prompt,
        cwd=root,
        role=l3_role_label,
        task_id=task["id"],
        max_steps=max_steps,
        detail="正在编写与自测代码",
        allowed_files=task.get("files"),
    )
    _record_l3_run(task["id"], l3_role_label, code, out, err, time.monotonic() - _t_l3)
    hit_max_steps = ("max steps reached" in (err + "\n" + out).lower()) or (code == 125)

    # 只读超步截停（code=125）或撞墙且本轮零新增改动时（排除已主动上报白名单冲突 code=126），转入 1 次「强制立即写代码接力」
    if code != 126 and (code == 125 or hit_max_steps) and _workspace_content_fingerprint(root) == ws_fp_before_l3 and not is_quota_error(out, err):
        notes_preview = _extract_plan_notes(out, max_chars=1600)
        relay_steps = min(24, max(16, max_steps // 2))
        print(
            f"  ⚡ [只读/死循环熔断 -> 强制写代码接力] L3 本轮尚未改代码，带着结论立即转入 {relay_steps} 步写码接力！",
            flush=True,
        )
        fb_section = f"\n- 本轮待修复报错/打回意见：\n{feedback[:1200]}\n" if feedback else ""
        relay_prompt = (
            f"【🚨 强制写代码接力：你总共只有 {relay_steps} 步，严禁再做临时 shell 实验，现在立即动刀修改代码！】\n"
            f"- 仓库绝对根目录（严禁 `cd /app`、严禁 `cd ~`、严禁访问任何其他路径副本！）：`{root}`\n"
            f"- 允许修改/新建的文件（严禁改动其他文件）：{task['files']}\n"
            f"- 验收命令：{task['verify_cmd']}\n"
            f"- 任务：[{task['id']}] {task['title']}\n"
            f"- 验收标准：{task['criteria']}\n"
            f"- 设计与契约：{task.get('spec_excerpt') or '见验收标准'}{fb_section}\n\n"
            f"【刚完成的调研结论（严禁再花步数重复 grep/sed/nohup 实验，第 1 步直接 `edit_file`/`write_file` 落盘代码！）】\n"
            f"{notes_preview or '（请直接读取目标文件并立即开始修改）'}\n\n"
            "【铁律】三选一：(1) 若存在待实现或待修复缺口，第 1~3 步内必须完成首次文件写入并跑通验收命令；"
            "(2) 若报错根因完全位于白名单外或属于下游未完成任务的测试文件，严禁继续盲搜，立即停止调用工具并回复 `BLOCKED_OUT_OF_SCOPE: <根因与冲突文件路径>`；"
            "(3) 若本任务为核查/清理/回归类且现有代码经实跑验收命令确认已 100% 满足所有标准、确实零缺口无需改动，"
            "请立即停止调用工具并输出简洁核查清单与 `NO_CHANGES_NEEDED`！"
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
            allowed_files=task.get("files"),
        )
        _record_l3_run(task["id"], f"{l3_role_label}-write", code, out, err, time.monotonic() - _t_relay)
        hit_max_steps = ("max steps reached" in (err + "\n" + out).lower()) or (code == 125)

    if code != 0:
        print(f"  [L3 退出码 {code}] {trim_failure_log(out, err, 400)}", flush=True)
        # 当 L3-kimi 调用失败（如 Kimi CLI 报 Prompt turn ended with reason: failed / 额度异常）时，
        # 自动回退到云端 DeepSeek 排错继续完成当前轮，避免直接零改动停机熔断！
        if l3_role_label == "L3-kimi":
            fb_cmd = list(cfg.get("l3_deepseek_cmd") or cfg.get("l3_retry_cmd") or DEFAULT_CONFIG["l3_cmd"])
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
                    allowed_files=task.get("files"),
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
    """【L2 上级出方案】第 4~5 轮由 L2 看清现场精简 Diff 与报错后给出精确修复方案，再交由常规 L3 落地执行。
    同步采用极简纯修错分流：代码已写完且属单测/R 报错时，不灌全量验收标准与旧历史账本，省高阶模型 Token。
    """
    hist = task.get("attempt_history") or []
    last_stage = str(hist[-1].get("stage") or "") if hist else ""
    model_feedback = feedback_for_model(root, task, feedback)
    changed = get_changed_files(root)
    missing_targets = _missing_target_files(root, task)
    need_criteria = (not changed) or bool(missing_targets) or (last_stage == "l2_review")
    diff_snippet = ""
    if changed:
        raw_diff = get_diff_for_review(root, changed, cfg=cfg, max_chars=3000)
        if raw_diff.strip():
            diff_snippet = f"\n[当前工作区精简 Diff（供定位现场代码）]\n{raw_diff[:3000]}\n"
    files_low = [str(f).lower() for f in (task.get("files") or [])]
    touches_fe = any(f.endswith((".vue", ".tsx", ".jsx", ".html", ".css", ".scss")) or "frontend/" in f for f in files_low)
    fe_hint = (
        "（前端缺陷请顺带核查：按钮 `:disabled` 是否覆盖全部守卫、是否先检后写、catch 是否保留用户输入、是否复用共享纯函数）"
        if touches_fe else ""
    )
    criteria_line = f"\n- 验收标准：{str(task.get('criteria') or '')[:400]}" if need_criteria and task.get("criteria") else ""
    miss_line = f"\n- 尚未创建的目标文件：{missing_targets}" if missing_targets else ""
    prompt = f"""你是上级 Tech Lead（L2 极简排错方案模式）。任务 [{task['id']}] {task['title']} 已打回 {len(hist)} 轮，请只针对下方报错与现场 Diff 给出**精准、一步到位的最小修复方案**交由 L3 直接照改。

[🚨 最新打回 / 报错]
{model_feedback}
{diff_snippet}
[最小边界]
- 允许修改的文件：{task['files']}{miss_line}
- 验收命令：{task['verify_cmd']}{criteria_line}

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
    """【L2 亲自下场接管改代码】当 L3 连续犯相同错误或第 6 轮兜底时，由 L2 亲自修改代码（完成后走独立终审）。
    同步采用极简纯修错分流：仅在零改动/缺目标文件/L2 内容验收打回时附带验收标准与契约，否则纯按报错定点修，省 Token！
    """
    hist = task.get("attempt_history") or []
    last_stage = str(hist[-1].get("stage") or "") if hist else ""
    changed = get_changed_files(root)
    missing_targets = _missing_target_files(root, task)
    incomplete_work = (not changed) or bool(missing_targets)
    model_feedback = feedback_for_model(root, task, feedback)
    _, diff_stat, _ = sh(["git", "diff", "--stat"], cwd=root)
    changed_preview = ", ".join(rel for _, rel in changed[:8]) or "（尚未产生改动）"
    task_files_list, eff_task_vcmd, task_for_prompt, self_test_rule = _prepare_task_verify_context(root, task)

    extra_blocks: list[str] = []
    if incomplete_work:
        miss_txt = f"；尚未创建的目标文件：{missing_targets}" if missing_targets else ""
        extra_blocks.append(f"[⚠️ 前序未写完提示] 工作区改动：{changed_preview}{miss_txt}。请补齐剩余功能与测试。")
        if task.get("criteria"):
            extra_blocks.append(f"[验收标准]\n{str(task.get('criteria') or '')[:600]}")
        if task.get("spec_excerpt"):
            extra_blocks.append(f"[接口与设计契约]\n{str(task.get('spec_excerpt') or '')[:800]}")
    elif last_stage == "l2_review" and task.get("criteria"):
        extra_blocks.append(f"[验收标准参考（L2 内容验收对齐用）]\n{str(task.get('criteria') or '')[:400]}")
    extra_section = ("\n\n" + "\n\n".join(extra_blocks)) if extra_blocks else ""

    prompt = f"""你是上级 Tech Lead（L2 接管极简修错模式）。工作区已保留前序代码，**严禁推倒重写、严禁通读无关文件，只针对下方报错做最小精确修复**（完成后将由独立终审复核）：

[🚨 本轮必须直接修复的报错]
{model_feedback}

[⚡ 极简修错边界]
- 仓库绝对根目录（严禁 `cd /app` 或 `cd ~`）：{root}
- 任务：[{task['id']}] {task['title']}
- 当前已改文件：{changed_preview}
{f"- 改动统计：{chr(10)}{diff_stat.strip()[:300]}{chr(10)}" if diff_stat.strip() else ""}- 允许修改的文件（严禁改动其他文件）：{task['files']}
- 验收命令：{eff_task_vcmd or task['verify_cmd']}
- 纪律：直接采信上方报错定位对 `{task['files']}` 做最小精确补丁，严禁翻 `.ai/` 或重写无关注释；后台服务须重定向句柄（`nohup <cmd> </dev/null >/tmp/svc.log 2>&1 &`）；{self_test_rule}{extra_section}"""
    code, out, err = run_cli(
        cfg["l2_cmd"], prompt, cwd=root, role="L2-fix", task_id=task["id"], detail="L2 亲自下场极简修错",
        allowed_files=task.get("files"),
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
    screenshot_paths: Optional[list[str]] = None,
) -> tuple[bool, str, str, str]:
    """【独立终审】使用独立终审会话审查 L2 亲自修改的代码，支持附带 Playwright 渲染截图进行视觉验收，不调用 L1。"""
    lessons = load_memory(root, max_chars=600, task=task)
    lessons_block = f"\n[项目避坑铁律（审查必核）]\n{lessons}\n" if lessons else ""
    spec_ex = str(task.get("spec_excerpt") or "").strip()[:600]
    spec_block = f"\n[接口与契约摘要]\n{spec_ex}\n" if spec_ex else ""
    ev_block = f"\n[真实浏览器运行现场证据（Playwright 无头巡检）]\n{runtime_evidence}\n" if runtime_evidence else ""
    img_paths = resolve_attached_images(root, screenshot_paths)
    img_block = format_images_prompt_block(root, img_paths, purpose="visual_audit")
    touches_ui = bool(img_paths) or any(
        Path(str(f)).suffix.lower() in (_UI_COMPONENT_EXTS | _UI_STYLE_EXTS)
        for f in (task.get("files") or [])
    )
    ui_check_clause = (
        "、以及界面与交互硬伤（文字粘连、乱折行、按钮隐身、表单霸屏、死留白或缺关键操作入口）"
        if touches_ui
        else ""
    )
    prompt = f"""你是独立终审工程师。本次代码由 **L2 亲自下场修改**，你在全新会话中独立审查其代码质量、功能内容与实际效果是否完全达标。

任务：[{task['id']}] {task['title']}
预期效果与验收标准：{task['criteria']}
允许修改的文件：{task['files']}
{spec_block}{lessons_block}{ev_block}{img_block}
{diff_text}

审查铁律：
1. **默认只基于上方 Diff（及附带真实截图）审查**；仅当你怀疑 Diff 引用了不存在的字段/函数时，**最多允许 2~3 次精准核实**，拿到确切证据立刻给结论，**严禁反复复核、严禁运行测试/构建、严禁翻查 `git log` 或仅为查行号额外翻读文件**。
2. **分级标准**：
   - **P0/P1 必拦**：功能缺失、逻辑 Bug、异常崩溃、未满足验收标准、违背项目避坑铁律{ui_check_clause}；
   - **P2 放行**：纯主观命名风格偏好、注释多少、或给已覆盖逻辑硬凑边缘防御单测，不得仅因 P2 偏好打回返工。
3. 若打回，`reason` 须按 `[文件名 / 函数或组件名] 缺陷 → 最小改法` 逐条写清，方便直接定位修改。
4. 只输出一个合法 JSON 对象：
{{"approved": true或false, "reason": "具体通过或打回理由", "lesson": "仅当发现可跨任务复用的架构/环境/契约铁律时写 1 句，一次性任务细节留空"}}"""
    code, out, err = run_cli(
        cfg["final_review_cmd"], prompt, cwd=root, role="Kimi-review", task_id=task["id"],
        detail="L2 亲自改码，由独立终审会话复核",
        images=img_paths or None,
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
        raw_diff = get_diff_for_review(root, changed, cfg=cfg, max_chars=4000)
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
        raw_diff = get_diff_for_review(root, changed, cfg=cfg, max_chars=3000)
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
    system_prompt: str = "",
) -> Optional[tuple[int, str, str]]:
    """当 R 审查/判重配置为本地 Ollama 时，直接走零工具 JSON-Mode HTTP 接口，彻底杜绝小模型泄漏工具调用 JSON 且提速 5~10x。"""
    joined = " ".join(str(x) for x in (cmd_template or []))
    if "11434" not in joined and "--api-key ollama" not in joined.lower():
        return None
    import urllib.request
    import urllib.error

    eff_cmd, active_model = _apply_role_model(cmd_template, role, cfg)
    cfg_base_url = get_configured_ollama_base_url(cfg)
    cmd_base_url = ""
    model = active_model
    for i, tok in enumerate(eff_cmd):
        if tok == "--base-url" and i + 1 < len(eff_cmd):
            cmd_base_url = eff_cmd[i + 1].rstrip("/")
        elif str(tok).startswith("--base-url="):
            cmd_base_url = str(tok).split("=", 1)[1].rstrip("/")
        elif tok == "--model" and i + 1 < len(eff_cmd) and not model:
            model = eff_cmd[i + 1]
    base_url = normalize_ollama_base_url(cmd_base_url if (cmd_base_url and normalize_ollama_base_url(cmd_base_url) != DEFAULT_OLLAMA_BASE_URL) else cfg_base_url)
    model = model or "qwen2.5-coder:14b"
    endpoint = f"{base_url}/chat/completions"
    sys_msg = system_prompt.strip() if system_prompt and system_prompt.strip() else "你必须只输出一个合法 JSON 对象，严禁输出工具调用或任何额外文字。"
    payload = json.dumps(
        {
            "model": model,
            "messages": [
                {"role": "system", "content": sys_msg},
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


def _resolve_deepseek_direct_credentials(eff_cmd: list[str]) -> Optional[tuple[str, str]]:
    """探测云端 DeepSeek API Key 与 Base URL（支持命令参数 / 环境变量 / deepseek-cli 本地配置）；
    若指向本地 Ollama 或未找到可用 Key 则返回 None，上层无缝回退 CLI。
    """
    if not eff_cmd:
        return None
    bin_lower = Path(str(eff_cmd[0])).name.lower()
    if bin_lower != "deepseek":
        return None
    joined = " ".join(str(x) for x in eff_cmd).lower()
    if "11434" in joined or "--api-key ollama" in joined:
        return None

    api_key = ""
    base_url = ""
    for i, tok in enumerate(eff_cmd):
        s = str(tok)
        if s == "--api-key" and i + 1 < len(eff_cmd):
            api_key = str(eff_cmd[i + 1]).strip()
        elif s.startswith("--api-key="):
            api_key = s.split("=", 1)[1].strip()
        elif s == "--base-url" and i + 1 < len(eff_cmd):
            base_url = str(eff_cmd[i + 1]).strip()
        elif s.startswith("--base-url="):
            base_url = s.split("=", 1)[1].strip()

    if not api_key or not base_url:
        eff_key, eff_url, _ = _resolve_provider_effective_credentials("deepseek")
        if not api_key:
            api_key = eff_key
        if not base_url:
            base_url = eff_url

    if not api_key or api_key.lower() == "ollama":
        return None
    if not base_url:
        base_url = "https://api.deepseek.com/v1"
    base_url = base_url.rstrip("/")
    if not base_url.endswith("/v1") and not base_url.endswith("/chat/completions"):
        base_url = f"{base_url}/v1"
    return api_key, base_url


def _deepseek_direct_json_chat(
    root: Path,
    cfg: dict[str, Any],
    cmd_template: list[str],
    prompt: str,
    role: str,
    task_id: str,
    detail: str = "",
    system_prompt: str = "",
    expect_json: Optional[str] = "dict",
) -> Optional[tuple[int, str, str]]:
    """云端 DeepSeek 零工具 JSON-Mode 直连 HTTP：
    - 彻底省去 deepseek-cli 每次约 2,200 Token 的工具 Schema 定义开销；
    - 物理杜绝审查/判重角色偷调工具或陷入多步循环；
    - 拆分固定 system 前缀吃满 90% 折扣 KV Cache，并采集 API 精确 usage。
    若无可用 API Key 或直连网络异常，返回 None 自动无缝回退原 CLI。
    """
    eff_cmd, active_model = _apply_role_model(cmd_template, role, cfg)
    creds = _resolve_deepseek_direct_credentials(eff_cmd)
    if creds is None:
        return None
    api_key, base_url = creds
    model = active_model
    for i, tok in enumerate(eff_cmd):
        s = str(tok)
        if s in ("--model", "-m") and i + 1 < len(eff_cmd) and not model:
            model = str(eff_cmd[i + 1]).strip()
        elif s.startswith("--model=") and not model:
            model = s.split("=", 1)[1].strip()
    model = model or "deepseek-chat"
    endpoint = base_url if base_url.endswith("/chat/completions") else f"{base_url}/chat/completions"

    import urllib.request
    import urllib.error

    sys_msg = (
        system_prompt.strip()
        if system_prompt and system_prompt.strip()
        else "你必须只输出一个合法 JSON 对象，严禁输出任何工具调用、Markdown 围栏或多余解释文字。"
    )
    body: dict[str, Any] = {
        "model": model,
        "messages": [
            {"role": "system", "content": sys_msg},
            {"role": "user", "content": prompt},
        ],
    }
    # DeepSeek response_format=json_object 仅支持顶层 JSON 对象 {...}，请求 JSON 数组 [...] 时不可强制开启
    if expect_json != "list" and "json" in (sys_msg + "\n" + prompt).lower():
        body["response_format"] = {"type": "json_object"}
    if "reasoner" not in model.lower():
        body["temperature"] = 0.1
        body["max_tokens"] = 8192

    t0 = time.monotonic()
    print(f"  ⚡ [{role} | deepseek-api:{model}] ({task_id}) {detail or '零工具 JSON 直连审查中'}...", flush=True)
    headers = {
        "Content-Type": "application/json",
        "Authorization": f"Bearer {api_key}",
        "User-Agent": "ai-team-workflow/1.0",
    }
    timeout_s = min(180, int(cfg.get("review_timeout_s", 180)))
    raw, http_code, err_text = _deepseek_http_post_with_retry(
        endpoint,
        headers,
        body,
        timeout_s=timeout_s,
        role=role,
        model=model,
        task_id=task_id,
    )
    if raw is None:
        dur = round(time.monotonic() - t0, 2)
        if http_code in (401, 402) or is_quota_error("", err_text):
            print(f"  ✗ [{role} | deepseek-api:{model}] ({task_id}) 鉴权/余额异常 ({dur}s): {err_text}", flush=True)
            return 1, "", err_text
        has_cli = bool(eff_cmd and resolve_cli_binary(str(eff_cmd[0])))
        if has_cli and not cfg.get("use_native_deepseek_agent", True):
            print(f"  ⚠️ [{role} | deepseek-api] 重试后仍不可用（{err_text[:120]}），自动回退外部 CLI...", flush=True)
            return None
        full_err = f"DeepSeek API 调用失败 ({dur}s): {err_text}"
        print(f"  ✗ [{role} | deepseek-api:{model}] ({task_id}) {full_err}", flush=True)
        record_central_error(
            root,
            kind="cli_error",
            task_id=task_id,
            stage=role,
            model=f"deepseek · {model}",
            exit_code=1,
            summary=full_err[:200],
            detail=full_err,
        )
        return 1, "", full_err
    try:
        data = json.loads(raw)
        content = str((((data.get("choices") or [{}])[0]).get("message") or {}).get("content") or "").strip()
        dur = round(time.monotonic() - t0, 2)
        usage = data.get("usage") or {}
        pin = int(usage.get("prompt_tokens", 0) or 0)
        pout = int(usage.get("completion_tokens", 0) or 0)
        hit = int(
            usage.get("prompt_cache_hit_tokens", 0)
            or ((usage.get("prompt_tokens_details") or {}).get("cached_tokens", 0))
            or 0
        )
        miss = int(usage.get("prompt_cache_miss_tokens", 0) or max(0, pin - hit))
        hit_note = f" | 缓存命中 {hit}/{pin}" if pin > 0 else ""
        print(f"  ✓ [{role} | deepseek-api:{model}] ({task_id}) 结束 ({dur}s{hit_note})", flush=True)
        log_event(
            root,
            {
                "role": role,
                "task_id": task_id,
                "model": f"deepseek · {model}",
                "cmd": "deepseek-api",
                "code": 0,
                "duration_s": dur,
                "agent_steps": 1,
                "prompt_chars": len(sys_msg) + len(prompt),
                "output_chars": len(content),
                "prompt_tokens": pin,
                "cache_hit_tokens": hit,
                "cache_miss_tokens": miss,
                "output_tokens": pout,
                "token_source": "api",
            },
        )
        debug_log(
            root,
            f"DEEPSEEK_JSON_API {role} ({task_id}) | model={model} | {dur}s | in={pin}(hit={hit}) out={pout}",
            content[:2000],
            task_id=task_id,
        )
        return 0, content, ""
    except Exception as exc:
        dur = round(time.monotonic() - t0, 2)
        full_err = f"DeepSeek JSON 响应解析失败 ({dur}s): {exc}"
        print(f"  ✗ [{role} | deepseek-api:{model}] ({task_id}) {full_err}", flush=True)
        return 1, "", full_err


def _direct_json_chat(
    root: Path,
    cfg: dict[str, Any],
    cmd_template: list[str],
    prompt: str,
    role: str,
    task_id: str,
    detail: str = "",
    system_prompt: str = "",
    expect_json: Optional[str] = "dict",
) -> Optional[tuple[int, str, str]]:
    """优先尝试零工具 JSON-Mode 直连 HTTP（Ollama 或云端 DeepSeek）；不可用时返回 None 回退 CLI。"""
    direct = _ollama_direct_json_chat(root, cfg, cmd_template, prompt, role, task_id, detail, system_prompt=system_prompt)
    if direct is not None:
        return direct
    return _deepseek_direct_json_chat(
        root, cfg, cmd_template, prompt, role, task_id, detail, system_prompt=system_prompt, expect_json=expect_json
    )


def split_review_diff(diff_text: str, max_chars: int) -> list[str]:
    """无损拆分完整 Diff；优先按完整文件块（`diff --git `）打包换段，避免把同一文件撕裂到两段并保证增量复审哈希稳定。"""
    max_chars = max(2000, int(max_chars))
    if len(diff_text) <= max_chars:
        return [diff_text]

    # 1. 按 `diff --git ` 切成完整文件块（保留头部概览）
    sections: list[str] = []
    cur_sec: list[str] = []
    for line in diff_text.splitlines(keepends=True):
        if line.startswith("diff --git ") and cur_sec:
            sections.append("".join(cur_sec))
            cur_sec = [line]
        else:
            cur_sec.append(line)
    if cur_sec:
        sections.append("".join(cur_sec))

    # 2. 按整文件块打包进 chunk；仅当单个文件自身超过 max_chars 时再按行无损拆开
    chunks: list[str] = []
    current: list[str] = []
    current_len = 0

    def flush() -> None:
        nonlocal current, current_len
        if current:
            chunks.append("".join(current))
            current = []
            current_len = 0

    for sec in sections:
        if len(sec) <= max_chars:
            if current and current_len + len(sec) > max_chars:
                flush()
            current.append(sec)
            current_len += len(sec)
        else:
            flush()
            for line in sec.splitlines(keepends=True):
                while len(line) > max_chars:
                    flush()
                    chunks.append(line[:max_chars])
                    line = line[max_chars:]
                if current and current_len + len(line) > max_chars:
                    flush()
                current.append(line)
                current_len += len(line)
            flush()
    flush()
    return chunks or [""]


def r_code_review(
    root: Path,
    cfg: dict[str, Any],
    task: dict[str, Any],
    diff_text: str,
    approved_hashes: Optional[set[str]] = None,
) -> tuple[bool, str, bool]:
    """完整分段审查所有变更（默认单段 45,000 字符合并审查大幅省 Token 与消除分段盲区；
    仅在超大 Diff 拆为多段时，第 2 轮+ 自动跳过未改动且上轮已通过的分段）。
    """
    chunk_limit = max(24000, int(cfg.get("r_review_chunk_chars", 45000)))
    chunks = split_review_diff(diff_text, chunk_limit)
    if len(chunks) > 1:
        print(f"  📚 [R 完整分段审查] Diff 共 {len(diff_text)} 字符，无损拆为 {len(chunks)} 段逐段检查", flush=True)
    rejections: list[str] = []
    last_reason = ""
    skipped = 0
    for idx, chunk in enumerate(chunks, 1):
        chunk_sig = hashlib.sha1(chunk.encode("utf-8", errors="replace")).hexdigest()[:16]
        if len(chunks) > 1 and approved_hashes is not None and chunk_sig in approved_hashes:
            skipped += 1
            print(f"  ⏩ [R 增量复审] 第 {idx}/{len(chunks)} 段未改动且上轮已通过，跳过重复审查", flush=True)
            continue
        segment = (
            chunk
            if len(chunks) == 1
            else (
                f"[审查输入说明] 这是未截断完整 Diff 的第 {idx}/{len(chunks)} 段。"
                "其他段会独立审查；本段没有具体代码缺陷时必须通过，不得因看不到其他段而打回。\n\n"
                f"{chunk}"
            )
        )
        approved, reason, invalid = _r_code_review_chunk(root, cfg, task, segment)
        last_reason = reason
        if invalid:
            return False, f"R 审查第 {idx}/{len(chunks)} 段时发生基础设施错误：{reason}", True
        if not approved:
            rejections.append(f"[Diff 第 {idx}/{len(chunks)} 段] {reason}" if len(chunks) > 1 else reason)
        elif approved_hashes is not None:
            approved_hashes.add(chunk_sig)
    if rejections:
        return False, "\n".join(rejections), False
    if len(chunks) > 1:
        skip_note = f"（其中 {skipped} 段未改动复用上轮通过结果）" if skipped else ""
        return True, f"完整 Diff 的 {len(chunks)} 个分段均已通过代码审查{skip_note}", False
    return True, last_reason, False


def _r_code_review_chunk(root: Path, cfg: dict[str, Any], task: dict[str, Any], diff_text: str) -> tuple[bool, str, bool]:
    """【R 代码检查员（只读）】审查一个无损 Diff 分段；固定 system 前缀以最大化命中 KV Cache。"""
    paths = ai_paths(root)
    spec_text = paths["spec"].read_text(encoding="utf-8") if paths["spec"].exists() else ""
    hard_rules = extract_hard_rules(spec_text, 1000, mode="review")
    r_playbook = load_role_playbooks("r", task=task, max_chars=850)
    r_pb_block = f"\n[代码审计专项清单]\n{r_playbook}\n" if r_playbook else ""
    proj_lessons = load_memory(root, max_chars=600, task=task)
    lessons_block = f"\n[项目避坑铁律（审查必核，违背须打回）]\n{proj_lessons}\n" if proj_lessons else ""

    # 固定不变的审查规范与任务信息放在 system 前缀，多段/多轮复审时可 90% 命中 DeepSeek KV Cache
    system_rubric = f"""你是严格的代码检查员（角色 R，只读检查，严禁修改任何文件）。
你的职责是在提交给产品/内容负责人（L2）验收之前，先拦截所有真实代码层面的缺陷。

[全局编码红线]
{hard_rules}
{r_pb_block}{lessons_block}
[当前任务]
- 编号：[{task['id']}] {task['title']}
- 验收标准：{task['criteria']}
- 允许修改的文件：{task['files']}

检查铁律：
1. **严禁运行 pytest / npm test / build / 解释器命令**（本地单元测试门禁刚刚已全量跑通！）。直接基于用户提供的 Diff 审查，若输入标明为分段，只能指出本段可见的具体缺陷，**不得因未看到其他分段、无法确认全部验收点而打回**。
2. **必拦缺陷（P0/P1）**：逻辑 Bug、崩溃/未捕获异常、空值/越界/路径安全漏洞、违背分层或项目避坑铁律、硬编码/注释断言/静默假通过、核心行为完全缺少单测。
3. **禁止无效内耗打回**：若核心逻辑正确且本地单测已全绿，**不得**因命名风格偏好、注释多少或“锦上添花式补充罕见边缘防御单测”打回造成无意义返工；本段没有实质缺陷就直接放行。
4. **必须只输出一个合法 JSON 对象**（严禁输出 Markdown 围栏或多余解释）：
{{"approved": true或false, "reason": "简明精确的通过或打回理由"}}"""

    user_diff = f"[本次工作区变更 Diff]\n{diff_text}"
    full_prompt = f"{system_rubric}\n\n{user_diff}"

    r_steps = min(3, max(1, int(cfg.get("r_max_steps", 3))))
    direct = _direct_json_chat(
        root, cfg, cfg["r_cmd"], user_diff, "R-review", task["id"], "零工具 JSON 模式审查代码质量", system_prompt=system_rubric
    )
    if direct is not None:
        code, out, err = direct
    else:
        code, out, err = run_cli(
            cfg["r_cmd"],
            full_prompt,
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
    direct2 = _direct_json_chat(root, cfg, cfg["r_cmd"], retry_prompt, "R-review-retry", task["id"], "无工具 JSON 模式重试")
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


def is_final_ui_task(tasks: list[dict[str, Any]], current_task: Optional[dict[str, Any]]) -> bool:
    """判断当前任务是否为任务表中「最后一个未完成的前端/UI 任务」，用于省 Token 的末位看图视觉验收策略。"""
    if not current_task or not _task_touches_frontend(current_task):
        return False
    cur_id = str(current_task.get("id") or "")
    for item in (tasks or []):
        if not isinstance(item, dict):
            continue
        if str(item.get("id") or "") == cur_id:
            continue
        if str(item.get("status") or "") == "done":
            continue
        if _task_touches_frontend(item):
            return False
    return True


def run_browser_inspect(
    root: Path,
    cfg: dict[str, Any],
    task: Optional[dict[str, Any]] = None,
    round_no: int = 1,
    force: bool = False,
    is_final_ui: bool = True,
) -> dict[str, Any]:
    """【0 Token 确定性浏览器实测巡检】
    自动复用已运行服务或临时拉起前后端，通过 Playwright 无头浏览器采集控制台报错、4xx/5xx、DOM 健康度与截图。
    默认采用 `visual_inspect_mode = "final_ui_only"`：仅在最后一个 UI 任务或手动触发/UI 精修时跑看图巡检，省时间省 Token。
    """
    bi = dict(DEFAULT_CONFIG["browser_inspect"])
    bi.update(cfg.get("browser_inspect") or {})
    visual_mode = str(bi.get("visual_inspect_mode") or "final_ui_only").strip().lower()
    if not force:
        if not bi.get("enabled", False):
            return {"ran": False, "skipped_reason": "disabled"}
        if visual_mode == "manual":
            return {"ran": False, "skipped_reason": "manual_only"}
        if bi.get("only_frontend_tasks", True) and not _task_touches_frontend(task):
            return {"ran": False, "skipped_reason": "non_frontend_task"}
        if visual_mode == "final_ui_only" and not is_final_ui:
            return {"ran": False, "skipped_reason": "deferred_until_final_ui_task"}

    url = str(bi.get("url") or "").strip()
    fe_cmd_cfg = str(bi.get("frontend_cmd") or "").strip()
    if not url and (force or is_final_ui):
        try:
            rg = load_run_guide(root)
            if str(rg.get("app_type") or "") in ("web", "fullstack") and str(rg.get("url") or "").strip():
                url = str(rg["url"]).strip()
                if not fe_cmd_cfg and str(rg.get("start_cmd") or "").strip():
                    fe_cmd_cfg = str(rg["start_cmd"]).strip()
        except Exception:
            pass
    if not url:
        return {"ran": False, "skipped_reason": "missing_url"}
    bi["frontend_cmd"] = fe_cmd_cfg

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
    screenshot_paths: Optional[list[str]] = None,
) -> tuple[bool, str, str, str, bool, bool]:
    """【L2 内容与效果验收官】在 R 通过代码检查后，审核功能内容与实际效果。
    P1 工单交接：传入上一轮打回账本 + R 简短事实结论 + 可选 Playwright 运行证据与真实渲染截图（看图视觉验收）。
    """
    l2_pb = load_role_playbooks("l2", task=task, max_chars=850)
    l2_pb_block = f"\n[前端与体验验收标准]\n{l2_pb}\n" if l2_pb else ""
    proj_lessons = load_memory(root, max_chars=600, task=task)
    lessons_block = f"\n[项目避坑铁律（验收必核，违背须打回）]\n{proj_lessons}\n" if proj_lessons else ""
    spec_ex = str(task.get("spec_excerpt") or "").strip()[:600]
    spec_block = f"\n[接口与契约摘要]\n{spec_ex}\n" if spec_ex else ""
    ledger = format_attempt_ledger(task.get("attempt_history", []))
    ledger_block = f"\n[上一轮打回待核销清单（请先确认这些问题已闭环，不要遗漏）]\n{ledger}\n" if ledger else ""
    r_block = f"\n[R 代码检查 1 行事实结论（仅供参考，请保持独立判断）]\n{r_note[:240]}\n" if r_note else ""
    ev_block = f"\n[真实浏览器运行现场证据（Playwright 无头巡检，0 Token 实测）]\n{runtime_evidence}\n" if runtime_evidence else ""
    img_paths = resolve_attached_images(root, screenshot_paths)
    img_block = format_images_prompt_block(root, img_paths, purpose="visual_audit")
    touches_ui = bool(img_paths) or any(
        Path(str(f)).suffix.lower() in (_UI_COMPONENT_EXTS | _UI_STYLE_EXTS)
        for f in (task.get("files") or [])
    )
    p1_ui_desc = (
        "、以及明显的视觉与交互硬伤（文字粘连、乱折行、按钮隐身、表单霸屏、白底套白框、死留白、滚动条错位、缺关键按钮或交互不顺手）"
        if touches_ui
        else ""
    )
    prompt = f"""你是产品内容与交付效果验收官（L2 管理层）。
代码质量与单测已经由代码检查员 R 审核通过；你的核心职责是**审核功能内容、产品体验与实际效果**，确保交付物完整、可靠、真正好用。
{l2_pb_block}{spec_block}{lessons_block}{ledger_block}{r_block}{ev_block}{img_block}
任务：[{task['id']}] {task['title']}
预期效果与验收标准：{task['criteria']}
允许修改的文件：{task['files']}

{diff_text}

验收铁律：
1. **默认只基于上方 Diff（及附带的真实渲染截图）审查**；仅当你怀疑 Diff 引用了不存在的字段/函数时，**最多允许 2~3 次精准核实**，查到即停；严禁反复复核、严禁运行测试/构建、严禁翻查 `git log` 或仅为查精确行号额外翻读文件。
2. **明确分级标准**：
   - **P0/P1 必拦**：功能遗漏、核心行为与验收标准不符、错误提示/状态流转不完整或敷衍实现、违背避坑铁律{p1_ui_desc}；
   - **P2 放行**：纯主观变量命名偏好、注释多少、或给已充分覆盖的逻辑硬凑罕见防御单测，不得仅因 P2 偏好打回返工。
3. **精准打回格式**：若打回，`reason` 须依据 Diff 按 `[文件名 / 函数或组件名] 缺陷 → 最小改法` 逐条列清，让执行层下一轮一步到位修好。
4. 只输出一个合法 JSON 对象：
{{"approved": true或false, "reason": "具体通过或打回理由", "lesson": "仅当发现可跨任务复用的架构/环境/契约铁律时写 1 句，一次性任务细节留空"}}"""

    code, out, err, _ = run_l2_cli(
        cfg, prompt, cwd=root, role="L2-review", task_id=task["id"],
        detail="正在看图验收视觉效果与功能完整度" if img_paths else "正在验收内容效果与需求一致度",
        expect_json="dict",
        images=img_paths or None,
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
    direct_j = _direct_json_chat(root, cfg, judge_cmd, prompt, "R-judge", task["id"], "判断连续两次打回是否同一根因")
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
    with _STATE_LOCK:
        _atomic_write_text(ai_paths(root)["tasks"], json.dumps(tasks, ensure_ascii=False, indent=2))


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


def filter_committable_files(changed: list[tuple[str, str]]) -> list[tuple[str, str]]:
    """过滤掉运行产物与系统杂项，只保留可安全提交到 Git 的源码与文档改动。"""
    return [
        (xy, rel)
        for xy, rel in changed
        if not _is_runtime_noise(rel)
        and Path(rel).name not in (".DS_Store", ".recent-projects.json")
    ]


def _is_git_repo(root: Path) -> bool:
    code, out, _ = sh(["git", "rev-parse", "--is-inside-work-tree"], cwd=root)
    return code == 0 and out.strip().lower() == "true"


def _ensure_git_repo(root: Path) -> tuple[bool, bool, str]:
    """确保目录已初始化为 Git 仓库；若尚未初始化则自动执行 `git init -b main`。
    返回 (ok, did_init, err_msg)。"""
    if (root / ".git").exists() or _is_git_repo(root):
        return True, False, ""
    code, out, err = sh(["git", "init", "-b", "main"], cwd=root)
    if code != 0:
        code, out, err = sh(["git", "init"], cwd=root)
    if code != 0:
        return False, False, f"自动初始化 Git 仓库失败：{err or out}"
    try:
        gi = root / ".gitignore"
        existing = gi.read_text(encoding="utf-8", errors="replace") if gi.exists() else ""
        existing_lines = {ln.strip() for ln in existing.splitlines()}
        defaults = [
            ".ai/",
            "node_modules/",
            ".venv/",
            "venv/",
            "__pycache__/",
            "*.pyc",
            "dist/",
            "build/",
            ".next/",
            ".vite/",
            "coverage/",
            ".DS_Store",
        ]
        missing = [d for d in defaults if d not in existing_lines]
        if missing:
            sep = "\n" if existing and not existing.endswith("\n") else ""
            gi.write_text(f"{existing}{sep}" + "\n".join(missing) + "\n", encoding="utf-8")
    except Exception:
        pass
    return True, True, ""


def github_commit_changes(root: Path, message: str = "") -> tuple[bool, int, str, str]:
    """一键暂存并提交当前工作区所有安全本地改动，返回 (ok, committed_count, short_hash, message)。"""
    ok_git, _, git_err = _ensure_git_repo(root)
    if not ok_git:
        return False, 0, "", git_err
    dirty_files = get_changed_files(root)
    safe_dirty = filter_committable_files(dirty_files)
    if not safe_dirty:
        return False, 0, "", "当前工作区没有可提交的本地改动（已自动忽略 .ai/、node_modules、__pycache__ 等临时文件）"
    cmsg = (message or "").strip() or f"chore: sync local changes ({now_iso()[:16]})"
    ok = stage_and_commit(root, safe_dirty, cmsg)
    if not ok:
        return False, 0, "", "暂存区没有实际内容差异，未生成新提交"
    _, short_hash, _ = sh(["git", "rev-parse", "--short", "HEAD"], cwd=root)
    short_hash = short_hash.strip()
    debug_log(root, f"GITHUB_COMMIT [{short_hash}]", f"count={len(safe_dirty)}\nmsg={cmsg}")
    return True, len(safe_dirty), short_hash, f"已提交 {len(safe_dirty)} 个改动 ({short_hash})：{cmsg}"


def github_pull_branch(root: Path) -> tuple[bool, str]:
    """从远端 origin 拉取当前分支最新提交（rebase + autostash，避免丢失未提交改动）。"""
    _, branch, _ = sh(["git", "rev-parse", "--abbrev-ref", "HEAD"], cwd=root)
    branch = branch.strip()
    if not branch or branch == "HEAD":
        return False, "当前处于 detached HEAD 状态，请先切换到具体分支再拉取。"
    _, remote_url, _ = sh(["git", "remote", "get-url", "origin"], cwd=root)
    if not remote_url.strip():
        return False, "尚未关联 GitHub 远程仓库（origin），请先关联仓库。"
    code, out, err = sh(["git", "pull", "--rebase", "--autostash", "origin", branch], cwd=root)
    if code != 0:
        return False, f"拉取远端 `{branch}` 失败：{err or out}"
    summary = (out or err or "Already up to date.").strip().splitlines()[-1]
    debug_log(root, f"GITHUB_PULL [{branch}]", f"{out}\n{err}")
    return True, f"已拉取 origin/{branch}：{summary}"


def get_github_status(root: Path, cfg: Optional[dict[str, Any]] = None, check_gh_auth: bool = False) -> dict[str, Any]:
    """获取当前 Git 仓库的分支、未提交改动、最近提交、远端 origin、未推送提交数与 GitHub 状态（未 init 目录安全降级不崩）"""
    cfg = cfg or load_config(root)
    gh_installed = bool(shutil.which("gh"))
    gh_authed: Optional[bool] = None
    if check_gh_auth and gh_installed:
        ac, _, _ = sh(["gh", "auth", "status"], cwd=root)
        gh_authed = (ac == 0)

    if not ((root / ".git").exists() or _is_git_repo(root)):
        return {
            "is_git": False,
            "branch": "",
            "branches": [],
            "is_protected": False,
            "protected_branches": list(cfg.get("protected_branches") or ["main", "master"]),
            "has_remote": False,
            "remote_url": "",
            "web_base": "",
            "compare_url": "",
            "ahead": 0,
            "behind": 0,
            "dirty_count": 0,
            "dirty_total": 0,
            "dirty_summary": {"added": 0, "modified": 0, "deleted": 0},
            "dirty_files": [],
            "last_commit": {},
            "recent_commits": [],
            "gh_installed": gh_installed,
            "gh_authed": gh_authed,
            "auto_push": bool(cfg.get("github_auto_push", True)),
            "auto_pr": bool(cfg.get("github_auto_pr", False)),
            "last_push": {},
        }

    bc, branch, _ = sh(["git", "rev-parse", "--abbrev-ref", "HEAD"], cwd=root)
    branch = branch.strip() if bc == 0 else ""
    if not branch or branch == "HEAD":
        sc, sym_br, _ = sh(["git", "symbolic-ref", "--short", "HEAD"], cwd=root)
        if sc == 0 and sym_br.strip():
            branch = sym_br.strip()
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

    # 本地未提交改动明细（已过滤 .ai/node_modules/__pycache__ 等）
    try:
        all_dirty = get_changed_files(root)
    except Exception:
        all_dirty = []
    safe_dirty = filter_committable_files(all_dirty)
    added_cnt = sum(1 for xy, _ in safe_dirty if "?" in xy or "A" in xy)
    deleted_cnt = sum(1 for xy, _ in safe_dirty if "D" in xy)
    modified_cnt = max(0, len(safe_dirty) - added_cnt - deleted_cnt)
    dirty_preview = [{"xy": xy.strip() or "M", "path": rel} for xy, rel in safe_dirty[:60]]

    # 本地分支列表与最近 5 条提交记录
    _, br_out, _ = sh(["git", "branch", "--format=%(refname:short)"], cwd=root)
    branches = [b.strip() for b in (br_out or "").splitlines() if b.strip()][:40]
    if branch and branch != "HEAD" and branch not in branches:
        branches = [branch] + branches
    recent_commits: list[dict[str, str]] = []
    lc_code, lc_out, _ = sh(["git", "log", "-n", "5", "--format=%h\x1f%s\x1f%cr"], cwd=root)
    if lc_code == 0 and lc_out:
        for ln in lc_out.splitlines():
            parts = ln.split("\x1f")
            if len(parts) >= 3:
                recent_commits.append({"hash": parts[0], "subject": parts[1], "rel_time": parts[2]})
    last_commit = recent_commits[0] if recent_commits else {}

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
        "is_git": True,
        "branch": branch,
        "branches": branches,
        "is_protected": protected,
        "protected_branches": list(cfg.get("protected_branches") or ["main", "master"]),
        "has_remote": has_remote,
        "remote_url": remote_url,
        "web_base": web_base,
        "compare_url": compare_url,
        "ahead": ahead,
        "behind": behind,
        "dirty_count": len(safe_dirty),
        "dirty_total": len(all_dirty),
        "dirty_summary": {"added": added_cnt, "modified": modified_cnt, "deleted": deleted_cnt},
        "dirty_files": dirty_preview,
        "last_commit": last_commit,
        "recent_commits": recent_commits,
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
    ok_git, did_init, git_err = _ensure_git_repo(root)
    if not ok_git:
        return False, git_err
    c_exist, _, _ = sh(["git", "remote", "get-url", "origin"], cwd=root)
    if c_exist == 0:
        code, out, err = sh(["git", "remote", "set-url", "origin", url], cwd=root)
    else:
        code, out, err = sh(["git", "remote", "add", "origin", url], cwd=root)
    if code != 0:
        return False, f"关联远程仓库失败：{err or out}"
    prefix = "已自动初始化 Git 仓库并" if did_init else "已"
    return True, f"{prefix}关联远程仓库 origin -> {url}"


def github_create_repo(root: Path, repo_name: str, private: bool = True, description: str = "") -> tuple[bool, str, str]:
    """使用 gh CLI 一键在 GitHub 创建新仓库并关联 origin（不推送 main 分支）"""
    if not shutil.which("gh"):
        return False, "", "未检测到 GitHub CLI (`gh`)。请先 `brew install gh && gh auth login`，或直接粘贴已有 GitHub 仓库 URL 关联。"
    ok_git, _, git_err = _ensure_git_repo(root)
    if not ok_git:
        return False, "", git_err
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
    ok_git, _, git_err = _ensure_git_repo(root)
    if not ok_git:
        return False, "", git_err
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
    total_tokens = 0
    api_tokens = 0
    api_cost_cny = 0.0
    has_api_usage = False
    has_subscription = False
    for ev in events:
        r = str(ev.get("role", "unknown"))
        st = role_stats.setdefault(
            r,
            {"calls": 0, "duration": 0.0, "in_chars": 0, "out_chars": 0, "tokens": 0, "api_cost": 0.0},
        )
        st["calls"] += 1
        dur = float(ev.get("duration_s", 0.0))
        in_c = int(ev.get("prompt_chars", 0) or 0)
        out_c = int(ev.get("output_chars", 0) or 0)
        st["duration"] += dur
        st["in_chars"] += in_c
        st["out_chars"] += out_c
        total_s += dur
        total_in_chars += in_c
        total_out_chars += out_c

        ev_tok = int(ev.get("est_tokens", 0) or 0)
        if ev_tok <= 0:
            ev_tok = int(ev.get("input_tokens", 0) or 0) + int(ev.get("output_tokens", 0) or 0)
        if ev_tok <= 0:
            ev_tok = (in_c + out_c) // 3
        st["tokens"] += ev_tok
        total_tokens += ev_tok
        billing = str(ev.get("billing") or "")
        if str(ev.get("token_source") or "") == "api" or billing == "api":
            has_api_usage = True
            api_tokens += ev_tok
            c_cny = float(ev.get("cost_cny", 0.0) or 0.0)
            api_cost_cny += c_cny
            st["api_cost"] += c_cny
        elif billing == "subscription":
            has_subscription = True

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
        if has_api_usage:
            sub_note = "（订阅模型另计）" if has_subscription else ""
            cost_part = f" | 按量 API 实付约 ¥{api_cost_cny:.4f}{sub_note}"
            tok_label = f"总计 {total_tokens:,} tokens（API 精确 {api_tokens:,}）"
        else:
            cost_part = ""
            tok_label = f"估算消耗约 {total_tokens:,} tokens（按字符粗估）"
        print(f"调用总计：{len(events)} 次 | 总耗时 {total_s:.1f}s | {tok_label}{cost_part}")
        for role, st in sorted(role_stats.items()):
            cost_s = f" | ¥{st['api_cost']:.4f}" if st["api_cost"] > 0 else ""
            print(
                f"  - {role:12s}: {int(st['calls']):2d} 次 | {st['duration']:6.1f}s | "
                f"{int(st['tokens']):,} tok{cost_s}"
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
        _atomic_write_text(p, json.dumps(data, ensure_ascii=False, indent=2))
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
    # 仅统计 L3 真实代码/审查打回，严格排除环境/编排/白名单调整记录，绝不因编排异常误触发 L2 接管！
    code_hist = [
        e for e in (hist or [])
        if str(e.get("category") or "") not in ("environment", "orchestration", "infrastructure")
    ]
    if cur_stage in ("l3_normal", "l2_guide") and len(code_hist) >= 2:
        prev_e, cur_e = code_hist[-2], code_hist[-1]
        fn = judge_fn or judge_same_failure_reason
        same_err, why = fn(root, cfg, task_obj, prev_e, cur_e)
        if same_err:
            print(f"  🚨 [同错止损 -> L2 亲自接管] 连续两轮犯相同错误（{why}），直接交由 L2 亲自下场修复！", flush=True)
            return "l2_takeover"

    if cur_stage == "l3_normal":
        l3_cap = max(3, int(cfg.get("max_retries", 3)))
        if len(code_hist) >= l3_cap:
            print(f"  [升级 -> L2 出方案] L3 已累计被打回 {len(code_hist)} 轮（不同报错），第 4~5 轮由 L2 出方案交由常规 L3 执行", flush=True)
            task_obj["l2_guide_rounds"] = 0
            return "l2_guide"
        print(f"  [继续 L3 自修] 第 {len(code_hist)}/{l3_cap} 次打回（与上轮不同），暂不惊动 L2，交由 L3 继续增量修复", flush=True)
        return "l3_normal"

    if cur_stage == "l2_guide":
        guide_used = int(task_obj.get("l2_guide_rounds", 0)) + 1
        task_obj["l2_guide_rounds"] = guide_used
        if guide_used < 2:
            print(f"  [继续 L2 建议→L3 执行] L2 指导第 {guide_used}/2 轮遇到新问题（非重复错），下一轮继续由 L2 出建议给 L3 修复", flush=True)
            return "l2_guide"
        print("  [升级 -> L2 亲自修复] 已完成 2 轮 L2 指导仍未闭环，第 6 轮由 L2 亲自下场修改代码", flush=True)
        return "l2_takeover"

    if cur_stage == "escalation_resume":
        # 熔断定点修错后若遇到新报错，只转回常规便宜 L3 极简修错，绝不再次弹回 L1/Kimi 熔断诊断！
        return "l3_normal"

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
        effective_max_attempts = max_total_attempts
        escalation_diag_for_resume: str = prev_esc if esc_stage == "escalation_resume" else ""
        cached_escalation_advice: str = ""
        prev_round_incomplete: bool = False
        post_resume_rounds_used: int = 0

        def _try_arm_escalation_auto_resume(existing_advice: str = "") -> bool:
            """熔断前检查是否允许「自动带诊断续跑」：
            - 第 1 轮带根因诊断走「⚡ 熔断定点修错」；
            - 若该轮打回但属于新问题（在收敛），继续走常规便宜 L3 极简纯修错（总共最多 escalation_resume_max_rounds 轮，默认 3 轮）；
            - 全程严禁再次调用 Kimi/L1 写熔断建议，一旦连续同错或达上限立刻停机！
            """
            nonlocal cfg, esc_stage, human_stop_reason, effective_max_attempts, escalation_diag_for_resume, cached_escalation_advice, post_resume_rounds_used
            cfg = load_config(root)
            max_resume_rounds = max(1, min(int(cfg.get("escalation_resume_max_rounds", 3)), 5))
            # 若本任务已经生成过熔断诊断并进入过自动续跑：严禁再次调用 Kimi/L1 生成熔断建议浪费 Token！
            if bool(t.get("escalation_auto_resumed")):
                if (
                    bool(cfg.get("auto_resume_after_escalation", True))
                    and post_resume_rounds_used < max_resume_rounds
                    and not l3_quota_stop_reason
                ):
                    hist_now = t.get("attempt_history") or []
                    if len(hist_now) >= 2:
                        same_err, why = judge_same_failure_reason(root, cfg, t, hist_now[-2], hist_now[-1])
                    else:
                        same_err, why = False, "新阶段报错"
                    if not same_err:
                        post_resume_rounds_used += 1
                        esc_stage = "l3_normal"
                        t["esc_stage"] = esc_stage
                        human_stop_reason = None
                        effective_max_attempts = int(t.get("retries", 0)) + 1
                        save_tasks(root, tasks)
                        print(
                            f"  🔧 [熔断后常规修错 {post_resume_rounds_used}/{max_resume_rounds}] 上轮已推进并暴露新问题（{why}），不再调用 Kimi 熔断诊断，直接由便宜 L3 极简修错...",
                            flush=True,
                        )
                        return True
                    print(
                        f"  🛑 [熔断后续跑同错止损] 连续两轮犯相同错误（{why}），立即停机避免继续消耗 Token。",
                        flush=True,
                    )
                return False

            adv = (existing_advice or "").strip()
            if not adv:
                update_live_state(
                    root,
                    status="running",
                    task_id=t["id"],
                    task_title=t["title"],
                    stage="escalation_diag",
                    esc_stage=esc_stage,
                    auto_resumed=False,
                    round=int(t.get("retries", 0)),
                    max_retries=effective_max_attempts,
                    detail="正在生成熔断根因诊断...",
                )
                if cfg.get("enable_l1_assist", False):
                    adv = l1_escalate(root, cfg, t, feedback or "未知失败")
                else:
                    adv = kimi_escalate(root, cfg, t, feedback or "未知失败")
            t["escalation_advice"] = (adv or "")[:2500]
            save_tasks(root, tasks)
            can_resume = (
                bool(cfg.get("auto_resume_after_escalation", True))
                and not l3_quota_stop_reason
                and bool((adv or "").strip())
            )
            if can_resume:
                t["escalation_auto_resumed"] = True
                post_resume_rounds_used = 1
                esc_stage = "escalation_resume"
                t["esc_stage"] = esc_stage
                escalation_diag_for_resume = adv
                human_stop_reason = None
                effective_max_attempts = int(t.get("retries", 0)) + 1
                save_tasks(root, tasks)
                record_flow_step(
                    root, t["id"], t["title"], 0, task_status="running", escalation_advice=adv,
                )
                debug_log(root, f"ESCALATION_AUTO_RESUME [{t['id']}]", adv, task_id=t["id"])
                print(
                    f"  ⚡ [熔断自动带诊断续跑 1/{max_resume_rounds}] 已生成根因诊断，启用「极简纯修错模式」带着诊断续跑（最多 {max_resume_rounds} 轮，同错立停、不再调 Kimi）...",
                    flush=True,
                )
                return True
            cached_escalation_advice = adv
            return False

        r_approved_hashes: set[str] = set()
        while True:
            # 每轮开始热加载 .ai/config.json，确保模型切换、L1 协助与熔断续跑开关即时生效
            cfg = load_config(root)
            max_total_attempts = max(int(cfg.get("max_retries", 3)), int(cfg.get("max_total_attempts", 6)))
            if not t.get("escalation_auto_resumed"):
                effective_max_attempts = max_total_attempts
            if int(t.get("retries", 0)) >= effective_max_attempts:
                if _try_arm_escalation_auto_resume():
                    continue
                break
            round_no = int(t.get("retries", 0)) + 1
            ckpt_stage = str(resume_ckpt.get("stage") or "") if resume_ckpt else ""
            ckpt_actor = str(resume_ckpt.get("actor") or "L3") if resume_ckpt else "L3"
            resume_ckpt = None  # 仅首轮消费断点

            print(f"  ▶ 第 {round_no}/{effective_max_attempts} 轮 [模式: {esc_stage}]" + (f" [断点续接: {ckpt_stage}]" if ckpt_stage else ""), flush=True)
            live_code_stage = "escalation_resume" if esc_stage == "escalation_resume" else "l3_code"
            update_live_state(
                root,
                status="running",
                task_id=t["id"],
                task_title=t["title"],
                stage=ckpt_stage or live_code_stage,
                esc_stage=esc_stage,
                auto_resumed=bool(t.get("escalation_auto_resumed")),
                round=round_no,
                max_retries=effective_max_attempts,
            )

            hit_max_steps = False
            plan_notes = ""
            l3_quota_err = ""
            round_prev_incomplete = bool(prev_round_incomplete or ckpt_stage == "l3_code")
            prev_round_incomplete = False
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
                """只在确定性检查发现异常时调用协调员（每任务最多自动调整编排 2 次，同问题不重复咨询；
                协调员判定为 code_defect 且未改动编排时不扣编排修改额度，避免误报耗尽额度导致后续误熔断）。
                返回 (outcome, message)：outcome ∈ updated|retry_gate|code_defect|retry_l3|human_needed。"""
                nonlocal feedback
                st = coordinator_state.setdefault(t["id"], {"count": 0, "defect_count": 0, "sigs": []})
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
                if int(st.get("defect_count", 0)) >= 3:
                    return "human_needed", (
                        "【需人工介入】协调员已连续 3 次核实问题属于代码实现缺陷而非任务编排问题，不再重复调用协调员。"
                    )
                st["sigs"].append(sig_now)
                print("  🧭 [环境/编排协调员] 确定性检查发现异常，调用独立 Kimi 会话协调（不修改业务代码、不调用 L1）...", flush=True)
                t_c0 = time.monotonic()
                decision = run_coordinator(root, cfg, t, issue_text, all_tasks=tasks)
                outcome, msg = apply_coordinator_decision(decision, t, root)
                if outcome in ("retry_l3", "code_defect"):
                    st["defect_count"] = int(st.get("defect_count", 0)) + 1
                else:
                    st["count"] = int(st["count"]) + 1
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
                # L3 编码前的确定性可执行性预检（0 Token）：先自动化解下游测试目录通配死锁，其余异常才交协调员。
                preflight_checked.add(t["id"])
                healed_dl, heal_note = _auto_heal_downstream_test_deadlock(root, t, tasks)
                if healed_dl:
                    save_tasks(root, tasks)
                    print(f"  🔧 [0-Token 死锁自愈] {heal_note}", flush=True)
                    debug_log(
                        root,
                        f"PREFLIGHT_AUTO_HEAL [{t['id']}]",
                        f"{heal_note}\nnew_verify_cmd={t.get('verify_cmd')}",
                        task_id=t["id"],
                    )
                    record_flow_step(
                        root, t["id"], t["title"], round_no, "preflight", "死锁自动化解", "local", "ok",
                        summary=heal_note[:240], detail=f"{heal_note}\n修正后验收命令：{t.get('verify_cmd')}",
                    )
                findings = preflight_task_feasibility(root, t, cfg, all_tasks=tasks)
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
            elif esc_stage == "escalation_resume":
                # 熔断后自动/手动带诊断续跑：使用极简纯修错提示词（仅传根因诊断 + 最新报错 + 文件白名单），大幅省 Token！
                diag_text = escalation_diag_for_resume or str(t.get("escalation_advice") or "").strip() or (feedback or "")
                cfg = load_config(root)
                selected_cmd, selected_role, _ = select_l3_cmd(cfg, t, feedback, prefer_standard_l3=True)
                code_model = command_display_name(selected_cmd, cfg, selected_role)
                print(f"  ⚡ [熔断定点修错] 第 {round_no} 轮：仅携带熔断根因诊断与报错，由 {code_model} 精准修复...", flush=True)
                record_flow_step(
                    root, t["id"], t["title"], round_no, "l3_code", "⚡ 熔断定点修错", code_model, "running",
                    summary="极简纯修错模式：仅按熔断诊断修复报错...", detail=diag_text[:1500],
                )
                hit_max_steps, plan_notes, l3_quota_err = l3_code(
                    root, cfg, t, feedback, surgical_diagnosis=diag_text, prefer_standard_l3=True
                )
                record_flow_step(
                    root, t["id"], t["title"], round_no, "l3_code", "⚡ 熔断定点修错", code_model,
                    "warn" if (hit_max_steps or l3_quota_err) else "ok",
                    duration_s=time.monotonic() - t_code0,
                    summary="L3 额度/余额不足中断，转上级收尾" if l3_quota_err else ("达到步数上限" if hit_max_steps else "已按熔断诊断完成定点修复"),
                    detail=l3_quota_err or diag_text[:1200],
                )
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
                    root, cfg, t, feedback, l2_plan=l2_plan_text, prefer_standard_l3=True, prev_incomplete=round_prev_incomplete, all_tasks=tasks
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
                update_live_state(
                    root,
                    stage="escalation_diag",
                    esc_stage="l1_takeover",
                    detail="正在生成熔断根因诊断与修复建议...",
                )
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
                            root, cfg, t, feedback, l2_plan=plan_txt, prefer_standard_l3=True, prev_incomplete=round_prev_incomplete, all_tasks=tasks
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
                        if _try_arm_escalation_auto_resume(existing_advice=human_stop_reason):
                            continue
                        break
                else:
                    # 默认未开启 L1 协助开关：仅由 Kimi 诊断，不消耗 L1 Token。
                    decision = kimi_propose_solution(root, cfg, t, feedback or "")
                    human_stop_reason = decision.get("plan") or "L3 与 L2 均未通过，Kimi 已给出诊断建议，请人类介入。"
                    print(f"  🛑 [Kimi 只诊断不改码 -> 停止等待人工] {human_stop_reason[:200]}", flush=True)
                    if _try_arm_escalation_auto_resume(existing_advice=human_stop_reason):
                        continue
                    break
            else:
                force_std_l3 = bool(t.get("escalation_auto_resumed"))
                sel_cmd, sel_role, sel_cloud = select_l3_cmd(cfg, t, feedback, prefer_standard_l3=force_std_l3)
                if sel_role == "L3-kimi":
                    # P0 职责分离：一旦 Kimi 亲自作为 L3-kimi 改码，本轮验收必须切独立终审会话，严禁自写自审！
                    actor = "L2"
                    print("  🔒 [职责分离] 本轮由 L3-kimi 改码，验收将自动转交独立 Kimi 终审会话。", flush=True)
                code_model = command_display_name(sel_cmd, cfg, sel_role) + ("（云端排错）" if sel_cloud else "")
                l3_label = "L3 排错" if sel_cloud else "L3 编码"
                record_flow_step(root, t["id"], t["title"], round_no, "l3_code", l3_label, code_model, "running", summary="云端模型定位并修复上一轮问题..." if sel_cloud else "正在编写与自测代码...")
                hit_max_steps, plan_notes, l3_quota_err = l3_code(root, cfg, t, feedback, prefer_standard_l3=force_std_l3, prev_incomplete=round_prev_incomplete, all_tasks=tasks)
                if sel_role == "L3-kimi" and last_l3_run_tag(t["id"]) == "L3-fix":
                    actor = "L3"
                    fb_cmd = list(cfg.get("l3_deepseek_cmd") or cfg.get("l3_retry_cmd") or DEFAULT_CONFIG["l3_cmd"])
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
            gate_now = time.time()
            update_live_state(
                root,
                stage="gates",
                role="Gate-boundary",
                binary="local",
                detail="检查文件边界与静态门禁",
                started_at=gate_now,
                last_activity_at=gate_now,
                elapsed_s=0.0,
                last_line="正在检查改动边界与静态预检...",
            )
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
            changed_preview = changed[:30]
            illegal_preview = illegal[:30]
            debug_log(
                root,
                f"GATE_BOUNDARY [{t['id']}] round={round_no}",
                (
                    f"hit_max_steps={hit_max_steps}\n"
                    f"changed({len(changed)})={changed_preview}" + (" ..." if len(changed) > 30 else "") + "\n"
                    f"allowed={t.get('files', [])}\n"
                    f"illegal({len(illegal)})={illegal_preview}" + (" ..." if len(illegal) > 30 else "")
                ),
                task_id=t["id"],
            )
            dropped_illegal: list[str] = []

            def _fail_round(stage_name: str, sig_val: str, short_summary: str, full_fb: str) -> Optional[str]:
                nonlocal feedback, esc_stage, prev_round_incomplete
                prev_round_incomplete = bool(hit_max_steps and stage_name in ("boundary", "verify"))
                raw_fb = full_fb
                if dropped_illegal and stage_name != "boundary":
                    dropped_show = dropped_illegal[:15]
                    more = f" 等共 {len(dropped_illegal)} 个" if len(dropped_illegal) > 15 else ""
                    boundary_note = (
                        f"\n\n[边界提醒] 本轮越界修改的 {dropped_show}{more} 已被自动回滚；"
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
                交由协调员诊断并只做高置信度安全修复。返回 recode|resolved|gate:<stage>|code|stop。"""
                nonlocal human_stop_reason, feedback
                feedback_file = write_failure_artifact(root, t["id"], round_no, stage_name, full_fb)
                record_env_orchestration_failure(
                    t, round_no, stage_name, failure_signature(stage_name, full_fb),
                    full_fb[-200:].replace("\n", " "), full_fb, feedback_file, category,
                )
                save_tasks(root, tasks)
                before_files = list(t.get("files") or [])
                outcome, msg = _consult_coordinator(full_fb)
                if outcome == "updated":
                    if list(t.get("files") or []) != before_files:
                        # 协调员扩容了白名单 files：必须交回 L3 编写新增文件（不推进 L2 升级、不原地空跑必挂门禁）
                        feedback = (
                            f"协调员已扩容本任务允许修改的白名单至 {t.get('files', [])}（{msg}）。\n"
                            "工作区已保留已有合法改动，请直接补齐新增白名单文件并跑通验收命令。"
                        )
                        print(f"  🔁 [白名单已扩容 -> 交回 L3 继续编写] 不升级 L2、不计 L3 失败，交由 L3 补齐新增白名单文件...", flush=True)
                        return "recode"
                    print(f"  🔁 [从当前门禁续跑] 协调员已安全修复编排，保留现有改动并直接重跑门禁（不重复编码、不增加重试次数）...", flush=True)
                    return "resolved"
                if outcome == "retry_gate":
                    return f"gate:{msg}"
                if outcome == "code_defect":
                    return "code"  # 协调员判定为代码缺陷：走正常 L3 修复流程（计入失败次数）
                human_stop_reason = msg
                return "stop"

            verify_cmd_preview = (t.get("verify_cmd") or cfg.get("verify_cmd") or "").strip()
            zero_diff_verified = False
            zero_diff_report = ""
            last_run_info = get_last_l3_run(t["id"])
            is_oos, oos_report = _is_out_of_scope_report(last_run_info)
            if is_oos:
                in_scope_oos = _oos_report_only_mentions_allowed_files(oos_report, t.get("files", []))
                if in_scope_oos:
                    local_oos_msg = (
                        f"你上报 BLOCKED_OUT_OF_SCOPE 提及的文件 {in_scope_oos} 已在当前白名单 {t.get('files', [])} 内，"
                        "无需协调员扩容。请直接在白名单内完成修改并跑通验收命令（无需修改则回复 NO_CHANGES_NEEDED）。"
                    )
                    print(f"  ⚡ [0-Token 白名单核实] L3 误报白名单内文件越界（{in_scope_oos}），已直接退回继续修改（不消耗协调员）。", flush=True)
                    record_flow_step(
                        root, t["id"], t["title"], round_no, "boundary", "白名单误报拦截", "local", "warn",
                        summary=f"上报文件 {in_scope_oos[:3]} 已在白名单内，0-Token 直接退回 L3", detail=oos_report,
                    )
                    _fail_round("boundary", failure_signature("boundary", local_oos_msg), local_oos_msg, local_oos_msg)
                    continue
                print("  🧭 [白名单/编排冲突上报] L3 发现失败根因超出白名单或涉及下游任务，正在自动交由协调员调整编排...", flush=True)
                oos_issue = (
                    f"【L3 主动上报白名单/任务编排冲突 (BLOCKED_OUT_OF_SCOPE)】\n"
                    f"允许修改的白名单：{t.get('files', [])}\n"
                    f"当前验收命令：{verify_cmd_preview}\n\n"
                    f"L3 现场排查结论：\n{oos_report}"
                )
                record_flow_step(
                    root, t["id"], t["title"], round_no, "boundary", "白名单/编排冲突上报", "local", "warn",
                    summary="L3 报告失败根因在白名单外，自动转交协调员修正任务编排", detail=oos_report,
                )
                coord_outcome, coord_msg = _consult_coordinator(oos_issue)
                if coord_outcome == "updated":
                    feedback = (
                        f"协调员已修正任务编排（{coord_msg}）；当前允许修改的白名单：{t.get('files', [])}。\n"
                        "工作区已保留已有合法改动，请直接基于新编排继续完成实现并跑通验收命令。"
                    )
                    print(f"  🔁 [编排已自愈 -> 交回 L3 重跑] {coord_msg}", flush=True)
                    continue
                if coord_outcome == "retry_gate":
                    _retry_current_gate(coord_msg)
                    continue
                if coord_outcome == "code_defect":
                    _fail_round(
                        "boundary",
                        failure_signature("boundary", coord_msg),
                        coord_msg,
                        (
                            f"协调员核实无需扩白名单：{coord_msg}\n"
                            f"请严格运行当前验收命令 `{verify_cmd_preview}`：若已全绿且零缺口请直接输出 `NO_CHANGES_NEEDED`；"
                            f"否则仅修改白名单内文件 {t.get('files', [])}。"
                        ),
                    )
                    continue
                human_stop_reason = f"【白名单/任务编排冲突（协调员判定需确认）】\n{coord_msg}\n\nL3 现场定位：\n{oos_report}"
                record_flow_step(
                    root, t["id"], t["title"], round_no, "boundary", "边界检查", "local", "reject",
                    summary="任务白名单/验收命令存在跨任务冲突，需确认", detail=human_stop_reason,
                    outcome="rejected", reject_by="任务编排冲突拦截", reject_reason=human_stop_reason,
                )
                t["retries"] = round_no
                save_tasks(root, tasks)
                break

            if not changed:
                ok_zero, z_report = _is_verified_zero_diff_candidate(
                    t,
                    last_run_info,
                    verify_cmd_preview,
                    hit_max_steps=hit_max_steps,
                    no_review=bool(no_review or t.get("skip_review", False)),
                )
                if ok_zero:
                    zero_diff_verified = True
                    zero_diff_report = z_report
                    print("  ✓ [核查零改动放行候选] L3 确认现有代码已满足契约（无需修改），转入验收命令实测核验...", flush=True)
                else:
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
                    ill_show = illegal[:15]
                    more_ill = f" 等共 {len(illegal)} 个" if len(illegal) > 15 else ""
                    warn_msg = f"已仅回滚越界文件 {ill_show}{more_ill}，保留 {len(legal_entries)} 个白名单合法改动继续执行门禁（节省整轮重跑）"
                    print(f"  🧹 [精准越界清理] {warn_msg}", flush=True)
                    record_flow_step(
                        root, t["id"], t["title"], round_no, "boundary", "边界检查", "local", "warn",
                        summary=f"已自动清回 {len(illegal)} 个越界文件，保留 {len(legal_entries)} 个合法改动继续", detail=warn_msg,
                    )
                else:
                    ill_show = illegal[:15]
                    more_ill = f" 等共 {len(illegal)} 个" if len(illegal) > 15 else ""
                    msg = f"仅改动了白名单外文件：{ill_show}{more_ill}（已精准回滚），无合法文件改动，仅允许：{t['files']}"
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
                    summary="核查通过（0 文件需修改，进入实测验收）" if zero_diff_verified else f"通过（共改动 {len(changed)} 个白名单文件）",
                )

            # 1.5 0-Token 极速静态预检（秒拦语法错/非法JSON/临时文件/硬编码真实密钥，省去空跑测试与 R/L2 Token）
            fast_ok, fast_report = run_fast_static_precheck(root, changed)
            if not fast_ok:
                print(f"  ⚡ [0-Token 快速预检拦截] {fast_report}", flush=True)
                record_flow_step(
                    root, t["id"], t["title"], round_no, "lint", "极速语法/安全预检", "local", "reject",
                    summary="0-Token 预检发现语法或安全硬错误", detail=fast_report,
                    outcome="rejected", reject_by="极速语法/安全预检", reject_reason=fast_report,
                )
                stop_reason = _fail_round("lint", failure_signature("lint", fast_report), fast_report[:200], fast_report)
                if stop_reason:
                    human_stop_reason = stop_reason
                    break
                continue

            # 1.5 前端 TSX/HTML ↔ CSS 样式契约检查（0 Token 门禁，<0.05s，自动跳过 Tailwind/CSS Modules，杜绝类名断链与按钮隐身）
            css_ok, css_err = check_task_css_contract_gate(root, cfg, t, tasks, [rel for _, rel in changed])
            if not css_ok:
                print(f"  [前端样式契约未通过] 第 {round_no} 次打回（0 Token 本地拦截）...", flush=True)
                debug_log(root, f"GATE_CSS_CONTRACT [{t['id']}] round={round_no}", css_err, task_id=t["id"])
                record_flow_step(
                    root, t["id"], t["title"], round_no, "boundary", "前端样式契约检查", "local", "reject",
                    summary="发现 TSX/HTML 与 CSS 断链", detail=css_err,
                    outcome="rejected", reject_by="前端样式契约门禁", reject_reason=css_err[:600],
                )
                stop_reason = _fail_round(
                    "css_contract",
                    failure_signature("css_contract", css_err),
                    css_err[:240],
                    css_err,
                )
                if stop_reason:
                    human_stop_reason = stop_reason
                    break
                continue

            # 2. 可选静态检查（0 Token 门禁；自动按本任务改动文件增量收窄，避免被老项目无关存量技术债死锁）
            raw_lint_cmd = (t.get("lint_cmd") or cfg.get("lint_cmd") or "").strip()
            if raw_lint_cmd:
                lint_cmd, lint_is_scoped, lint_skip_note = _scope_lint_cmd_to_changed(root, raw_lint_cmd, changed)
                if lint_is_scoped and not lint_cmd:
                    print(f"  ✓ [门禁 2/3] {lint_skip_note}", flush=True)
                    record_flow_step(
                        root, t["id"], t["title"], round_no, "lint", "静态检查", "local", "ok",
                        summary=lint_skip_note,
                    )
                else:
                    scope_tag = "（增量仅查本任务改动文件）" if lint_is_scoped else ""
                    print(f"  · [门禁 2/3] 运行静态检查{scope_tag}：{lint_cmd}", flush=True)
                    lint_timeout_s = max(15, int(cfg.get("lint_timeout_s", 120)))
                    lint_start_wall = time.time()
                    update_live_state(
                        root,
                        stage="gates",
                        role="Gate-lint",
                        binary="local",
                        detail=f"运行静态检查{scope_tag}：{lint_cmd[:90]}",
                        started_at=lint_start_wall,
                        last_activity_at=lint_start_wall,
                        elapsed_s=0.0,
                        last_line=f"$ {lint_cmd[:180]}",
                    )
                    record_flow_step(
                        root, t["id"], t["title"], round_no, "lint", "静态检查", "local", "running",
                        summary=f"正在运行{scope_tag}：{lint_cmd[:100]}",
                    )
                    t_l0 = time.monotonic()
                    lcode, lout, lerr, _ = run_gate_shell(
                        lint_cmd,
                        cwd=root,
                        timeout_s=lint_timeout_s,
                        on_output=lambda ln: update_live_state(
                            root, last_activity_at=time.time(), elapsed_s=round(time.monotonic() - t_l0, 1), last_line=ln,
                        ),
                        on_heartbeat=lambda el: update_live_state(root, elapsed_s=el),
                    )
                    # 安全回退：若增量调用 linter 可执行文件失败（如 127 命令不存在），自动回退执行原始全仓 lint_cmd
                    if lcode != 0 and lint_is_scoped and (
                        lcode == 127
                        or any(k in (lout + "\n" + lerr).lower() for k in ("command not found", "err_pnpm_recursive_exec", "could not determine executable"))
                    ):
                        print(f"  ⚠️ [增量静态检查回退] 改用原始静态检查命令：{raw_lint_cmd}", flush=True)
                        lint_cmd = raw_lint_cmd
                        lint_is_scoped = False
                        lcode, lout, lerr, _ = run_gate_shell(
                            lint_cmd,
                            cwd=root,
                            timeout_s=lint_timeout_s,
                            on_output=lambda ln: update_live_state(
                                root, last_activity_at=time.time(), elapsed_s=round(time.monotonic() - t_l0, 1), last_line=ln,
                            ),
                            on_heartbeat=lambda el: update_live_state(root, elapsed_s=el),
                        )
                    debug_log(
                        root,
                        f"GATE_LINT [{t['id']}] round={round_no} | code={lcode} | scoped={lint_is_scoped}",
                        f"cmd={lint_cmd}\n\n[STDOUT]\n{lout}\n\n[STDERR]\n{lerr}",
                        task_id=t["id"],
                    )
                    if lcode != 0:
                        full_log = full_failure_log(lout, lerr)
                        # 存量报错归属核验兜底：若 100% 报错均位于本任务未改动且不在白名单内的老文件，透明提示但不死锁
                        is_pure_legacy, legacy_files = (
                            _lint_errors_are_all_untouched_legacy(root, full_log, changed, list(t.get("files") or []))
                            if not lint_is_scoped
                            else (False, [])
                        )
                        if is_pure_legacy:
                            preview_legacy = ", ".join(legacy_files[:5]) + (f" 等 {len(legacy_files)} 个文件" if len(legacy_files) > 5 else "")
                            legacy_note = (
                                f"本任务改动文件 0 报错；全仓静态检查仅在 {len(legacy_files)} 个未改动存量文件报错（{preview_legacy}），"
                                "已放行当前任务（如需清理全仓旧债，可单独用 Quick 快修一次性修复）"
                            )
                            print(f"  ℹ️ [静态检查放行·存量旧债] {legacy_note}", flush=True)
                            record_flow_step(
                                root, t["id"], t["title"], round_no, "lint", "静态检查", "local", "ok",
                                duration_s=time.monotonic() - t_l0,
                                summary=f"改动文件通过（另有 {len(legacy_files)} 个存量老文件待清理）",
                                detail=legacy_note,
                            )
                        else:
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
                                if verdict == "recode":
                                    continue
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
                    else:
                        record_flow_step(
                            root, t["id"], t["title"], round_no, "lint", "静态检查", "local", "ok",
                            duration_s=time.monotonic() - t_l0,
                            summary="通过（增量检查本任务改动文件）" if lint_is_scoped else "通过",
                        )

            # 3. 确定性测试硬校验（若 verify_cmd 夹带全仓 lint 子段，仅增量收窄 lint 段，check/build/单测原样严跑）
            raw_verify_cmd = (t.get("verify_cmd") or cfg.get("verify_cmd") or "").strip()
            verify_cmd, verify_lint_scoped = _scope_verify_cmd_lint_parts(root, raw_verify_cmd, changed)
            verify_pass_summary = ""
            if verify_cmd:
                vscope_tag = "（内含 lint 段已增量收窄）" if verify_lint_scoped else ""
                print(f"  · [门禁 3/3] 运行验收命令{vscope_tag}：{verify_cmd}", flush=True)
                verify_timeout_s = max(20, int(cfg.get("verify_timeout_s", 180)))
                verify_start_wall = time.time()
                update_live_state(
                    root,
                    stage="gates",
                    role="Gate-verify",
                    binary="local",
                    detail=f"运行验收命令{vscope_tag}：{verify_cmd[:90]}",
                    started_at=verify_start_wall,
                    last_activity_at=verify_start_wall,
                    elapsed_s=0.0,
                    last_line=f"$ {verify_cmd[:180]}",
                )
                record_flow_step(
                    root, t["id"], t["title"], round_no, "verify", "单元测试", "local", "running",
                    summary=f"正在运行{vscope_tag}：{verify_cmd[:100]}",
                )
                t_v0 = time.monotonic()
                vcode, vout, verr, _ = run_gate_shell(
                    verify_cmd,
                    cwd=root,
                    timeout_s=verify_timeout_s,
                    on_output=lambda ln: update_live_state(
                        root, last_activity_at=time.time(), elapsed_s=round(time.monotonic() - t_v0, 1), last_line=ln,
                    ),
                    on_heartbeat=lambda el: update_live_state(root, elapsed_s=el),
                )
                if vcode != 0 and verify_lint_scoped and (
                    vcode == 127
                    or any(k in (vout + "\n" + verr).lower() for k in ("command not found", "err_pnpm_recursive_exec", "could not determine executable"))
                ):
                    print(f"  ⚠️ [验收内嵌增量 lint 回退] 改用原始验收命令：{raw_verify_cmd}", flush=True)
                    verify_cmd = raw_verify_cmd
                    verify_lint_scoped = False
                    vcode, vout, verr, _ = run_gate_shell(
                        verify_cmd,
                        cwd=root,
                        timeout_s=verify_timeout_s,
                        on_output=lambda ln: update_live_state(
                            root, last_activity_at=time.time(), elapsed_s=round(time.monotonic() - t_v0, 1), last_line=ln,
                        ),
                        on_heartbeat=lambda el: update_live_state(root, elapsed_s=el),
                    )
                debug_log(
                    root,
                    f"GATE_VERIFY [{t['id']}] round={round_no} | code={vcode} | lint_scoped={verify_lint_scoped}",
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
                        if verdict == "recode":
                            continue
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
                verify_pass_summary = ((vout or "") + ("\n" + verr if verr else "")).strip()[-1000:]
                record_flow_step(root, t["id"], t["title"], round_no, "verify", "单元测试", "local", "ok", duration_s=time.monotonic() - t_v0, summary="全部测试通过")

            # 4. R 初审 -> 终审（热加载最新模型配置，保证中途改模型立刻生效）
            cfg = load_config(root)
            handoff = ""
            lesson = ""
            if not no_review and not t.get("skip_review", False):
                if zero_diff_verified and not changed:
                    diff_text = (
                        "[无代码改动核查通过模式]\n"
                        "本轮工作区无新增代码改动（现有代码已满足契约或已提前落盘）。请结合下方 L3 逐项核查结论与本地验收命令实测通过证据判断是否满足验收标准；"
                        "若确认全部验收点已满足则 approved=true，不得仅因无 Diff 打回；若发现仍有未落盘缺口则 approved=false 并指出具体缺口。\n\n"
                        f"[L3 核查报告]\n{zero_diff_report or '（已核查确认满足契约）'}\n\n"
                        f"[本地验收命令实测通过 (exit=0)]\n命令：{verify_cmd or '(allow_empty_diff)'}\n输出：\n{verify_pass_summary or '(exit=0)'}"
                    )
                else:
                    diff_text = get_business_focused_diff(root, changed, cfg)
                r_model = command_display_name(cfg["r_cmd"], cfg, "R-review")

                if zero_diff_verified and not changed:
                    r_ok, r_reason = True, "0 代码改动（核查通过模式），跳过 Diff 检查直接进入 L2 内容验收"
                    print(f"  ⏩ [R 跳过] {r_reason}", flush=True)
                    record_flow_step(
                        root, t["id"], t["title"], round_no, "r_review", "R 代码检查", "local", "ok",
                        summary="0 代码改动（核查模式），跳过 Diff 检查",
                    )
                elif skip_r_for_resume:
                    r_ok, r_reason = True, "上次已通过 R 代码检查（断点续接直接进入上级验收）"
                    print(f"  ⏩ [断点续接] {r_reason}", flush=True)
                else:
                    save_checkpoint(root, t["id"], round_no, "r_review", actor, esc_stage)
                    update_live_state(root, stage="r_review", detail="代码检查员 R 审查代码中")
                    record_flow_step(root, t["id"], t["title"], round_no, "r_review", "R 代码检查", r_model, "running", summary="正在审查代码质量...")
                    t_r0 = time.monotonic()
                    full_diff_text = get_filtered_diff(root, changed, cfg, truncate=False)
                    r_ok, r_reason, r_invalid = r_code_review(root, cfg, t, full_diff_text, approved_hashes=r_approved_hashes)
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

                # 可选：Playwright 无头浏览器实测巡检（默认仅在最后一个 UI 任务触发，省时间省 Token；截图直接交给 L2 看图验收）
                runtime_evidence = ""
                inspect_screenshots: list[str] = []
                final_ui_now = is_final_ui_task(tasks, t)
                inspect_res = run_browser_inspect(root, cfg, t, round_no=round_no, is_final_ui=final_ui_now)
                if inspect_res.get("skipped_reason") == "deferred_until_final_ui_task":
                    print("  ℹ️ [省 Token 策略] 非最后一个 UI 任务，暂缓看图巡检（将在最后一个 UI 任务统一看图验收）。", flush=True)
                if inspect_res.get("ran"):
                    bi_st = str(inspect_res.get("status") or "warn")
                    bi_sum = str(inspect_res.get("summary") or "")
                    bi_ev = str(inspect_res.get("evidence_text") or bi_sum)
                    bi_dur = float(inspect_res.get("duration_s") or 0.0)
                    inspect_screenshots = list(inspect_res.get("screenshots") or [])
                    print(f"  🌐 [Playwright 浏览器巡检] {bi_sum} ({bi_dur}s, 截图 {len(inspect_screenshots)} 张)", flush=True)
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
                    review_model = command_display_name(cfg["final_review_cmd"], cfg, "Kimi-review")
                    print(f"  [R 代码检查通过] L2 亲自修改的代码 -> 转交独立 Kimi 会话 ({review_model}) 终审...", flush=True)
                    update_live_state(root, stage="l2_review", detail="L2 亲自改码，由 Kimi 独立终审中")
                    record_flow_step(root, t["id"], t["title"], round_no, "l2_review", "Kimi 独立终审", review_model, "running", summary="正在由独立 Kimi 会话审查 L2 代码...")
                    t_rev0 = time.monotonic()
                    ok, reason, handoff, lesson = kimi_review(root, cfg, t, diff_text, runtime_evidence=runtime_evidence, screenshot_paths=inspect_screenshots or None)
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
                    print(f"  [R 代码检查通过] {r_reason[:120]} -> 转交 L2 ({l2_model}) {'看图验收视觉与效果' if inspect_screenshots else '验收内容与效果'}...", flush=True)
                    update_live_state(root, stage="l2_review", detail="L2 看图验收视觉与效果中" if inspect_screenshots else "L2 验收功能内容与效果中")
                    record_flow_step(root, t["id"], t["title"], round_no, "l2_review", "L2 内容验收", l2_model, "running", summary="正在看图验收视觉效果与功能..." if inspect_screenshots else "正在验收功能内容与效果...")
                    t_l20 = time.monotonic()
                    ok, reason, handoff, lesson, _, infra_error = l2_review(root, cfg, t, diff_text, r_note=r_reason, runtime_evidence=runtime_evidence, screenshot_paths=inspect_screenshots or None)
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
            t.pop("escalation_auto_resumed", None)
            save_tasks(root, tasks)
            clear_checkpoint(root, only_task=t["id"])
            append_memory(root, t["id"], t["title"], handoff or f"由 {actor} 完成并通过校验", lesson)
            record_flow_step(
                root, t["id"], t["title"], round_no, "commit", "提交入库", "git", "ok",
                summary=(
                    f"现有代码核查通过（0 文件需提交，执行者：{actor}）"
                    if (zero_diff_verified and not changed)
                    else f"已提交 {len(changed)} 个文件并沉淀记忆（执行者：{actor}）"
                ),
                task_status="done", outcome="passed",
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
            elif cached_escalation_advice:
                advice = cached_escalation_advice
            elif t.get("escalation_auto_resumed"):
                # 熔断前已经生成过一次根因诊断并续跑过，停机时严禁再次调 Kimi/L1 重复诊断浪费 Token！直接展示最新具体报错。
                latest_err = (feedback or "未知失败").strip()[:2200]
                advice = f"【熔断后续跑仍未通过，已直接停机（未重复调用高阶诊断省 Token）】\n\n最新打回 / 报错：\n{latest_err}"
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

        # 全部 Task 均已完成且未触发熔断/欠费停机时：先更新运行指南与 README，再安全推送功能分支
        all_tasks_done = bool(tasks) and all(t.get("status") == "done" for t in tasks)
        if all_tasks_done and done_count > 0 and not blocked_ids and not l3_quota_stop_reason:
            try:
                guide = load_run_guide(root)
                if guide.get("source") == "auto" and (guide.get("run_cmd") or guide.get("install_cmd") or guide.get("app_type") == "extension"):
                    guide = save_run_guide(root, guide, source="auto")
                rd_changed, rd_msg = sync_readme_run_section(root, guide, force=False)
                if rd_changed:
                    stage_and_commit(root, [("??", "README.md")], "docs: 更新项目运行与启动指南 (README.md)")
                    print(f"\n📖 [交付指南] {rd_msg}（已自动提交）", flush=True)
                if guide.get("run_cmd"):
                    url_part = f" | 访问：{guide['expected_url']}" if guide.get("expected_url") else ""
                    print(
                        f"🚀 [如何运行本项目] {guide.get('icon', '📦')} {guide.get('app_type_label', '')} → `{guide['run_cmd']}`{url_part}\n"
                        f"   （在 AI Team Studio 顶部点击「▶ 运行」即可一键启动体验！）",
                        flush=True,
                    )
                elif guide.get("app_type") == "extension" and guide.get("summary"):
                    print(f"🚀 [如何运行本项目] {guide.get('icon', '🧩')} {guide.get('app_type_label', '')} → {guide['summary']}", flush=True)
            except Exception as exc:
                debug_log(root, "DELIVERY_GUIDE_WARN", str(exc))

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


def _infer_smart_quick_verify_cmd(
    root: Path,
    changed: list[tuple[str, str]],
    explicit_verify: str,
    default_verify: str,
) -> str:
    """为未手填 verify_cmd 的独立 Quick 快修自动推导轻量定向校验命令，避免改 1 行前端 JS 却跑 544 个全量后端 pytest。"""
    if explicit_verify.strip():
        return explicit_verify.strip()
    paths = [rel for _, rel in changed if rel]
    if not paths:
        return default_verify.strip()

    venv_py = (
        ".venv/bin/python"
        if (root / ".venv/bin/python").is_file()
        else ("backend/.venv/bin/python" if (root / "backend/.venv/bin/python").is_file() else "python3")
    )
    venv_pytest = (
        ".venv/bin/pytest"
        if (root / ".venv/bin/pytest").is_file()
        else ("backend/.venv/bin/pytest" if (root / "backend/.venv/bin/pytest").is_file() else "")
    )

    cmds: list[str] = []
    js_files = [p for p in paths if p.endswith((".js", ".mjs", ".cjs")) and (root / p).is_file()]
    if js_files and shutil.which("node"):
        cmds.append(" && ".join(f"node --check {shlex.quote(p)}" for p in js_files[:8]))
        js_tests: list[str] = []
        for p in js_files:
            pp = root / p
            if p.endswith((".test.mjs", ".test.js")):
                js_tests.append(p)
            else:
                for cand in (pp.with_name(f"{pp.stem}.test.mjs"), pp.with_name(f"{pp.stem}.test.js")):
                    if cand.is_file():
                        js_tests.append(cand.relative_to(root).as_posix())
        js_tests = list(dict.fromkeys(js_tests))
        if js_tests:
            cmds.append("node --test " + " ".join(shlex.quote(t) for t in js_tests[:5]))

    py_files = [p for p in paths if p.endswith(".py") and (root / p).is_file()]
    if py_files:
        cmds.append(f"{venv_py} -m py_compile " + " ".join(shlex.quote(p) for p in py_files[:12]))
        py_tests: list[str] = []
        for p in py_files:
            pp = root / p
            name = pp.name
            if name.startswith("test_") or name.endswith("_test.py"):
                py_tests.append(p)
            else:
                for cand in (
                    pp.with_name(f"test_{pp.stem}.py"),
                    pp.parent / "tests" / f"test_{pp.stem}.py",
                    root / "tests" / f"test_{pp.stem}.py",
                    root / "backend" / "tests" / f"test_{pp.stem}.py",
                ):
                    if cand.is_file():
                        py_tests.append(cand.relative_to(root).as_posix())
        py_tests = list(dict.fromkeys(py_tests))
        if py_tests:
            if venv_pytest:
                cmds.append(f"{venv_pytest} -q " + " ".join(shlex.quote(t) for t in py_tests[:6]))
            else:
                cmds.append(f"{venv_py} -m unittest " + " ".join(shlex.quote(t) for t in py_tests[:6]) + " -v")

    if cmds:
        return " && ".join(cmds)

    # 仅改了纯静态 HTML/CSS/文档时，不再拖入沉重的全量后端 pytest
    if all(p.endswith((".html", ".css", ".scss", ".md", ".json", ".txt")) for p in paths):
        return ""

    dv = default_verify.strip()
    if dv.startswith("python3 -m pytest") and venv_py != "python3":
        dv = dv.replace("python3 -m pytest", f"{venv_py} -m pytest", 1)
    return dv


def quick_fix(
    root: Path,
    goal: str,
    files: Optional[list[str]] = None,
    verify_cmd_override: Optional[str] = None,
    no_review: bool = False,
    no_commit: bool = False,
    allow_dirty: bool = False,
    for_task: Optional[str] = None,
    images: Optional[list[str]] = None,
) -> None:
    """轻量快修模式：支持独立快修、附带截图视觉定位、或通过 --for-task 绑定任务（快修完自动交由 L2 验收并同步标记该任务 done）。"""
    cfg = ensure_initialized(root)
    if not allow_dirty:
        dirty = get_changed_files(root)
        if dirty:
            preview = ", ".join(rel for _, rel in dirty[:5])
            sys.exit(f"工作区存在未提交改动（{preview} 等 {len(dirty)} 个文件），请先 commit/stash 或传 `--allow-dirty`。")

    img_paths = resolve_attached_images(root, images)
    if img_paths:
        print(f"  🖼 [Quick 附带 {len(img_paths)} 张截图] 正在由视觉模型提炼界面/报错要点供快修精准定位...", flush=True)
        visual_brief = describe_images_for_text_model(root, cfg, img_paths, user_intent=goal)
        if visual_brief:
            goal = f"{goal}\n\n[视觉模型看图提炼的现场要点]\n{visual_brief}"
        else:
            goal = f"{goal}\n{format_images_prompt_block(root, img_paths, purpose='bug')}"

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
    quick_ds = cfg.get("l3_deepseek_cmd") or cfg.get("l3_retry_cmd") or DEFAULT_CONFIG["l3_cmd"]
    quick_cfg["l3_deepseek_cmd"] = list(quick_ds)
    quick_cfg["l3_cmd"] = list(quick_ds)
    quick_steps = max(40, int(cfg.get("quick_max_steps", 40)))
    quick_cfg["l3_max_steps"] = quick_steps
    quick_cfg["l3_retry_max_steps"] = quick_steps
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
        explicit_verify = (verify_cmd_override or "").strip()
        default_verify = str(cfg.get("verify_cmd", "") or "").strip()
        verify_cmd = explicit_verify
        allowed_files = files or []
        flow_tid = "quick"
        task = {
            "id": "quick",
            "title": goal[:60],
            "criteria": goal,
            "files": allowed_files if allowed_files else ["*"],
            "context_files": allowed_files,
            "spec_excerpt": (
                "轻量快修任务：只修用户指定的这一个问题，最小改动直击根因！"
                "严禁在对话内运行全量测试套件（如整仓 pytest）、严禁顺手修改与本次问题无关的历史文件或旧测试、严禁修改 .ai/ 目录。"
            ),
            "verify_cmd": verify_cmd or "自动按改动文件执行轻量定向校验（严禁在对话内跑全量 pytest）",
            "attempt_history": [],
        }
        print(f"\n>>> [Quick 快修] {goal}")
        feedback = None

    base_retries = max(3, int(cfg.get("max_retries", 3)))
    max_retries = base_retries + 1  # 第 3 轮仍被打回时自动再多给 1 轮兜底（共 4 轮）
    run_start_iso = now_iso()
    quick_esc_stage = "l3_normal"
    l2_takeover_used = False
    r_approved_hashes: set[str] = set()
    early_stop_reason = ""
    rounds_executed = 0

    for round_no in range(1, max_retries + 1):
        rounds_executed = round_no
        live_cfg = load_config(root)
        quick_ds = live_cfg.get("l3_deepseek_cmd") or live_cfg.get("l3_retry_cmd") or DEFAULT_CONFIG["l3_cmd"]
        live_cfg["l3_mode"] = "cloud"
        live_cfg["l3_deepseek_cmd"] = list(quick_ds)
        live_cfg["l3_cmd"] = list(quick_ds)
        quick_steps = max(40, int(live_cfg.get("quick_max_steps", 40)))
        live_cfg["l3_max_steps"] = quick_steps
        live_cfg["l3_retry_max_steps"] = quick_steps
        cfg = live_cfg

        # 第 2 轮起检测是否连续两轮打回原因相同：同错直接升级 L2 亲自接管，不同错继续便宜 L3 极简修错
        hist_q = task.get("attempt_history") or []
        if round_no >= 2 and len(hist_q) >= 2 and not l2_takeover_used:
            same_err, why = judge_same_failure_reason(root, cfg, task, hist_q[-2], hist_q[-1])
            if same_err:
                quick_esc_stage = "l2_takeover"
                print(f"  🚨 [Quick 同错止损 -> L2 亲自接管] 连续两轮打回原因相同（{why}），切换 L2 亲自下场极简修错！", flush=True)
            else:
                quick_esc_stage = "l3_normal"
                if round_no == max_retries:
                    print(f"  🔁 [Quick 自动续修第 {round_no}/{max_retries} 轮] 上轮暴露新问题（{why}），自动追加 1 轮极简修错收尾...", flush=True)
        elif round_no == max_retries:
            print(f"  🔁 [Quick 自动续修第 {round_no}/{max_retries} 轮] 前 {base_retries} 轮未通过，自动追加 1 轮收尾...", flush=True)

        print(f"  ▶ 第 {round_no}/{max_retries} 轮 [模式: {quick_esc_stage}]", flush=True)
        update_live_state(
            root,
            status="running",
            task_id=flow_tid,
            task_title=task["title"],
            stage="l3_code",
            esc_stage=quick_esc_stage,
            round=round_no,
            max_retries=max_retries,
        )
        task["retries"] = round_no - 1
        t_c0 = time.monotonic()
        hit_max_steps = False
        plan_notes = ""
        qerr = ""
        if quick_esc_stage == "l2_takeover":
            l2_takeover_used = True
            quick_esc_stage = "l3_normal"
            actor = "L2"
            code_model = command_display_name(cfg["l2_cmd"], cfg, "L2-fix")
            record_flow_step(root, flow_tid, task["title"], round_no, "l3_code", "L2 亲自修复", code_model, "running", summary="同错触发 L2 亲自下场极简修错...")
            l2_ok = l2_direct_fix(root, cfg, task, feedback or goal)
            record_flow_step(
                root, flow_tid, task["title"], round_no, "l3_code", "L2 亲自修复", code_model,
                "ok" if l2_ok else "reject",
                duration_s=time.monotonic() - t_c0,
                summary="L2 亲自修复完成" if l2_ok else "L2 亲修调用失败",
            )
            if not l2_ok:
                break
        else:
            actor = "L3"
            selected_cmd, selected_role, _ = select_l3_cmd(cfg, task, feedback, prefer_standard_l3=True)
            code_model = command_display_name(selected_cmd, cfg, selected_role)
            ws_fp_before_quick = _workspace_content_fingerprint(root)
            record_flow_step(root, flow_tid, task["title"], round_no, "l3_code", "Quick 快修编码", code_model, "running", summary="Quick 快修编码中...")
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
            last_q_run = get_last_l3_run(flow_tid) or {}
            if not qerr and last_q_run.get("code") == 125 and _workspace_content_fingerprint(root) == ws_fp_before_quick:
                loop_msg = "L3 本轮陷入只读/调试死循环（未对代码做任何新修改），已提前截停避免空烧 Token。"
                print(f"  🛑 [Quick 防死循环拦截] {loop_msg}", flush=True)
                record_flow_step(
                    root, flow_tid, task["title"], round_no, "boundary", "防死循环护栏", "local", "reject",
                    summary="本轮未改代码已提前截停", detail=plan_notes or loop_msg,
                    outcome="rejected", reject_by="防死循环护栏", reject_reason=loop_msg,
                )
                if not l2_takeover_used and round_no < max_retries:
                    quick_esc_stage = "l2_takeover"
                    feedback = (feedback or goal) + f"\n\n[上轮截停说明] {loop_msg}"
                    print("  🚀 [Quick 升级接管] 下一轮交由 L2 亲自下场直接修改代码...", flush=True)
                    continue
                break
        changed = get_changed_files(root)
        debug_log(root, f"QUICK_BOUNDARY round={round_no}", f"changed={changed}\nallowed={allowed_files}", task_id=flow_tid)

        zero_diff_quick = False
        zero_diff_quick_report = ""
        if not changed:
            last_run_q = get_last_l3_run(flow_tid)
            is_oos_q, oos_rep_q = _is_out_of_scope_report(last_run_q)
            if is_oos_q:
                diag_detail = (plan_notes or oos_rep_q or "").strip()
                msg = f"AI 已定位为本机环境或白名单外依赖问题，无需修改项目源码：\n{diag_detail}"
                print(f"  🧭 [Quick 环境/范围外问题停机] {msg}", flush=True)
                record_flow_step(
                    root, flow_tid, task["title"], round_no, "boundary", "环境/范围诊断", "local", "reject",
                    summary="定位为本机环境/外部依赖问题（未改动代码）", detail=diag_detail,
                    outcome="rejected", reject_by="环境/外部依赖诊断", reject_reason=msg,
                )
                early_stop_reason = f"第 {round_no} 轮已定位为本机环境/外部依赖问题并停止（未修改源码）"
                break
            ok_qz, qz_rep = _is_verified_zero_diff_candidate(
                task,
                last_run_q,
                verify_cmd if linked_task is not None else "",
                hit_max_steps=hit_max_steps,
                no_review=no_review,
            )
            if ok_qz and linked_task is not None:
                zero_diff_quick = True
                zero_diff_quick_report = qz_rep
                print("  ✓ [Quick 核查零改动候选] L3 确认代码已满足任务要求，转入验收命令与任务验收核实...", flush=True)
            elif linked_task is None and last_run_q and int(last_run_q.get("code", 1)) == 0 and "no_changes_needed" in str(last_run_q.get("raw") or ""):
                # 独立 Quick 经实测确认代码本身无报错（如退出码 143 SIGTERM 或问题已不存在），清晰回报核查结论，不误报熔断！
                diag_detail = (plan_notes or qz_rep or str(last_run_q.get("tail") or "")).strip()
                print(f"  ✅ [Quick 核查结论：代码无需修改] {diag_detail}", flush=True)
                record_flow_step(
                    root, flow_tid, task["title"], round_no, "commit", "核查完成（无需改码）", "local", "ok",
                    summary="经实测代码本身无报错，无需修改", detail=diag_detail,
                    task_status="done", outcome="passed",
                )
                clear_live_state(root)
                print_report(root, since_iso=run_start_iso, header="Quick 核查简报（无需改码）")
                return
            else:
                diag_detail = (plan_notes or (str((last_run_q or {}).get("tail") or "").strip())).strip()
                msg = "Quick 未修改任何文件，已提前停止。" + (f"\n{diag_detail}" if diag_detail else "")
                print(f"  🛑 [Quick 零改动停机] {msg}", flush=True)
                record_flow_step(
                    root, flow_tid, task["title"], round_no, "boundary", "边界检查", "local", "reject",
                    summary="未产生代码改动已停止", detail=diag_detail or msg,
                    outcome="rejected", reject_by="零改动停机门禁", reject_reason=msg,
                )
                early_stop_reason = f"第 {round_no} 轮未修改任何文件已提前停止"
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
                    task["attempt_history"].append({"round": round_no, "stage": "boundary", "sig": failure_signature("boundary", msg), "summary": msg[:200], "reason": msg, "feedback_file": feedback_file})
                    continue

        record_flow_step(root, flow_tid, task["title"], round_no, "boundary", "边界检查", "local", "ok", summary=f"通过（改动 {len(changed)} 个文件）")

        fast_ok, fast_report = run_fast_static_precheck(root, changed)
        if not fast_ok:
            print(f"  ⚡ [Quick 0-Token 快速预检拦截] {fast_report}", flush=True)
            record_flow_step(root, flow_tid, task["title"], round_no, "lint", "极速语法/安全预检", "local", "reject", summary="0-Token 预检发现语法或安全硬错误", detail=fast_report, outcome="rejected", reject_by="极速语法/安全预检", reject_reason=fast_report)
            feedback = fast_report
            feedback_file = write_failure_artifact(root, flow_tid, round_no, "lint", fast_report)
            task["last_feedback_file"] = feedback_file
            task["attempt_history"].append({"round": round_no, "stage": "lint", "sig": failure_signature("lint", fast_report), "summary": fast_report[:200], "reason": fast_report, "feedback_file": feedback_file})
            continue

        effective_verify_cmd = (
            verify_cmd
            if linked_task is not None
            else _infer_smart_quick_verify_cmd(root, changed, explicit_verify, default_verify)
        )
        verify_pass_summary_q = ""
        if effective_verify_cmd:
            q_verify_timeout = max(20, int(cfg.get("verify_timeout_s", 180)))
            q_start_wall = time.time()
            update_live_state(
                root,
                stage="gates",
                role="Gate-verify",
                binary="local",
                detail=f"运行 Quick 轻量定向验证：{effective_verify_cmd[:90]}",
                started_at=q_start_wall,
                last_activity_at=q_start_wall,
                elapsed_s=0.0,
                last_line=f"$ {effective_verify_cmd[:180]}",
            )
            record_flow_step(
                root, flow_tid, task["title"], round_no, "verify", "单元测试", "local", "running",
                summary=f"正在运行：{effective_verify_cmd[:100]}",
            )
            print(f"  · 运行验证：{effective_verify_cmd}", flush=True)
            t_v0 = time.monotonic()
            vcode, vout, verr, _ = run_gate_shell(
                effective_verify_cmd,
                cwd=root,
                timeout_s=q_verify_timeout,
                on_output=lambda ln: update_live_state(
                    root, last_activity_at=time.time(), elapsed_s=round(time.monotonic() - t_v0, 1), last_line=ln,
                ),
                on_heartbeat=lambda el: update_live_state(root, elapsed_s=el),
            )
            debug_log(root, f"QUICK_VERIFY round={round_no} | code={vcode}", f"{vout}\n{verr}", task_id=flow_tid)
            if vcode != 0:
                full_log = full_failure_log(vout, verr)
                trimmed = trim_failure_log(vout, verr, 2000)
                print(f"  [验证未通过] 第 {round_no} 次打回...", flush=True)
                record_flow_step(root, flow_tid, task["title"], round_no, "verify", "单元测试", "local", "reject", duration_s=time.monotonic() - t_v0, summary="测试未通过", detail=trimmed, outcome="rejected", reject_by="单元测试", reject_reason=trimmed[-600:])
                feedback = f"验证命令 `{effective_verify_cmd}` 失败：\n{full_log}"
                feedback_file = write_failure_artifact(root, flow_tid, round_no, "verify", feedback)
                task["last_feedback_file"] = feedback_file
                task["attempt_history"].append({"round": round_no, "stage": "verify", "sig": failure_signature("verify", feedback), "summary": full_log[-180:].replace("\n", " "), "reason": feedback, "feedback_file": feedback_file})
                stop_reason = workflow_stop_reason("verify", feedback)
                if stop_reason:
                    print(f"  🛑 [Quick 环境/编排停机] {stop_reason}", flush=True)
                    break
                continue
            verify_pass_summary_q = ((vout or "") + ("\n" + verr if verr else "")).strip()[-1000:]
            record_flow_step(root, flow_tid, task["title"], round_no, "verify", "单元测试", "local", "ok", duration_s=time.monotonic() - t_v0, summary="全部测试通过")

        lesson = ""
        if not no_review:
            if zero_diff_quick and not changed:
                diff_text = (
                    "[无代码改动核查通过模式]\n"
                    f"[L3 核查报告]\n{zero_diff_quick_report or '（已核查满足契约）'}\n\n"
                    f"[本地验收命令实测通过 (exit=0)]\n命令：{effective_verify_cmd}\n输出：\n{verify_pass_summary_q or '(exit=0)'}"
                )
                r_reason = "0 代码改动（核查通过），跳过 Diff 检查"
                record_flow_step(root, flow_tid, task["title"], round_no, "r_review", "R 代码检查", "local", "ok", summary=r_reason)
            else:
                update_live_state(root, stage="r_review", detail="代码检查员 R 审查代码中")
                r_model = command_display_name(cfg["r_cmd"], cfg, "R-review")
                record_flow_step(root, flow_tid, task["title"], round_no, "r_review", "R 代码检查", r_model, "running", summary="正在审查代码质量...")
                t_r0 = time.monotonic()
                diff_text = get_business_focused_diff(root, changed, cfg)
                full_diff_text = get_filtered_diff(root, changed, cfg, truncate=False)
                r_ok, r_reason, r_invalid = r_code_review(root, cfg, task, full_diff_text, approved_hashes=r_approved_hashes)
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
                    task["attempt_history"].append({"round": round_no, "stage": "r_review", "sig": failure_signature("r_review", r_reason), "summary": r_reason[:200], "reason": feedback, "feedback_file": feedback_file})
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
                    task["attempt_history"].append({"round": round_no, "stage": "l2_review", "sig": failure_signature("l2_review", l2_reason), "summary": l2_reason[:200], "reason": feedback, "feedback_file": feedback_file})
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
    fail_desc = early_stop_reason or (f"连续 {rounds_executed} 轮未通过" if rounds_executed >= max_retries else f"第 {rounds_executed} 轮提前停止")
    sys.exit(f"!!! [Quick 快修] {fail_desc}，详情见 {task_log_path(root, flow_tid)} !!!")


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


def _list_frontend_ui_files(root: Path, cfg: dict[str, Any], max_files: int = 40) -> list[str]:
    """扫描项目中的前端/桌面端 UI 源码与样式文件（排除 node_modules/dist/.ai/测试文件）。"""
    ignore = set(cfg.get("ignore_dirs") or []) | RUNTIME_NOISE_DIRS
    ui_exts = {".css", ".scss", ".less", ".html", ".tsx", ".jsx", ".vue", ".svelte"}
    found: list[str] = []
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = sorted(d for d in dirnames if d not in ignore and not d.startswith("."))
        for fn in sorted(filenames):
            p = Path(dirpath) / fn
            if p.suffix.lower() not in ui_exts:
                continue
            low = fn.lower()
            if ".test." in low or ".spec." in low:
                continue
            try:
                rel = p.relative_to(root).as_posix()
            except Exception:
                continue
            found.append(rel)
            if len(found) >= max_files:
                return found
    return found


def ui_polish(
    root: Path,
    note: str = "",
    images: Optional[list[str]] = None,
    auto_capture: bool = True,
    allow_dirty: bool = True,
    no_commit: bool = False,
    engine_override: str = "",
    model_override: str = "",
) -> None:
    """【🎨 强模型看图 UI 体检与精修（策略 A）】
    低成本 L3 完成业务功能后，一键触发 1 次强视觉模型（可在设置或弹窗内自由指定）看着真实截图
    对全站 CSS Design Tokens、布局密度、对齐间距、图标与视觉层级进行一次性手术级美化，绝不破坏业务逻辑与测试。
    """
    cfg = ensure_initialized(root)
    if not allow_dirty:
        dirty = get_changed_files(root)
        if dirty:
            preview = ", ".join(rel for _, rel in dirty[:5])
            sys.exit(f"工作区存在未提交改动（{preview} 等 {len(dirty)} 个文件），请先 commit 或传 `--allow-dirty`。")

    flow_tid = "ui-polish"
    title = f"🎨 UI 视觉体检与精修：{(note or '全面提升界面颜值与排版')[:42]}"
    print(f"\n>>> [{title}] 启动中...", flush=True)
    update_live_state(
        root,
        status="running",
        task_id=flow_tid,
        task_title=title,
        stage="l3_code",
        role="UI-polish",
        round=1,
        max_retries=2,
        detail="正在采集视觉截图并加载设计规范...",
        started_at=time.time(),
        last_activity_at=time.time(),
    )
    record_flow_step(root, flow_tid, title, 1, "browser_inspect", "采集界面截图", "Playwright / 贴图", "running", summary="正在准备界面截图与设计规范...")

    try:
        shot_list: list[str] = list(images or [])
        bi_evidence = ""
        t_cap = time.monotonic()
        if auto_capture:
            cap_res = run_browser_inspect(root, cfg, task={"id": flow_tid, "files": ["src/App.tsx"]}, round_no=1, force=True, is_final_ui=True)
            if cap_res.get("ran"):
                bi_evidence = str(cap_res.get("evidence_text") or cap_res.get("summary") or "")
                for sp in (cap_res.get("screenshots") or []):
                    if sp and sp not in shot_list:
                        shot_list.append(sp)
        img_paths = resolve_attached_images(root, shot_list)
        cap_summary = f"已就绪 {len(img_paths)} 张视觉截图" if img_paths else "无截图（将直接按设计系统与源码精修）"
        print(f"  👁 [UI 精修取证] {cap_summary}", flush=True)
        record_flow_step(root, flow_tid, title, 1, "browser_inspect", "采集界面截图", "Vision", "ok", duration_s=time.monotonic() - t_cap, summary=cap_summary, detail=bi_evidence or cap_summary)

        # 按「弹窗临时指定 -> 设置里 UI 精修专属模型 -> 跟随 L2 / L1」决定精修模型
        eff_cfg = json.loads(json.dumps(cfg))
        eff_rm = dict(eff_cfg.get("role_models") or {})
        eng_ov = (engine_override or "").strip().lower()
        mod_ov = (model_override or "").strip()
        polisher_role = "UI-polish"
        if eng_ov and eng_ov != "auto":
            polisher_cmd = canonical_cmd_for_engine(eng_ov, "ui_polish", ollama_base_url=get_configured_ollama_base_url(cfg))
            eff_rm["ui_polish"] = mod_ov
        elif isinstance(cfg.get("ui_polish_cmd"), list) and cfg.get("ui_polish_cmd"):
            polisher_cmd = list(cfg["ui_polish_cmd"])
            if mod_ov:
                eff_rm["ui_polish"] = mod_ov
        else:
            l2_cmd = cfg.get("l2_cmd") or DEFAULT_CONFIG["l2_cmd"]
            l1_cmd = cfg.get("l1_cmd") or DEFAULT_CONFIG["l1_cmd"]
            l2_mod = str(eff_rm.get("l2") or "")
            l1_mod = str(eff_rm.get("l1") or "")
            if is_vision_capable_cmd(l2_cmd, l2_mod):
                polisher_cmd = list(l2_cmd)
                eff_rm["ui_polish"] = mod_ov or eff_rm.get("ui_polish") or l2_mod
            elif is_vision_capable_cmd(l1_cmd, l1_mod):
                polisher_cmd = list(l1_cmd)
                eff_rm["ui_polish"] = mod_ov or eff_rm.get("ui_polish") or l1_mod
            else:
                polisher_cmd = list(l2_cmd)
                eff_rm["ui_polish"] = mod_ov or eff_rm.get("ui_polish") or l2_mod
        eff_cfg["role_models"] = eff_rm
        ok_ready, ready_info = _check_cli_ready(polisher_cmd, root)
        if not ok_ready:
            sys.exit(f"[UI 精修] 所选模型引擎不可用：{ready_info}")
        polisher_cmd, _ = _apply_role_model(polisher_cmd, polisher_role, eff_cfg)
        polisher_name = command_display_name(polisher_cmd, eff_cfg, polisher_role)
        ui_files = _list_frontend_ui_files(root, cfg)
        pb_text = (PLAYBOOKS_DIR / "frontend-design.md").read_text(encoding="utf-8").strip() if (PLAYBOOKS_DIR / "frontend-design.md").is_file() else ""
        spec_path = ai_paths(root)["spec"]
        spec_text = spec_path.read_text(encoding="utf-8") if spec_path.is_file() else ""
        spec_visual = ""
        m_vis = re.search(r"(##\s*3\..*?)(?=\n##\s*4\.|\Z)", spec_text, re.S)
        if m_vis:
            spec_visual = m_vis.group(1).strip()[:2200]
        elif spec_text:
            spec_visual = spec_text[:1600]

        img_block = format_images_prompt_block(root, img_paths, purpose="polish")
        user_note_block = f"\n[用户明确审美/修改意见（必须全部落实）]\n{note.strip()}\n" if (note or "").strip() else ""
        bi_block = f"\n[Playwright 页面运行巡检摘要]\n{bi_evidence[:1200]}\n" if bi_evidence else ""
        health_report = audit_project_code_health(root, cfg)
        health_block = f"\n[⚠️ 0-Token 自动扫描发现的真实样式断链与膨胀问题（必须全部修清！）]\n{health_report}\n" if health_report else ""
        files_block = "\n".join(f"- `{f}`" for f in ui_files) if ui_files else "（请自行定位项目中的前端样式与页面组件文件）"

        verify_cmd = str(cfg.get("verify_cmd") or "").strip()
        if not verify_cmd:
            try:
                rg = load_run_guide(root)
                verify_cmd = str(rg.get("build_cmd") or "").strip()
            except Exception:
                pass
        if not verify_cmd:
            verify_cmd = str(detect_project(root).get("verify_cmd") or "").strip()

        base_prompt = f"""你是顶级产品 UI/UX 设计师兼资深前端工程师。
当前项目的业务逻辑和单测已经由开发团队完成，你的唯一目标是：**进行一次高品味的「视觉体检与 UI 精修」**，让界面从“简陋粗糙原型”彻底蜕变为**精致、耐看、像一流原生/现代商业产品的界面**！
{img_block}{user_note_block}{health_block}{bi_block}
[硬核前端审美铁律（必须逐条自检并落地）]
{pb_text}

[项目蓝图视觉规范参考]
{spec_visual or "（无现成蓝图视觉规范，请按克制现代的 macOS / Linear 高级质感统一设计）"}

[项目前端界面与样式文件清单]
{files_block}

精修手术红线（必须严格遵守）：
1. **先清断链、再提颜值**：若上方列出了「TSX 缺失 CSS 类名」或样式膨胀，优先补齐全部缺失类名样式并原地替换/清理废弃旧规则与过时 `max-width`，严禁往 CSS 末尾盲目追加。
2. **按图落药 + 统一 Tokens**：对照上方截图、用户意见与蓝图视觉规范，优先通过全局 `:root` Design Tokens 与布局/间距样式一次拉齐质感，避免散落冲突的内联样式或无必要地大改业务组件结构。
3. **零业务回归红线**：严禁破坏业务逻辑、数据流、IPC/API 接口、元素语义（保留原有 `data-testid`、关键 `aria-label`、按钮文案语义与事件处理函数）、严禁修改 `.ai/` 或削弱已有单测。
4. **快速自检收口**：修改完成后运行 1 次快速类型检查或前端构建确认无语法/导入错误即可收口（退出后系统门禁会自动跑全量回归，无需反复跑全量耗时单测）。"""

        max_rounds = 2
        feedback_err = ""
        for rno in range(1, max_rounds + 1):
            t_p0 = time.monotonic()
            round_prompt = (
                base_prompt
                if rno == 1
                else f"刚才的 UI 精修导致下方校验/构建失败，请只做最小修复让校验全绿，同时完整保留刚才的视觉精修成果：\n\n{feedback_err}\n\n[原始前端文件列表]\n{files_block}"
            )
            update_live_state(root, stage="l3_code", round=rno, detail=f"强模型 ({polisher_name}) 正在看图精修 UI 布局与样式...")
            record_flow_step(root, flow_tid, title, rno, "l3_code", "强模型 UI 精修", polisher_name, "running", summary="正在精修 UI 布局、配色、间距与视觉层级...")
            ws_before_polish = _workspace_content_fingerprint(root)
            code, out, err = run_cli(
                polisher_cmd,
                round_prompt,
                cwd=root,
                role=polisher_role,
                task_id=flow_tid,
                max_steps=45,
                detail=f"UI 视觉精修第 {rno}/{max_rounds} 轮",
                images=img_paths if rno == 1 else None,
                cfg_override=eff_cfg,
            )
            dur_p = time.monotonic() - t_p0
            ws_after_polish = _workspace_content_fingerprint(root)
            if code != 0:
                if code == 124 and ws_after_polish != ws_before_polish:
                    # 非流式 CLI 虽然超时退出，但已经在磁盘写入了完整文件改动 -> 继续走门禁校验，不白白丢弃成果！
                    print(f"  ⚠️ [UI 精修超时但已写入改动] 检测到工作区文件已更新，将继续执行样式与构建门禁验收...", flush=True)
                    record_flow_step(root, flow_tid, title, rno, "l3_code", "强模型 UI 精修", polisher_name, "warn", duration_s=dur_p, summary="已写入文件改动（超时收尾，进入门禁校验）", detail=(err or out)[:600])
                else:
                    msg = (err or out or "UI 精修调用失败")[:400]
                    record_flow_step(root, flow_tid, title, rno, "l3_code", "强模型 UI 精修", polisher_name, "reject", duration_s=dur_p, summary=msg[:120], detail=msg, outcome="rejected", reject_by="UI 精修执行失败", reject_reason=msg)
                    sys.exit(f"[UI 精修] 强模型调用失败：{msg}")
            else:
                record_flow_step(root, flow_tid, title, rno, "l3_code", "强模型 UI 精修", polisher_name, "ok", duration_s=dur_p, summary="UI 视觉精修完成", detail=(out or "")[:800])

            # 2.5 精修后 0-Token TSX ↔ CSS 断链验收（确保全部缺失类名已清零）
            post_audit = audit_frontend_css_contracts(root, cfg)
            if not post_audit.get("skipped") and int(post_audit.get("total_missing") or 0) >= 3:
                miss_msg = f"UI 精修后仍残留 {post_audit['total_missing']} 个未定义的 CSS 类名，请一次性全部补齐：\n{post_audit['summary_text']}"
                record_flow_step(root, flow_tid, title, rno, "boundary", "前端样式契约检查", "local", "reject", summary=f"仍缺 {post_audit['total_missing']} 个 CSS 类", detail=miss_msg, outcome="rejected", reject_by="前端样式契约门禁", reject_reason=miss_msg)
                feedback_err = miss_msg
                if rno < max_rounds:
                    print(f"  ⚠️ [UI 精修样式契约未清零] 仍缺 {post_audit['total_missing']} 个 CSS 类，自动进入第 {rno + 1}/{max_rounds} 轮补齐...", flush=True)
                    continue
                print(f"  ⚠️ [提示] 仍余 {post_audit['total_missing']} 个未定义类名，请查看日志。", flush=True)

            if verify_cmd:
                t_v0 = time.monotonic()
                update_live_state(root, stage="gate_verify", round=rno, detail=f"正在验证 UI 精修未破坏构建与单测：{verify_cmd[:60]}")
                record_flow_step(root, flow_tid, title, rno, "verify", "构建与单测门禁", "local", "running", summary=f"正在执行 {verify_cmd[:60]}...")
                v_code, v_out, v_err, _ = run_gate_shell(
                    verify_cmd,
                    cwd=root,
                    timeout_s=int(cfg.get("verify_timeout_s", 180)),
                    on_heartbeat=lambda el: update_live_state(root, last_activity_at=time.time(), detail=f"UI 精修校验运行中 ({el}s)..."),
                )
                v_dur = time.monotonic() - t_v0
                if v_code != 0:
                    v_tail = trim_failure_log(v_out, v_err, 2500)
                    record_flow_step(root, flow_tid, title, rno, "verify", "构建与单测门禁", "local", "reject", duration_s=v_dur, summary="构建或单测未通过", detail=v_tail, outcome="rejected", reject_by="UI 精修校验", reject_reason=v_tail)
                    feedback_err = v_tail
                    if rno < max_rounds:
                        print(f"  ⚠️ [UI 精修门禁未通过] 正在自动修复构建/单测错误（第 {rno + 1}/{max_rounds} 轮）...", flush=True)
                        continue
                    sys.exit(f"[UI 精修] 校验未通过，请查看日志：\n{v_tail[:800]}")
                record_flow_step(root, flow_tid, title, rno, "verify", "构建与单测门禁", "local", "ok", duration_s=v_dur, summary="构建与单测全部通过")

            changed = get_changed_files(root)
            if not changed:
                print("  ℹ️ [UI 精修] 未产生文件改动。", flush=True)
                record_flow_step(root, flow_tid, title, rno, "commit", "自动存档", "git", "ok", summary="无文件改动", task_status="done", outcome="passed")
                return
            if not no_commit:
                commit_msg = f"style(ui): AI 视觉体检与 UI 精修{(f' - {note[:40]}' if note else '')}"
                stage_and_commit(root, changed, commit_msg)
                print(f"  ✅ [UI 精修完成并已自动提交] 共优化 {len(changed)} 个文件。", flush=True)
                record_flow_step(root, flow_tid, title, rno, "commit", "自动存档", "git", "ok", summary=f"已提交 {len(changed)} 个优化文件", task_status="done", outcome="passed")
            else:
                print(f"  ✅ [UI 精修完成（暂未提交）] 共优化 {len(changed)} 个文件。", flush=True)
                record_flow_step(root, flow_tid, title, rno, "commit", "自动存档", "git", "ok", summary=f"已优化 {len(changed)} 个文件（未提交）", task_status="done", outcome="passed")
            return
    finally:
        clear_live_state(root)


def build_parser() -> argparse.ArgumentParser:
    root_common = argparse.ArgumentParser(add_help=False)
    root_common.add_argument("-C", "--dir", dest="dir", default=".", help="目标项目路径（默认当前目录）")

    sub_common = argparse.ArgumentParser(add_help=False)
    sub_common.add_argument("-C", "--dir", dest="sub_dir", default=None, help="目标项目路径（默认当前目录）")

    parser = argparse.ArgumentParser(
        prog="aiteam",
        parents=[root_common],
        description="AI Team 协作工作流（L1 产品蓝图与任务拆解 / L3 执行 / R 代码检查 / L2 内容验收与排错 + 实时分任务日志）",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_init = sub.add_parser("init", parents=[sub_common], help="初始化当前项目 .ai/ 配置与 git exclude")
    p_init.add_argument("--force", action="store_true", help="重新探测并覆盖 .ai/config.json")

    p_spec = sub.add_parser("spec", parents=[sub_common], help="L1 交互式共创或修订项目蓝图 .ai/SPEC.md")
    p_spec.add_argument("goal", nargs="?", default="", help="项目初始想法或产品需求（使用 --refine 时可省略）")
    p_spec.add_argument("--one-shot", action="store_true", help="跳过多轮交互访谈，直接一步生成蓝图")
    p_spec.add_argument("--refine", default=None, help="基于现有 .ai/SPEC.md 提出增量修订意见")

    p_plan = sub.add_parser("plan", parents=[sub_common], help="L1 智能规划任务（已有清单时自动按需求判断增/删/改；首次或 --fresh 从零拆解）")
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
    p_exec.add_argument("--no-parallel-l3", action="store_true", help=argparse.SUPPRESS)

    p_quick = sub.add_parser("quick", parents=[sub_common], help="轻量快修模式：跳过 SPEC/tasks.json，单次 L3 + 测试 + R 检查")
    p_quick.add_argument("goal", help="要快速修复的问题或微调需求")
    p_quick.add_argument("--files", nargs="*", help="可选：限制允许修改的文件路径/glob")
    p_quick.add_argument("--verify", dest="verify_cmd", default=None, help="可选：覆盖验证命令（传空字符串跳过测试）")
    p_quick.add_argument("--no-review", action="store_true", help="跳过 R 代码检查")
    p_quick.add_argument("--no-commit", action="store_true", help="改完保留在工作区，不自动 git commit")
    p_quick.add_argument("--allow-dirty", action="store_true", help="允许工作区有未提交改动时执行")
    p_quick.add_argument("--for-task", dest="for_task", default=None, help="可选：绑定任务 ID；快修通过 R 后自动交由 L2 验收并同步标记该任务为 done")
    p_quick.add_argument("--image", dest="images", action="append", default=[], help="可选：附带界面/报错截图路径（可多次传入）")

    p_polish = sub.add_parser("polish", parents=[sub_common], help="🎨 强模型看图 UI 体检与精修（策略 A：低成本做完功能后一键美化全站界面）")
    p_polish.add_argument("note", nargs="?", default="", help="可选：具体审美偏好或需要重点修改的视觉问题")
    p_polish.add_argument("--image", dest="images", action="append", default=[], help="可选：附带当前运行的界面截图路径（桌面应用/自定义页面强烈推荐）")
    p_polish.add_argument("--no-capture", action="store_true", help="跳过 Playwright 自动网页截图")
    p_polish.add_argument("--no-commit", action="store_true", help="精修后保留在工作区，不自动 git commit")
    p_polish.add_argument("--allow-dirty", action="store_true", help="允许工作区有未提交改动时执行")
    p_polish.add_argument("--engine", default="", help="可选：临时指定本次 UI 精修使用的引擎（如 agy / claude / kimi / codex / deepseek / ollama）")
    p_polish.add_argument("--model", dest="polish_model", default="", help="可选：临时指定本次 UI 精修使用的具体模型名")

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
        l1_plan(root, args.scope, append=args.append, replan=args.replan, fresh=getattr(args, "fresh", False))
    elif args.command == "exec":
        execute_all(
            root,
            only_task=args.task,
            allow_dirty=args.allow_dirty,
            no_review=args.no_review,
            dry_run=args.dry_run,
            continue_on_block=args.continue_on_block,
            branch=args.branch,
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
            images=getattr(args, "images", None) or None,
        )
    elif args.command == "polish":
        ui_polish(
            root,
            note=args.note,
            images=getattr(args, "images", None) or None,
            auto_capture=not bool(getattr(args, "no_capture", False)),
            allow_dirty=bool(getattr(args, "allow_dirty", True)),
            no_commit=bool(getattr(args, "no_commit", False)),
            engine_override=str(getattr(args, "engine", "") or ""),
            model_override=str(getattr(args, "polish_model", "") or ""),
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
