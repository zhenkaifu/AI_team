# AI Team — Multi-Role Autonomous Coding Workflow

> [中文文档](#中文) | [English Documentation](#english)

---

<a id="中文"></a>
## 中文

**AI Team** 是一个零外部依赖（纯 Python 3.9+ 标准库 + 单文件 Web 控制台）的多角色 AI 协同研发引擎，可无侵入接入任意本地 Git 仓库，把大模型按能力与成本分层编排为完整的工程交付闭环：

**L1 产品总管 (`agy`) → L2 拆解与内容验收 (`kimi`，运行时异常自动秒切 L1 替补) → R 只读代码检查员 & 判重裁判 (`deepseek --read-only`) → L3 执行开发 (`deepseek`，支持同任务双 L3 并行)**

---

### 一、背后的设计思路（Why AI Team）

用单个顶级模型从头写到尾，通常会遇到 4 个现实痛点：
1. **成本失控**：用最贵的模型写大量样板代码、跑测试、修小错，Token 消耗极高；
2. **自写自审盲区**：写代码的模型很容易「放水」（改测试迁就代码、留死按钮、敷衍交互）；
3. **单点卡死与死循环**：模型卡在同一个 Bug 上反复重试，或者某个 CLI 运行中途崩溃，导致整条流水线白跑；
4. **单线程编码太慢**：业务代码与验收测试串行编写，耗时集中在编码阶段。

**AI Team 的核心解法是「分层分工 + 硬门禁 + 职责分离 + 弹性容错」**：

| 角色 | 默认模型 | 职责定位 | 为什么这样分工 |
| :--- | :--- | :--- | :--- |
| **L1 决策与兜底层** | `agy` | 交互式蓝图共创（`spec`）、L2 异常时无缝替补、L2 亲修代码时的独立审查官、终极诊断与接管 | 把最强/最贵模型集中在「定方向、做裁决、救火」三个高杠杆节点 |
| **L2 管理与验收层** | `kimi` | 拆解小粒度任务（`plan`）、审查**功能内容与真实体验**、L3 卡壳时出修复方案或亲自下场修复 | 关注「好不好用、有没有偏离需求」，不纠结琐碎语法 |
| **R 审计与判重层** | `deepseek --read-only` | 在 L2 前拦截逻辑 Bug/越界/假通过；用极低成本做**连续报错语义判重**（`R-judge`） | 只读不可改文件，先过滤低级工程缺陷，帮 L2 省下大量上下文与 Token |
| **L3 执行开发层** | `deepseek` | 编写业务代码与验收测试（首轮支持 **L3A 写业务 + L3B 写测试** 并行） | 性价比最高，承担 80%+ 的高频编码与自测工作 |

---

### 二、完整工作流程与核心机制

```mermaid
flowchart TD
    U[用户需求] --> L1S["L1 交互式蓝图共创 (.ai/SPEC.md)"]
    L1S --> L2P["L2 任务拆解 (.ai/tasks.json)"]
    L2P --> SPLIT{"首轮且同时含业务与测试文件?"}

    SPLIT -- 是 --> PAR["双 L3 并行<br/>L3A 主目录写业务 || L3B 独立 worktree 写测试"]
    PAR --> MERGE["0 冲突合并 L3B 测试文件并清理 worktree"]
    SPLIT -- 否 --> L3["单 L3 编码"]

    MERGE --> GATE["0 Token 确定性门禁<br/>零改动拦截 -> 白名单越界回滚 -> Lint -> 单元测试"]
    L3 --> GATE

    GATE -- 未通过 --> JUDGE
    GATE -- 通过 --> R["R 只读代码检查 (DeepSeek)"]
    R -- 打回 --> JUDGE
    R -- 通过 --> L2R["L2 内容与体验验收 (Kimi)<br/>运行时异常 -> 秒切 L1 原地替补"]
    L2R -- 打回 --> JUDGE
    L2R -- 通过 --> COMMIT["自动 Git 提交 + 沉淀共享记忆 (.ai/memory.md)"]

    JUDGE["判重裁判 (签名比对 -> DeepSeek R-judge 语义判重)"]
    JUDGE -- "不同问题 & 未达上限" --> L3
    JUDGE -- "连续2次同一根因 或 达上限" --> ESC1["升级 1：L2 出精确方案 -> L3 执行"]
    ESC1 -- 仍未过 --> ESC2["升级 2：L2 亲自修代码 -> L1 独立审查"]
    ESC2 -- 仍未过 --> ESC3["升级 3：L1 诊断接管亲修 / 请求人类介入"]
```

#### 1. 同 Task 内双 L3 并行（L3A 业务 + L3B 测试）
- 执行第 1 轮时，自动把任务的 `files` 拆成**业务文件**与**测试文件**；只要两者都非空，自动开启双线程并行：
  - **L3A (`L3A-biz`)** 在主工作区专写业务实现；
  - **L3B (`L3B-test`)** 在临时隔离的 `git worktree`（`.ai/worktrees/<task_id>-test`，自动软链 `.venv` / `node_modules`）专写验收测试；
- 两者完成后，只把 L3B 合法改动的测试文件 **0 冲突合并回主目录**并清理 worktree，随后立刻用 L3B 写的真测试验证 L3A 的业务代码。

#### 2. 0 Token 硬门禁（先拦截，再审查）
- **零改动拦截**：防止模型只读不写空转；
- **文件白名单边界**：全量扫描（含 untracked 新文件），一旦改动未授权文件直接自动回滚并打回；
- **静态检查 + 单元测试**：本地命令全部跑绿后才调用 R 与 L2，避免把低级语法/测试错误浪费在审查模型上。

#### 3. 双层审查、职责分离与运行时 L2 → L1 无缝替补
- **R 代码检查**：带 3 层防非 JSON 兜底（首轮解析 → 禁工具模式重试 → 双次格式故障时降级交 L2，绝不误杀 L3）。
- **L2 内容验收**：聚焦产品效果、交互完整性与易用性。
- **运行时 L2 → L1 无缝替补**：不仅启动自检支持替补，**运行中途**任何 L2 环节（拆解、验收、出方案、亲修、记忆压缩）发生崩溃、空输出或非 JSON 时，引擎自动原地切换到 L1 接棒（前端流程图标记为 **`L1 替补验收`** / **`L1 替补亲修`**），**绝不把上游工具故障误判成 L3 被打回**。
- **职责分离**：只要是 L2 亲自下场改的代码，禁止 L2 自审，强制转交 **L1 独立审查**。

#### 4. DeepSeek 语义判重与三级救援阶梯
- 连续两次被打回时，先走 **0 Token 错误签名精确比对**；若签名不同，则调用轻量禁工具的 **DeepSeek 裁判 (`R-judge`)** 判断两次打回是否属于「同一个未解决的根因」：
  - 若是**不同问题**（说明上次问题已修好、只是暴露了新问题），继续留给 L3 自修，不打扰 L2；
  - 若确认**连续 2 次卡在同一根因**（或累计打回达到 `max_retries` 上限），逐级触发：
    1. **`l2_guide`**：L2（或 L1 替补）给出精确修改方案（可安全增补白名单文件）→ 交回 L3 执行；
    2. **`l2_takeover`**：L2 亲自下场改代码 → 由 L1 独立审查；
    3. **`l1_takeover`**：L1 诊断是亲自终极修复，还是确属外部硬阻塞请求人类介入。

#### 5. 断链/假死自动重连、工程 Playbooks 与共享记忆
- **防卡死 + 断点续接**：内置 90s 无输出心跳检测与 600s 超时保护；断链后指数退避重连，且保留已有进度（`kimi -r <session>`、`agy -c`、DeepSeek 工作区半成品 + `git diff --stat` 续接）。
- **动态规范注入（`playbooks/`）**：按角色与改动文件类型自动加载精炼的 Python / TypeScript / Vue / Node / 调试 / 代码审计规范。
- **跨任务共享记忆（`.ai/memory.md`）**：自动沉淀产品共识（North Star）、已完成任务交接摘要（Handoff Notes）与避坑教训（Project Lessons）。
- **按任务独立档案（`.ai/tasks/<task_id>/`）**：每个任务独立存放 `run.log`（实时流式日志）、`flow.json`（结构化轮次演进）、`flow.md`（可读流程报告），并在 `aiteam ui` 中实时可视化跟踪。

---

### 三、快速开始

推荐在 `~/.zshrc` 配置别名：

```bash
alias aiteam="python3 /Users/fuzhenkai/Desktop/AI_team/run.py"
```

进入任意 Git 项目目录即可直接使用（`.ai/` 会自动写入 `.git/info/exclude`，**不污染项目 Git 历史**）：

```bash
aiteam ui                              # 启动可视化控制台 (http://127.0.0.1:8765，支持多项目切换/中英切换/实时流水线)
aiteam init                            # 初始化 .ai/config.json 并自动探测技术栈与测试命令
aiteam spec "我想做一个..."             # L1 多轮追问共创蓝图 .ai/SPEC.md
aiteam spec --one-shot "详细需求"       # 跳过访谈，一步生成蓝图
aiteam spec --refine "增加导出功能"     # 增量修订现有蓝图
aiteam plan "第一阶段功能范围"          # L2 拆解任务清单 .ai/tasks.json
aiteam plan --append "第二阶段功能"     # 追加新任务，保留已完成任务
aiteam exec                            # 启动闭环执行（默认开启同任务双 L3 并行）
aiteam exec --task T3                  # 仅执行指定任务
aiteam exec --no-parallel-l3           # 关闭双 L3 并行，退回单 L3 串行
aiteam exec --branch                   # 自动切到独立功能分支执行，保护主干
aiteam exec --continue-on-block        # 某任务熔断时跳过其下游，继续执行其他独立任务
aiteam exec --dry-run                  # 仅预览待执行任务
aiteam quick "修复登录空密码提示"       # 轻量快修模式（跳过 SPEC/tasks.json）
aiteam status                          # 查看任务进度
aiteam report                          # 查看各角色调用次数、耗时与估算 Token 简报
aiteam memory                          # 查看共享记忆（加 --compact 可压缩）
aiteam logs --list                     # 列出各任务实时日志
aiteam logs --task T2                  # 查看 T2 实时日志
```

也支持在任意目录下通过 `-C /path/to/project` 指定目标仓库：

```bash
aiteam -C ~/Projects/my-app ui
```

#### 自定义配置
编辑目标项目下的 `.ai/config.json` 可按项目自定义 `l1_cmd` / `l2_cmd` / `r_cmd` / `l3_cmd`、`parallel_l3_split`、`lint_cmd`、`max_retries`、`cli_timeout_s` 等参数。

---

<a id="english"></a>
## English

**AI Team** is a zero-dependency (pure Python 3.9+ stdlib + standalone single-file Web Studio) multi-agent engineering workflow that plugs cleanly into any existing Git repository without polluting its commit history (`.ai/` is automatically added to `.git/info/exclude`).

It orchestrates specialized models by capability and cost into a closed-loop delivery pipeline:

**L1 Product & Architecture Lead (`agy`) → L2 Planner & UX Acceptance (`kimi`, with seamless runtime fallback to L1) → R Read-Only Auditor & Semantic Judge (`deepseek --read-only`) → L3 Execution Engineers (`deepseek`, with Dual L3 intra-task parallelism)**

---

### 1. Philosophy & Design (Why AI Team)

Running a single frontier model end-to-end hits four recurring bottlenecks:
1. **Runaway cost**: Spending top-tier tokens on boilerplate, test iteration, and minor fixes;
2. **Self-review blind spots**: A model reviewing its own edits tends to rationalize shortcuts, dead UI buttons, or weakened tests;
3. **Retry loops & CLI outages**: Getting stuck on the same root cause repeatedly, or letting an upstream CLI crash falsely penalize the coder;
4. **Serial coding latency**: Writing business logic and tests sequentially makes coding the dominant bottleneck.

**AI Team solves this with tiered specialization, deterministic gates, separation of duties, and runtime resilience**:

| Role | Default CLI | Responsibility | Why It Exists |
| :--- | :--- | :--- | :--- |
| **L1 Lead & Escalation** | `agy` | Interactive blueprint co-creation (`spec`), seamless runtime substitute when L2 fails, independent reviewer when L2 edits code, final diagnosis & takeover | Concentrates the strongest model on high-leverage direction, judgment, and rescue |
| **L2 Manager & Acceptance** | `kimi` | Task decomposition (`plan`), **product & UX acceptance**, guided fix plans and direct takeover when L3 stalls | Focuses on whether the feature actually works well for real users |
| **R Auditor & Judge** | `deepseek --read-only` | Pre-L2 code-quality & edge-case audit; ultra-cheap **semantic duplicate-error judge** (`R-judge`) | Cannot edit files; filters engineering defects early and keeps L2 context lean |
| **L3 Execution** | `deepseek` | Feature & test implementation (supports **L3A business + L3B tests** in parallel on Round 1) | Best cost/speed ratio for 80%+ of hands-on coding |

---

### 2. End-to-End Workflow & Core Mechanisms

```mermaid
flowchart TD
    U[User Idea] --> L1S["L1 Interactive Blueprint (.ai/SPEC.md)"]
    L1S --> L2P["L2 Task Decomposition (.ai/tasks.json)"]
    L2P --> SPLIT{"Round 1 & both business + test files?"}

    SPLIT -- Yes --> PAR["Dual L3 Parallel<br/>L3A biz in root || L3B tests in isolated git worktree"]
    PAR --> MERGE["0-Conflict Merge of L3B test files & worktree cleanup"]
    SPLIT -- No --> L3["Single L3 Coding"]

    MERGE --> GATE["0-Token Deterministic Gates<br/>Empty-Diff Guard -> Whitelist Rollback -> Lint -> Unit Tests"]
    L3 --> GATE

    GATE -- Fail --> JUDGE
    GATE -- Pass --> R["R Read-Only Code Review (DeepSeek)"]
    R -- Reject --> JUDGE
    R -- Pass --> L2R["L2 Product & UX Acceptance (Kimi)<br/>Runtime Error -> Instant In-Place L1 Fallback"]
    L2R -- Reject --> JUDGE
    L2R -- Pass --> COMMIT["Auto Git Commit + Shared Memory (.ai/memory.md)"]

    JUDGE["Duplicate-Cause Judge (Hash Fast-Path -> DeepSeek R-judge)"]
    JUDGE -- "Different issue & under cap" --> L3
    JUDGE -- "Same root cause x2 or cap hit" --> ESC1["Tier 1: L2 Fix Plan -> L3 Executes"]
    ESC1 -- Still fails --> ESC2["Tier 2: L2 Direct Fix -> Independent L1 Review"]
    ESC2 -- Still fails --> ESC3["Tier 3: L1 Diagnosis & Direct Takeover / Human Escalation"]
```

#### 1. Intra-Task Dual L3 Parallelism (`L3A-biz` + `L3B-test`)
- On Round 1, `split_task_files()` separates each task's `files` into **business files** and **test files**. When both are non-empty, two L3 workers run concurrently:
  - **L3A (`L3A-biz`)** writes production code in the main workspace;
  - **L3B (`L3B-test`)** writes acceptance tests in an isolated temporary `git worktree` (`.ai/worktrees/<task_id>-test`, symlinking `.venv` / `node_modules`).
- After both finish, only L3B's whitelisted test changes are merged back with **zero conflicts**, the worktree is removed, and L3B's real tests immediately verify L3A's implementation.

#### 2. Zero-Token Deterministic Gates
- **Empty-Diff Guard**: Rejects read-only no-op rounds immediately;
- **File Whitelist Boundary**: Scans all modified and untracked files; any out-of-scope edit is automatically rolled back;
- **Lint & Unit Tests**: Only code that passes local deterministic checks reaches R and L2.

#### 3. Two-Stage Review, Separation of Duties & Runtime L2 → L1 Fallback
- **R Code Review**: Protected by a 3-layer JSON safeguard (normal parse → no-tool retry → graceful handoff to L2 on double format failure so L3 is never falsely penalized).
- **Runtime L2 → L1 Seamless Fallback**: Across **every** L2 runtime stage (`plan`, `review`, `plan-fix`, `direct-fix`, `memory-compact`), if L2 exits non-zero, returns empty output, or produces invalid JSON, the engine immediately hands the exact step to **L1 in-place** (rendered as `L1 替补验收` / `L1 替补亲修` in the UI). Upstream CLI failures never count as L3 rejections.
- **Separation of Duties**: Whenever L2 directly edits code (`l2_takeover`), self-review is forbidden — **L1 performs an independent review**.

#### 4. DeepSeek Semantic Same-Error Judge & 3-Tier Escalation Ladder
- On consecutive rejections, the engine first checks exact error signatures (0 tokens). If signatures differ, a fast no-tool **DeepSeek judge (`R-judge`)** determines whether the two rejections share the **same root cause**:
  - **Different issue**: L3 keeps iterating independently without waking L2;
  - **Same root cause twice** (or total retries reaching `max_retries`): Escalates step-by-step through `l2_guide` (L2 fix plan → L3) → `l2_takeover` (L2 edits → L1 reviews) → `l1_takeover` (L1 fixes directly or requests human input for external blockers).

#### 5. Auto-Reconnect, Role Playbooks & Per-Task Telemetry
- **Stall Detection & Resume**: 90s idle-heartbeat watchdog + 600s timeout + exponential backoff reconnects that preserve progress (`kimi -r <session>`, `agy -c`, and DeepSeek workspace checkpoints with `git diff --stat`).
- **Dynamic Engineering Playbooks (`playbooks/`)**: Injects concise language/role checklists (Python, TypeScript, Vue, Node, Debugging, Code Review) based on the active task's files.
- **Per-Task Archives (`.ai/tasks/<task_id>/`)**: Each task maintains its own live `run.log`, structured `flow.json`, and Markdown `flow.md`, rendered in real time in the bilingual Web Studio (`aiteam ui`).

---

### 3. Quick Start

Add a shell alias in `~/.zshrc`:

```bash
alias aiteam="python3 /Users/fuzhenkai/Desktop/AI_team/run.py"
```

Run inside any Git repository:

```bash
aiteam ui                                   # Launch Web Studio (http://127.0.0.1:8765, ZH/EN, multi-project, live monitor)
aiteam init                                 # Initialize .ai/config.json and auto-detect stack & test commands
aiteam spec "Build a ..."                   # Interactive L1 blueprint co-creation -> .ai/SPEC.md
aiteam spec --one-shot "Detailed spec"      # One-shot blueprint generation
aiteam spec --refine "Add export flow"      # Incrementally refine existing blueprint
aiteam plan "Phase 1 scope"                 # L2 decomposes tasks -> .ai/tasks.json
aiteam plan --append "Phase 2 scope"        # Append new tasks without overwriting completed ones
aiteam exec                                 # Run closed-loop execution (Dual L3 parallel enabled by default)
aiteam exec --task T3                       # Run a specific task only
aiteam exec --no-parallel-l3                # Disable Dual L3 parallel split
aiteam exec --branch                        # Run on an isolated feature branch
aiteam exec --continue-on-block             # Skip blocked task's dependents and continue independent tasks
aiteam exec --dry-run                       # Preview runnable tasks
aiteam quick "Fix empty password error"     # Lightweight hotfix mode (skips SPEC/tasks.json)
aiteam status                               # Show task progress
aiteam report                               # Show per-role calls, duration, and estimated token usage
aiteam memory                               # View shared memory (use --compact to summarize)
aiteam logs --list                          # List per-task logs
aiteam logs --task T2                       # Tail/view T2 log
```

You can also target any repository from anywhere with `-C`:

```bash
aiteam -C ~/Projects/my-app ui
```

#### Customization
Edit `.ai/config.json` inside your target repository to customize `l1_cmd`, `l2_cmd`, `r_cmd`, `l3_cmd`, `parallel_l3_split`, `lint_cmd`, `max_retries`, `cli_timeout_s`, and more.
