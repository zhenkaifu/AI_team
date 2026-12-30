# AI Team Studio — Multi-Role Autonomous Coding Workflow

> **[中文完整教程](#中文)** | **[Full English Documentation](#english)**

**AI Team Studio** 是一个**零 Python 第三方依赖**（纯 Python 3.9+ 标准库 + 零构建单文件 Web 控制台）的多角色 AI 协同研发工作台。它可无侵入接入任意本地 Git 仓库（`.ai/` 自动写入 `.git/info/exclude`，绝不污染项目提交历史），把不同能力与价格梯队的模型编排成「想法 → 蓝图 → 拆任务 → 写代码 → 自动门禁与双重审查 → 一键运行交付」的完整闭环。

**AI Team Studio** is a **zero-pip-dependency** (pure Python 3.9+ standard library + single-file zero-build Web UI) multi-role autonomous coding studio. It attaches cleanly to any local Git repository (`.ai/` is automatically excluded via `.git/info/exclude`) and orchestrates models across capability and cost tiers into a full **Idea → Blueprint → Task Planning → Coding → Deterministic Gates & Dual Review → One-Click Delivery** loop.

- **零 CLI 门槛 / Zero-CLI Quickstart**：不需要装任何外部 CLI！只要有 **1 个 DeepSeek API Key**（或任意 OpenAI 兼容中转站 Key），或者本机装了 **Ollama（0 元离线）**，直接在网页 **`⚙ 设置`** 里可视化配好即可开跑；如果你已有 `claude` / `codex` / `kimi` / `agy` CLI，也可以按 5 个核心角色自由混搭。
- **开箱即运行交付 / Ready-to-Run Delivery**：内置 **「🚀 运行与交付中心」** 自动识别启动命令、支持一键启动体验、端口冲突自动换端口重试、启动报错一键带日志送 Quick 修，并可一键同步独立启动教程到目标项目 `README.md`。

---

<a id="中文"></a>
## 中文文档

### 目录
1. [核心架构与固定黄金工作流](#一核心架构与固定黄金工作流)
2. [核心特性一览](#二核心特性一览)
3. [下载、安装与启动（1 分钟跑起来）](#三下载安装与启动1-分钟跑起来)
4. [保姆级配置教程：API Key、本地大模型、CLI 工具与角色配队](#四保姆级配置教程api-key本地大模型cli-工具与角色配队)
5. [使用流程（Web 工作台 & 命令行大全）](#五使用流程web-工作台--命令行大全)
6. [配置文件参考（全局 vs 单项目）](#六配置文件参考全局-vs-单项目)
7. [常见问题排查（FAQ）](#七常见问题排查faq)

---

### 一、核心架构与固定黄金工作流

用单个强模型从头写到尾，通常会遇到 4 个痛点：**Token 成本失控**、**自写自审放水**、**死循环空烧**、**需求与代码脱节**。AI Team 把研发拆成 **5 个清晰的核心角色**，每个角色都能在设置里独立选择云端 API、外部 CLI 或本机 Ollama：

| 角色卡片 | 核心职责 | 支持引擎 | 关键设计 |
| :--- | :--- | :--- | :--- |
| **1. L1 产品蓝图 & 任务拆解** | 交互式蓝图共创（人话产品导图 + `.ai/SPEC.md`）、主动确认 UI 风格、智能增量拆任务与超大任务二次拆细 | `agy` / `claude` / `codex` / `kimi` / `deepseek` / `ollama` | 强模型把需求与任务边界定准；执行期默认不调用 L1 省额度（可按需勾选「允许 L1 协助诊断」） |
| **2. L3 编码（业务与测试）** | 编写业务代码与单测（60 步）、极简纯修错（40 步）、Quick 轻量快修（40 步） | 云端 `deepseek`（原生直连）/ 本地 `ollama` / 任意 CLI | 支持原子批量 `edit_file(edits=[...])`、95%+ KV Cache 命中、写后防死循环拦截、第 2 轮起自动切换极简纯修错提示词 |
| **3. R 只读代码审计 & 判重** | 在 L2 前拦截逻辑 Bug / 空值越界 / 零断言假测试；执行连续打回语义判重（`R-judge`） | `deepseek`（零工具 JSON 直连）/ 本地 `ollama` / 任意 CLI | 严格只读不改文件，零工具直连耗时约 1 秒，单次仅需几分钱 |
| **4. L2 内容效果验收 & 排错接管** | 验收功能完整度与视觉/交互体验；L3 卡壳时出修改方案或亲自下场修码 | `agy` / `kimi` / `claude` / `codex` / `deepseek` / `ollama` | **职责分离**：一旦 L2 亲自改码，底层自动用同款模型**新开独立会话终审**，杜绝自写自审 |
| **5. 🎨 UI 视觉体检与精修** | 低成本 L3 做完功能后，一键看真实截图对全站 Design Tokens、排版、间距与视觉层级做手术级美化 | `agy` / `kimi` / `claude` / `codex` / `deepseek` / `ollama` | 推荐选视觉多模态强模型；支持在设置中固定，或在精修弹窗临时切换模型 |

```mermaid
flowchart TD
    U[用户想法 / 粘贴参考图] --> L1S["L1 蓝图共创<br/>人话产品导图 + .ai/SPEC.md"]
    L1S --> L1P["L1 智能任务拆解 / 增量同步<br/>锁定 done + 仅局部拆细超大任务"]
    L1P --> L3["L3 编码 (DeepSeek 原生直连 /<br/>本地 Ollama / 任意 CLI)"]

    L3 --> GATE["0-Token 确定性门禁<br/>零改动拦截 → 白名单回滚 → TSX↔CSS 契约体检 → Lint → 单测 → 可选 Playwright 巡检"]
    GATE -- "上报白名单冲突 (OOS)" --> COORD["协调员自动补白名单 / 调编排 → 重跑"]
    GATE -- 未通过 --> JUDGE
    GATE -- 通过 --> R["R 只读代码审计 (零工具 JSON 直连)"]
    R -- 打回 --> JUDGE
    R -- 通过 --> L2R["L2 内容与体验验收 (P0/P1 必拦 · P2 放行)"]
    L2R -- 打回 --> JUDGE
    L2R -- 通过 --> COMMIT["自动 Git 提交 + 沉淀避坑铁律 → 🚀 运行与交付中心 / 🎨 UI 精修"]

    JUDGE["判重裁判 (哈希快判 → R-judge 语义判重)"]
    JUDGE -- "新问题 & 第 1~3 轮" --> L3FIX["L3 极简纯修错 / 撞步数精简续修 (40 步)"]
    L3FIX --> GATE
    JUDGE -- "第 4~5 轮" --> ESC1["升级 1：L2 出精准修改方案 → L3 落地"]
    ESC1 -- 仍未过 --> ESC2["升级 2：L2 亲自接管修码 → 独立新会话终审"]
    ESC2 -- 仍未过 --> DIAG["熔断根因诊断 → 自动带诊断极简续跑 (最多 3 轮，同错立停)"]
```

---

### 二、核心特性一览

- **可视化统一设置中心（`⚙ 设置`）**：无需手改 JSON 或折腾终端环境变量！网页内置三栏式 **`🔑 API / CLI / 本地模型`**（云端 Key 2×2 卡片、本地 Ollama 连通与参数面板、CLI 自动探测与路径抽屉）与极简 5 卡片 **`🤖 模型与策略`**，并支持一键 **`🌍 设为所有新项目默认`**。
- **双轨零 CLI 原生引擎 + 无损省 Token 体系**：
  - **DeepSeek（及任意 OpenAI 兼容中转站）** 与 **本地 Ollama** 均内置纯 Python 原生编码引擎，全角色零 CLI 开箱即用；
  - 严格 append-only 消息历史吃满 95%+ KV Cache、支持单步原子批量 `edit_file(edits=[...])`、失配自动附带 ±5 行原文、写后内联脚本/连续编辑失败智能防空转截停、报错日志自动洗掉 ANSI 颜色码、0-Token TSX↔CSS 契约体检（原生支持动态模板类名 `--${...}`）。
- **多模态贴图输入 & 🎨 强模型 UI 视觉精修**：蓝图助手、任务规划助手、Quick 快修、UI 精修均支持 `⌘V` 直接粘贴/拖拽参考图与运行截图（仅存 `.ai/uploads/` 绝不进 Git）；低成本模型写完功能后，一键触发 **「🎨 UI 体检与精修」** 全面提升界面质感，绝不破坏业务逻辑和单测。
- **双轨可视化蓝图 + 人话视角 / 开发者模式**：默认展示非程序员也能 3 秒看懂的产品导图、交互式思维导图与人话进度卡片；设置中可随时切换 **「🛠 开发者模式」** 查看完整 `.ai/SPEC.md`、Git 分支、单测命令与原始日志。
- **🚀 运行与交付中心**：自动识别 Web / API / Electron 桌面端 / Python 脚本启动方式，支持一键装依赖、一键运行与停止、**端口冲突自动换端口重试**、启动报错一键送 Quick 修，并支持自动同步独立启动说明到目标项目 `README.md`。
- **精准成本账单 & 余额直查 & 避坑铁律**：
  - 精确核算 DeepSeek 北京时间**峰谷分时 5 折半价**计费，内置 **「💰 查 DeepSeek 余额」**（0-Token 调用官方 `GET /user/balance`）；
  - 自动识别 **Kimi Code 会员订阅**（读取 `~/.kimi-code/config.toml`）及 AGY/Claude/Codex 订阅账号，清晰区分真实 API 花费与会员额度；
  - 自动沉淀最多 15 条去重项目避坑铁律，并按「纯逻辑 vs UI 样式」精准过滤注入。
- **GitHub 一体化 & 主分支保护**：Web 端一站式 Commit / Pull / Push / 建分支 / 发 PR；强制保护 `main` / `master` 不被 AI 自动直推。

---

### 三、下载、安装与启动（1 分钟跑起来）

#### 1. 基础环境要求
- **操作系统**：macOS / Linux（Windows 推荐使用 **WSL2**，或原生 Python 3.9+ + Git Bash）
- **Python**：`3.9+`（**无需 `pip install` 任何第三方依赖**，纯标准库运行）
- **Git**：`2.23+`
- **可选依赖（按需安装，不用可完全跳过）**：
  - **Node.js 18+ & Playwright**：仅用于网页项目的「🌐 真机巡检」自动截屏验收
  - **GitHub CLI (`gh`)**：仅用于「一键创建 GitHub 仓库 / 自动发 PR」

先在终端确认基础环境：
```bash
python3 --version   # 需 >= 3.9
git --version       # 需 >= 2.23
```

#### 2. 克隆代码并启动 Web 控制台
```bash
# 克隆仓库（如需体验最新 1.2 开发分支可加 -b AI_team_1.2）
git clone https://github.com/zhenkaifu/AI_team.git
cd AI_team

# 直接启动可视化工作台（默认监听 http://127.0.0.1:8765 并自动打开浏览器）
python3 web.py

# 如 8765 端口被占用，可指定自定义端口：
python3 web.py --port 8788
```

#### 3. 强烈推荐：配置全局 `aiteam` 快捷命令
把下面一行加入 `~/.zshrc`（macOS）或 `~/.bashrc`（Linux），**把路径替换成你本机实际克隆的绝对路径**：
```bash
echo 'alias aiteam="python3 /你的实际路径/AI_team/run.py"' >> ~/.zshrc
source ~/.zshrc
```
配置完成后，在任意项目目录下都能直接运行 `aiteam ui`、`aiteam exec`、`aiteam quick "..."` 等命令。

#### 4. 可选依赖安装（按需跳过）
```bash
# 可选 1：如需启用「🌐 网页真机自动巡检（Playwright）」
cd /你的实际路径/AI_team
npm install
npx playwright install chromium

# 可选 2：如需启用「一键创建 GitHub 仓库 / 发 PR」（macOS 示例）
brew install gh
gh auth login
```

---

### 四、保姆级配置教程：API Key、本地大模型、CLI 工具与角色配队

启动 `python3 web.py` 并打开 `http://127.0.0.1:8765` 后，点击右上角 **`⚙ 设置`**。**即使当前还没有创建/初始化任何项目，也可以先把所有 API Key、本地大模型和全局默认配队一次配齐！**

#### 🚀 30 秒选定你的入门配队（4 种常见方案任选其一）

| 适合人群 | 你只需要准备 | 在 **`⚙ 设置`** 里的 3 步配置 |
| :--- | :--- | :--- |
| **方案 A：最省事云端版（零 CLI！）** | **1 个 DeepSeek API Key**（或任意 OpenAI 兼容中转站 Key） | 1. **`🔑 API / CLI / 本地模型` → `🔑 云端 API Key`** → 填 DeepSeek Key（用中转站顺手填 Base URL）→ 点 **保存全部改动** + **⚡ 测试连通**<br/>2. 切到 **`🤖 模型与策略`** → 把 5 张角色卡片的引擎都选成 `deepseek (云端)`（模型填 `deepseek-chat`，L1/L2 可选 `deepseek-reasoner`）<br/>3. 点 **`🌍 设为所有新项目默认`** → 完成！ |
| **方案 B：全本地 0 元离线版** | 本机安装 **Ollama**（无需任何 API Key） | 1. 终端运行 `ollama serve` 和 `ollama pull qwen2.5-coder:14b`<br/>2. **`🔑 API / CLI / 本地模型` → `🖥 本地 Ollama`** → 点 **🔍 测试连接并刷新** → 点击你的模型标签 → 点 **💾 保存配置**<br/>3. 切到 **`🤖 模型与策略`** → 把想要离线跑的角色（或全部 5 张卡片）切为 `ollama (本地)` → 点 **`🌍 设为所有新项目默认`** → 完成！ |
| **方案 C：Claude / Codex + DeepSeek（高性价比主力）** | `claude`（或 `codex`）CLI + DeepSeek Key | 1. 终端安装并登录 `claude`（或 `codex`），在 **`🧰 CLI 工具`** 确认显示 **✅ 已就绪**，并在 **`🔑 云端 API Key`** 填好 DeepSeek Key<br/>2. 切到 **`🤖 模型与策略`** → `L1 / L2 / 🎨 UI 精修` 选 `claude`（或 `codex`），`L3 / R` 选 `deepseek (云端)`<br/>3. 点 **`🌍 设为所有新项目默认`** → 完成！ |
| **方案 D：多模型旗舰混搭** | `agy` / `kimi` + DeepSeek Key | 1. 在 **`🔑 云端 API Key`** 填好 DeepSeek Key，在 **`🧰 CLI 工具`** 确认 `agy` / `kimi` 显示 **✅ 已就绪**<br/>2. 在 **`🤖 模型与策略`** 把 `L1 / L2 / 🎨 UI 精修` 选 `agy`（或 `kimi`），`L3 / R` 选 `deepseek (云端)` → 点 **`🌍 设为所有新项目默认`** → 完成！ |

---

#### 步骤 1：配置云端 API Key 与中转站（`⚙ 设置 → 🔑 API / CLI / 本地模型 → 🔑 云端 API Key`）

1. **密钥安全机制**：
   - 所有 API Key **只保存在你本机的 `~/.aiteam/credentials.json`（权限自动设为 `0600`，仅当前用户可读）**，**绝不写入任何项目目录，绝不会随 `git commit` 泄漏**。
   - 保存后页面只展示脱敏掩码（如 `sk-a****9f2e`）；留空输入框点保存不会覆盖旧密钥，要删除请点该卡片的 **「清空」**。
2. **4 张云端服务商卡片说明**：
   - **DeepSeek / OpenAI 兼容直连（主力推荐）**：
     - 前往 [DeepSeek 开放平台](https://platform.deepseek.com/) 申请 API Key。
     - **零 CLI 全角色可用**：填完 DeepSeek Key 后，L1 / L2 / R / L3 / UI 精修全部支持内置纯 Python 直连。
     - **接入第三方 OpenAI 兼容中转站**（OpenRouter、SiliconFlow、OneAPI、NewAPI、阿里云百炼、vLLM 等）：把 **Base URL** 改为对应中转地址（如 `https://openrouter.ai/api/v1` 或 `https://api.siliconflow.cn/v1`），填入中转 Key，再去 `🤖 模型与策略` 的「模型名」框填目标模型 ID 即可。
   - **Kimi / Moonshot**：填写 [Moonshot 开放平台](https://platform.moonshot.cn/) API Key，保存后自动作为 `KIMI_API_KEY` 与 `MOONSHOT_API_KEY` 注入子进程。**如果你用的是 Kimi Code 会员订阅**（已在终端通过 `kimi` 登录），这里可以留空，系统会自动识别 `~/.kimi-code/config.toml` 并将账单标记为会员订阅。
   - **Anthropic (Claude)**：填写 Claude API Key，保存后自动注入 `ANTHROPIC_API_KEY`（如已用 `claude` 浏览器 OAuth 登录可留空）。
   - **OpenAI (Codex)**：填写 OpenAI API Key，保存后自动注入 `OPENAI_API_KEY`（如已用 `codex` 登录 ChatGPT 订阅可留空）。
3. **保存与 0-Token 测速**：
   - 点击右下角 **「💾 保存全部改动」**，再点对应卡片上的 **「⚡ 测试连通」**——只请求 `/models` 校验密钥与网络，**消耗 0 Token**，会显示延迟毫秒数和可用模型列表。

> **密钥读取优先级**：`网页设置 (~/.aiteam/credentials.json)` > `系统环境变量 (DEEPSEEK_API_KEY 等)` > `各 CLI 本地配置文件`。如果你习惯在 `~/.zshrc` 写 `export DEEPSEEK_API_KEY="sk-..."`，设置页会自动识别并标注「来自环境变量」。

---

#### 步骤 2：配置本地大模型 Ollama（`⚙ 设置 → 🔑 API / CLI / 本地模型 → 🖥 本地 Ollama`）

如果你希望 **0 元免费写代码** 或 **完全离线私有化部署**：

1. **安装并启动 Ollama，拉取代码模型**：
   ```bash
   # macOS 安装
   brew install ollama
   # Linux 安装：curl -fsSL https://ollama.com/install.sh | sh
   # Windows：前往 https://ollama.com/download 下载安装包

   # 启动本地 Ollama 服务
   ollama serve

   # 另开一个终端窗口，按本机内存拉取推荐代码模型：
   ollama pull qwen2.5-coder:7b       # 8GB~16GB 内存推荐（约 5GB，轻量快速）
   ollama pull qwen2.5-coder:14b      # 16GB~24GB 内存推荐（约 9GB，稳且强，首选）
   # ollama pull qwen3-coder:30b      # 32GB+ 内存推荐（约 18GB MoE，高阶推荐）
   ```
2. **在网页设置里连接并选模型**：
   - **服务地址 (Base URL)**：本机默认 `http://127.0.0.1:11434/v1`；如果 Ollama 跑在局域网另一台显卡服务器上，直接填 `http://192.168.x.x:11434/v1`。
   - 点击 **「🔍 测试连接并刷新」**：连通后下方会自动列出所有已拉取的本地模型标签，**直接点一下标签即可选中为默认本地模型**。
3. **按需展开 `⚙ 高级推理参数`**：
   - `num_ctx`（上下文窗口）：16GB 内存保持 `8192`；32GB+ 内存可调至 `16384` 或 `32768`。
   - `num_predict`（单次最大输出）：默认 `2048`；若本地模型也承担 L1 写长蓝图，建议调至 `4096`。
   - `keep_alive`（显存常驻时间）：默认 `30m`，防止连续任务反复冷启动重载模型。
   - `idle_timeout`（单步推理超时秒数）：默认 `300`，老设备首次加载较慢可调至 `600`。
4. **保存并启用**：
   - 点 **「💾 保存配置」** 保存参数；如果想立刻让编码层用本地模型，直接点 **「🚀 设为 L3 编码模型」**，或点右侧 **「去『模型与策略』指派角色 →」** 自由指定任意角色使用 `ollama`。

---

#### 步骤 3：CLI 工具安装检测与自定义路径（`⚙ 设置 → 🔑 API / CLI / 本地模型 → 🧰 CLI 工具`）

**只安装你打算用到的 CLI 即可**（如果你只用 DeepSeek 原生直连或本地 Ollama，本步骤可直接跳过）：

| 工具名 | 安装命令 | 登录 / 鉴权方式 |
| :--- | :--- | :--- |
| **`claude`** | `npm install -g @anthropic-ai/claude-code` | 终端运行 `claude` 浏览器登录，或在「云端 API Key」填 Anthropic Key |
| **`codex`** | `npm install -g @openai/codex` | 终端运行 `codex` 登录 ChatGPT/API，或在「云端 API Key」填 OpenAI Key |
| **`kimi`** | `uv tool install kimi-cli`（或参考 Kimi Code CLI 官方文档） | 终端运行 `kimi` 登录会员账号，或在「云端 API Key」填 Kimi Key |
| **`agy`** | 安装 Antigravity 并启用 `agy` CLI | 完成 Antigravity 登录 |
| **`deepseek`** | **无需安装 CLI**（内置纯 Python API 原生直连引擎） | 在「云端 API Key」填入 DeepSeek Key |
| **`ollama`** | `brew install ollama && ollama serve` | 无需 API Key |
| **`git` / `gh`** | 系统自带 / `brew install gh` | `gh auth login`（仅建仓/发 PR 需要） |

- **明明装了 CLI，但页面显示「未找到」？**
  - 常见于 CLI 安装在 `/opt/homebrew/bin`、`~/.local/bin` 或 `nvm` 目录，未被后台进程默认 PATH 扫到。
  - 在终端运行 `which claude`（或对应命令名）复制绝对路径 → 在 **`🧰 CLI 工具`** 页点击该行右侧 **`⚙ 路径`** → 粘贴绝对路径 → 点击 **「💾 保存自定义路径」**，状态即刻变绿 **✅ 已就绪**！

---

#### 步骤 4：给 5 个核心角色分配模型（`⚙ 设置 → 🤖 模型与策略`）

页面顶部展示了 **⚡ AI Team 固定黄金工作流** 及两个核心策略开关：
- **允许调用 L1 协助诊断与出方案**：默认关闭以省强模型额度，开启后任务熔断前会请 L1 协助出修复方案。
- **熔断后自动带诊断续跑**：默认开启，熔断后带着诊断报告做最多 3 轮极简纯修错（同错立停、不再重复浪费诊断额度）。

下方是 **5 张干净的核心角色卡片**（**任意修改实时自动保存并在下一轮立即生效**）：
1. **L1 产品蓝图 & 任务拆解**：建议选强规划/支持看图的模型（如 `agy`、`claude`、`codex`、`kimi`，或 `deepseek-reasoner`）。
2. **L3 编码（业务与测试）**：主力高频写代码层，强烈推荐 **`deepseek (云端)` + `deepseek-chat`**（又快又便宜、支持原生批量编辑与 95% KV Cache）或 **本地 `ollama`**（0 元）。
3. **R 只读代码审计 & 判重**：推荐 **`deepseek (云端)` + `deepseek-chat`**（零工具 JSON 直连 ~1 秒/次，极省钱）。
4. **L2 内容效果验收 & 排错接管**：推荐强理解/视觉模型（如 `agy`、`claude`、`kimi`、`codex`）。当 L2 亲自改码时，底层自动用 L2 同款模型**新开独立会话终审**，无需额外配置。
5. **🎨 UI 视觉体检与精修**：默认跟随 L2/L1，也可单独指定最擅长前端审美的视觉模型（如 `agy`、`claude`、`kimi`）。

> **重要一步**：全部配好后，点击底部的 **「🌍 设为所有新项目默认」**！之后每次新建或接入新项目，都会自动继承你的这套配队，不用重复配置。

---

#### 步骤 5：其他设置标签页速览

- **🎨 常规与外观**：深色 / 亮色主题、中文 / English 语言切换、**🛠 开发者模式**开关（关闭时隐藏 Git/命令行细节，全人话体验）。
- **🌐 真机巡检（仅网页项目需要，桌面/脚本可忽略）**：配置前端页面 URL（如 `http://127.0.0.1:5173`）、巡检路由（如 `/, /settings`）、看图验收时机（默认推荐「仅最后一个 UI 任务 & 手动 UI 精修时看图」，省时间省 Token）与可选启停命令。
- **🚨 流程报错**：跨项目集中查看历史报错、打回与熔断记录，支持按项目筛选和一键清空。

---

### 五、使用流程（Web 工作台 & 命令行大全）

#### 方式 1：Web 可视化工作台（推荐）
```bash
# 方式 A：在 AI_team 目录启动，进入页面后点左上角项目下拉框切换或新建项目
python3 web.py

# 方式 B：配置 alias 后，直接在任意目标项目目录下启动
cd /path/to/your-project
aiteam ui
```
打开 `http://127.0.0.1:8765` 按顶部 4 步推进：
1. **1. 项目蓝图 (L1)**：在右侧 **「✨ L1 产品共创助手」** 输入你的想法（支持 `⌘V` 粘贴参考图），L1 会追问关键功能与期望 UI 风格，生成人话产品导图与交互式思维导图；后续可随时在同侧边栏讨论修订、点击采纳建议并一键应用。
2. **2. 任务看板 & 快修**：在右侧 **「L1 任务规划助手」** 一键同步拆解或微调任务，点击 **「▶ 一键自动制作全部待办」**；日常改小 Bug 用底部 **「⚡ Quick 轻量快修」**；所有功能做完后点 **「🎨 UI 体检与精修」** 贴截图一键美化界面。
3. **3. 实时监控台**：实时追踪每轮执行流水线、各门禁耗时、打回原因与熔断续跑进度。
4. **🚀 运行与交付中心**：点击顶部 **「▶ 运行」**（或任务全绿后的交付横幅），一键装依赖、一键运行、端口占用自动换端口重试、报错一键送 Quick 修，并支持一键把启动说明写入目标项目 `README.md`。
5. **4. 成本账单 & 避坑铁律**：按模型查看真实 API 费用 vs 会员订阅/免费本地用量，点 **「💰 查 DeepSeek 余额」** 实时核对官方余额，管理项目避坑铁律。

#### 方式 2：全功能命令行参考
```bash
aiteam ui                                            # 启动 Web 工作台
aiteam -C ~/Projects/my-app ui                       # 指定项目目录启动 Web 工作台
aiteam init                                          # 初始化 .ai/config.json（自动继承全局默认配队）
aiteam spec "我想做一个..."                           # L1 交互式多轮追问共创蓝图
aiteam spec --one-shot "详细产品需求"                 # 跳过访谈，一步生成蓝图
aiteam spec --refine "增加深色模式与导出功能"          # 增量修订蓝图并保存双轨版本快照
aiteam plan "第一阶段核心功能"                        # L1 智能规划（自动锁定已完成任务）
aiteam plan --fresh "按最新蓝图从零拆解"               # 归档旧任务表并从零全新拆解
aiteam exec                                          # 启动自动研发闭环
aiteam exec --task T3                                # 仅执行指定任务
aiteam exec --branch                                 # 自动切到独立功能分支执行，保护 main/master
aiteam exec --continue-on-block                      # 某任务熔断时跳过其下游，继续其他独立任务
aiteam exec --dry-run                                # 预览执行计划，不消耗 Token
aiteam quick "修复登录空密码无提示问题"                # 轻量快修（40 步 × 最多 4 轮，支持 --image 贴图）
aiteam quick "修补 T5 报错" --for-task T5            # 关联任务快修，验收通过自动标记 T5 done
aiteam polish "做成精致 macOS 原生风" --image ui.png  # 🎨 强模型看图 UI 体检与精修（不破坏逻辑与单测）
aiteam status                                        # 查看任务看板进度
aiteam report                                        # 查看各角色耗时、Token 与精确账单
aiteam logs --list / aiteam logs --task T2           # 查看按任务拆分的运行日志
aiteam github status                                 # 查看 GitHub 远端、分支与未提交改动
```

---

### 六、配置文件参考（全局 vs 单项目）

AI Team 将配置清晰隔离为两层，**彻底避免把你的个人密钥提交进任何项目仓库**：

| 配置文件 | 存放位置 | 是否进 Git | 存放内容 |
| :--- | :--- | :--- | :--- |
| **本机全局配置** | `~/.aiteam/credentials.json`（权限 `0600`） | **否**（在用户家目录） | 各平台 API Key / Base URL、自定义 CLI 路径、全局 Ollama 参数、以及点「🌍 设为所有新项目默认」保存的 5 角色默认配队 |
| **单项目配置** | `<你的项目>/.ai/config.json` | **否**（自动写入 `.git/info/exclude`） | 当前项目使用的角色引擎与模型、门禁命令（`lint_cmd` / `verify_cmd`）、Playwright 巡检配置、GitHub 推送策略 |

如需手动微调 `<你的项目>/.ai/config.json`，常用字段如下：

```json
{
  "l1_cmd": ["agy", "-p", "{prompt}"],
  "l2_cmd": ["agy", "-p", "{prompt}"],
  "final_review_cmd": ["agy", "-p", "{prompt}"],
  "ui_polish_cmd": ["agy", "-p", "{prompt}"],
  "r_cmd": ["deepseek", "--workspace", ".", "--no-global", "--read-only", "--quiet", "--max-steps", "{max_steps}", "--prompt", "{prompt}"],
  "l3_cmd": ["deepseek", "--workspace", ".", "--no-global", "--quiet", "--max-steps", "{max_steps}", "--prompt", "{prompt}"],
  "role_models": {
    "l1": "",
    "l2": "",
    "final_review": "",
    "ui_polish": "",
    "r": "deepseek-chat",
    "l3": "deepseek-chat",
    "l3_local": "qwen2.5-coder:14b"
  },
  "ollama_base_url": "http://127.0.0.1:11434/v1",
  "ollama_num_ctx": 8192,
  "ollama_num_predict": 2048,
  "ollama_keep_alive": "30m",
  "ollama_idle_timeout_s": 300,
  "use_native_deepseek_agent": true,
  "l3_max_steps": 60,
  "l3_retry_max_steps": 40,
  "quick_max_steps": 40,
  "max_retries": 3,
  "max_total_attempts": 6,
  "enable_l1_assist": false,
  "auto_resume_after_escalation": true,
  "escalation_resume_max_rounds": 3,
  "github_auto_push": true,
  "github_auto_pr": false,
  "protected_branches": ["main", "master"],
  "lint_cmd": "",
  "verify_cmd": "",
  "browser_inspect": {
    "enabled": false,
    "only_frontend_tasks": true,
    "visual_audit_mode": "final_ui_only",
    "url": "http://127.0.0.1:5173",
    "routes": ["/"],
    "frontend_cmd": "",
    "backend_cmd": "",
    "backend_health_url": "",
    "block_on_runtime_error": true
  }
}
```

---

### 七、常见问题排查（FAQ）

1. **我没有 `agy` / `kimi` / `claude`，只有 1 个 DeepSeek Key（或只有 Ollama），能完整运行吗？**
   - **完全可以！** 打开 **`⚙ 设置 → 🔑 API / CLI / 本地模型`** 填好你的 DeepSeek Key（或连上本机 Ollama），再去 **`🤖 模型与策略`** 把 5 张角色卡片都选成 `deepseek (云端)`（或 `ollama (本地)`），点 **「🌍 设为所有新项目默认」** 即可零 CLI 跑通全流程。
2. **提示 `未找到命令 claude / kimi / agy`？**
   - 要么未安装，要么安装路径不在后台默认 `PATH` 中。打开 **`⚙ 设置 → 🔑 API / CLI / 本地模型 → 🧰 CLI 工具`**，先在终端运行 `which claude` 拿到绝对路径，点该行右侧 **`⚙ 路径`** 填进去保存即可变绿；或直接把该角色切为 `deepseek` / `ollama`。
3. **报错 `目标目录不是 Git 仓库`？**
   - AI Team 执行编码时需要 Git 实现白名单越界回滚与任务存档。可在页面顶部直接点「初始化当前项目」，或在目标目录运行 `git init && git add -A && git commit -m "init"`。（注意：配置 API Key、Ollama 和默认配队不受此限制，任何时候都能配！）
4. **账单里的费用和官方后台一致吗？Kimi 会员怎么区分？**
   - **DeepSeek** 按北京时间峰谷分时计费（工作日 9:00–12:00、14:00–18:00 原价，其余夜间/午休/周末全天 5 折半价）精确计算，并可在「成本账单」页点 **「💰 查 DeepSeek 余额」** 0-Token 直查官方账户余额。
   - **Kimi Code 会员**会自动读取 `~/.kimi-code/config.toml` 的 OAuth 登录态，在账单中标注为「会员订阅（不扣 API 余额）」，不会混入按量 API 费用。
5. **项目做完了，怎么一键启动看效果？**
   - 点右上角 **`▶ 运行`**（或任务全部完成后的绿色横幅）打开 **「🚀 运行与交付中心」**：一键装依赖、一键运行、端口冲突自动换端口重试、报错一键送 Quick 修，并可复制脱离 AI Team 独立运行的命令。
6. **拉取或更新了 `AI_team` 最新代码，Web 页面没生效？**
   - 工作台会自动检测 `run.py` / `web.py` 更新，右上角会出现 **`🔄 后端已更新·点此重启`**，点击即可原地热重启并自动刷新页面。
7. **Windows 用户怎么用？**
   - 强烈推荐在 **WSL2 (Ubuntu)** 下按上面的 Linux 步骤安装启动，浏览器直接访问 `http://127.0.0.1:8765` 体验最佳；若使用原生 Windows，请安装 Python 3.9+ 与 Git for Windows，并用 `python web.py` 启动。

---

<a id="english"></a>
## English Documentation

### Table of Contents
1. [Core Architecture & Fixed Golden Workflow](#1-core-architecture--fixed-golden-workflow)
2. [Key Features](#2-key-features)
3. [Download, Installation & Launch (1-Minute Quickstart)](#3-download-installation--launch-1-minute-quickstart)
4. [Complete Configuration Guide: API Keys, Local LLM, CLI Tools & Role Lineup](#4-complete-configuration-guide-api-keys-local-llm-cli-tools--role-lineup)
5. [Workflow Usage (Web Studio & Full CLI Reference)](#5-workflow-usage-web-studio--full-cli-reference)
6. [Configuration Reference (Global vs Per-Project)](#6-configuration-reference-global-vs-per-project)
7. [Frequently Asked Questions (FAQ)](#7-frequently-asked-questions-faq)

---

### 1. Core Architecture & Fixed Golden Workflow

Running a single top-tier model from start to finish usually hits 4 walls: **runaway token costs**, **self-review blind spots**, **endless debug loops**, and **drift between product goals and implementation**. AI Team Studio separates engineering into **5 clear core roles**, and every single role can independently run on a cloud API, an external CLI, or local Ollama:

| Role Card | Responsibility | Supported Engines | Key Design |
| :--- | :--- | :--- | :--- |
| **1. L1 Blueprint & Task Planner** | Interactive blueprint co-creation (human-friendly product map + `.ai/SPEC.md`), proactive UI style alignment, smart incremental task planning & localized oversized-task splitting | `agy` / `claude` / `codex` / `kimi` / `deepseek` / `ollama` | Strong model locks down architecture & task granularity; not called during normal execution to save quota (optional "L1 Rescue Assist" toggle in Settings) |
| **2. L3 Coding (Implementation & Tests)** | Writes production code & tests (60 steps), lean bug-fix rounds (40 steps), and Quick Fix (40 steps) | Cloud `deepseek` (native HTTP API) / Local `ollama` / any CLI | Atomic multi-hunk `edit_file(edits=[...])`, 95%+ KV Cache hit rate, smart post-edit & failed-edit loop guards, ultra-lean fix prompts from round 2+ |
| **3. R Read-Only Code Audit & Judge** | Catches logic bugs, null/bounds issues, and zero-assertion fake tests before L2; runs semantic duplicate-failure detection (`R-judge`) | `deepseek` (tool-free JSON direct API) / Local `ollama` / any CLI | Strictly read-only; zero-tool direct JSON call finishes in ~1s for fractions of a cent |
| **4. L2 Content Review & Takeover** | Reviews feature completeness, product usability & visual/UX polish; proposes surgical fixes or takes over directly when L3 stalls | `agy` / `kimi` / `claude` / `codex` / `deepseek` / `ollama` | **Separation of duties**: whenever L2 edits code directly, a **fresh independent final-review session** audits it automatically to prevent self-approval |
| **5. 🎨 UI Visual Audit & Polish** | After low-cost L3 finishes business logic, inspects real screenshots and upgrades site-wide Design Tokens, layout spacing, alignment & visual hierarchy in one pass | `agy` / `kimi` / `claude` / `codex` / `deepseek` / `ollama` | Recommended to assign a strong multimodal vision model; configurable in Settings or overridden per run in the Polish modal |

```mermaid
flowchart TD
    U[User Idea / Pasted Reference Images] --> L1S["L1 Blueprint Co-Creation<br/>Product Mind Map + .ai/SPEC.md"]
    L1S --> L1P["L1 Smart Task Planning / Incremental Sync<br/>Locks Done Tasks + Splits Oversized Only"]
    L1P --> L3["L3 Coding (Native DeepSeek API /<br/>Local Ollama / Any CLI)"]

    L3 --> GATE["0-Token Deterministic Gates<br/>Zero-Diff Check → Whitelist Rollback → TSX↔CSS Contract Audit → Lint → Unit Tests → Optional Playwright"]
    GATE -- "Out-of-Scope Report (OOS)" --> COORD["Coordinator Auto-Patches Whitelist / Scope → Retry"]
    GATE -- Failed --> JUDGE
    GATE -- Passed --> R["R Read-Only Code Audit (Tool-Free JSON Direct)"]
    R -- Rejected --> JUDGE
    R -- Passed --> L2R["L2 Content & UX Review (Block P0/P1 · Pass P2)"]
    L2R -- Rejected --> JUDGE
    L2R -- Passed --> COMMIT["Auto Git Commit + Project Lessons → 🚀 Run & Delivery Center / 🎨 UI Polish"]

    JUDGE["Repeat-Failure Judge (Hash Fast-Path → R-judge Semantic Check)"]
    JUDGE -- "New Issue & Rounds 1–3" --> L3FIX["L3 Lean Fix / Max-Steps Resume (40 steps)"]
    L3FIX --> GATE
    JUDGE -- "Rounds 4–5" --> ESC1["Escalation 1: L2 Surgical Plan → L3 Executes"]
    ESC1 -- Still Failing --> ESC2["Escalation 2: L2 Direct Takeover → Fresh Independent Final Review"]
    ESC2 -- Still Failing --> DIAG["Root-Cause Diagnosis → Auto Lean Resume (Up to 3 Rounds, Stop on Same Error)"]
```

---

### 2. Key Features

- **Unified Visual Settings Center (`⚙ Settings`)**: No manual JSON editing or shell `export` boilerplate! Configure everything from the browser via the 3-subtab **`🔑 API / CLI / Local LLM`** pane (2×2 Cloud API Key grid, Local Ollama tester & collapsible tuning params, macOS-style CLI status list with custom path drawer) and the 5-card **`🤖 Models & Policy`** pane, then save once with **`🌍 Save as Global Default`**.
- **Zero-CLI Native Engines + Lossless Token-Saving Runtime**:
  - Built-in pure-Python native coding engines for **DeepSeek (and any OpenAI-compatible gateway)** and **Local Ollama** — all roles work with zero external CLI installs;
  - Strict append-only message history maximizes 95%+ KV Cache hits; atomic batch `edit_file(edits=[...])` cuts multi-hunk edit turns by 30%–50%; automatic ±5-line context on edit mismatch; smart loop guards stop runaway inline debug scripts or repeated failed edits without discarding disk edits; ANSI color codes are stripped from failure logs; 0-Token TSX↔CSS contract audit supports dynamic template prefixes (`--${...}`).
- **Multimodal Image Paste & 🎨 Vision-Guided UI Polish**: Paste (`⌘V`), drag-and-drop, or upload reference mockups and live screenshots directly into the Blueprint Assistant, Task Planner, Quick Fix, and UI Polish modals (stored locally in `.ai/uploads/`, never committed to Git). After L3 completes business logic, run one-click **「🎨 UI Visual Audit & Polish」** to elevate visual quality without breaking business logic or tests.
- **Dual-Track Blueprint + Human-Friendly / Developer Mode**: Defaults to a non-programmer-friendly Product Map, interactive Mind Map, and plain-language execution cards; toggle **Developer Mode** anytime to inspect raw `.ai/SPEC.md`, Git branches, test commands, and full logs.
- **🚀 Run & Delivery Center**: Auto-detects how to run Web, API, Electron desktop, or Python projects; provides one-click dependency install & launch, **automatic alternate-port retry on port conflicts**, one-click crash-log handoff to Quick Fix, standalone terminal commands, and automatic `README.md` run-guide sync.
- **Accurate Cost Billing, Live Balance Check & Domain-Filtered Lessons**:
  - Accurately computes DeepSeek Beijing Time **peak / off-peak (50% discount)** API costs and includes a 0-Token **「💰 DeepSeek Balance」** button (`GET /user/balance`);
  - Automatically detects **Kimi Code membership subscriptions** (from `~/.kimi-code/config.toml`) and subscription CLIs (`agy`, `claude`, `codex`), keeping exact pay-as-you-go API spend cleanly separated from subscription usage;
  - Auto-maintains up to 15 deduplicated Project Lessons, filtered by pure-logic vs UI/styling domain so backend tasks aren't polluted with CSS rules.
- **GitHub Integration & Protected Branch Guard**: Built-in Commit / Pull / Push / Branch / PR controls with hard protection preventing AI auto-pushes to `main` / `master`.

---

### 3. Download, Installation & Launch (1-Minute Quickstart)

#### 1. System Requirements
- **OS**: macOS / Linux (Windows: **WSL2** strongly recommended, or native Python 3.9+ with Git Bash)
- **Python**: `3.9+` (**zero `pip install` dependencies** — pure standard library)
- **Git**: `2.23+`
- **Optional Extras (skip if not needed)**:
  - **Node.js 18+ & Playwright**: Only needed for **「🌐 Live Browser Inspection」** on web projects
  - **GitHub CLI (`gh`)**: Only needed for one-click GitHub repo creation & PRs

Verify prerequisites in your terminal:
```bash
python3 --version   # must be >= 3.9
git --version       # must be >= 2.23
```

#### 2. Clone & Launch the Web Studio
```bash
# Clone the repository (add `-b AI_team_1.2` for the latest 1.2 branch)
git clone https://github.com/zhenkaifu/AI_team.git
cd AI_team

# Launch Web Studio immediately (listens on http://127.0.0.1:8765 and opens browser)
python3 web.py

# Use a custom port if 8765 is busy:
python3 web.py --port 8788
```

#### 3. Highly Recommended: Add a Global `aiteam` Shell Alias
Add the following line to `~/.zshrc` (macOS) or `~/.bashrc` (Linux), **replacing the path with your actual absolute clone path**:
```bash
echo 'alias aiteam="python3 /your/actual/path/AI_team/run.py"' >> ~/.zshrc
source ~/.zshrc
```
You can then run `aiteam ui`, `aiteam exec`, `aiteam quick "..."`, etc. from any project folder.

#### 4. Optional Dependencies (Skip If Not Needed)
```bash
# Optional 1: Enable Playwright Live Browser Inspection (Web projects only)
cd /your/actual/path/AI_team
npm install
npx playwright install chromium

# Optional 2: Enable one-click GitHub repo & PR creation (macOS example)
brew install gh
gh auth login
```

---

### 4. Complete Configuration Guide: API Keys, Local LLM, CLI Tools & Role Lineup

Start `python3 web.py`, open `http://127.0.0.1:8765`, and click **`⚙ Settings`** in the top-right bar. **You can configure all API keys, local models, CLI paths, and global default role assignments immediately — even before initializing a Git repository!**

#### 🚀 Choose Your 30-Second Starter Lineup (Pick Any One)

| Best For | What You Need | 3 Steps Inside **`⚙ Settings`** |
| :--- | :--- | :--- |
| **Setup A: Zero-CLI Cloud (Easiest)** | **1 DeepSeek API Key** (or any OpenAI-compatible gateway key) | 1. **`🔑 API / CLI / Local LLM` → `🔑 Cloud API Keys`** → enter your DeepSeek Key (plus Base URL if using a gateway) → click **Save All Changes** + **⚡ Test**<br/>2. Switch to **`🤖 Models & Policy`** → set all 5 role cards to `deepseek (cloud)` (`deepseek-chat`, or `deepseek-reasoner` for L1/L2)<br/>3. Click **`🌍 Save as Global Default`** → Done! |
| **Setup B: 100% Free Local Offline** | **Ollama** installed locally (zero API keys needed) | 1. Run `ollama serve` and `ollama pull qwen2.5-coder:14b` in terminal<br/>2. **`🔑 API / CLI / Local LLM` → `🖥 Local Ollama`** → click **🔍 Test & Refresh** → click your model chip → click **💾 Save Config**<br/>3. Switch to **`🤖 Models & Policy`** → assign `ollama (local)` to L3 (or all 5 role cards) → click **`🌍 Save as Global Default`** → Done! |
| **Setup C: Claude / Codex + DeepSeek (Best Value)** | `claude` (or `codex`) CLI + DeepSeek Key | 1. Install & log in to `claude` (or `codex`), confirm **✅ Ready** in **`🧰 CLI Tools`**, and enter your DeepSeek Key in **`🔑 Cloud API Keys`**<br/>2. Switch to **`🤖 Models & Policy`** → assign `claude` (or `codex`) to `L1 / L2 / 🎨 UI Polish` and `deepseek (cloud)` to `L3 / R`<br/>3. Click **`🌍 Save as Global Default`** → Done! |
| **Setup D: Multi-Model Flagship Mix** | `agy` / `kimi` + DeepSeek Key | 1. Enter DeepSeek Key in **`🔑 Cloud API Keys`** and verify `agy` / `kimi` show **✅ Ready** in **`🧰 CLI Tools`**<br/>2. In **`🤖 Models & Policy`**, set `L1 / L2 / 🎨 UI Polish` to `agy` (or `kimi`) and `L3 / R` to `deepseek (cloud)` → click **`🌍 Save as Global Default`** → Done! |

---

#### Step 1: Configure Cloud API Keys & Custom Gateways (`⚙ Settings → 🔑 API / CLI / Local LLM → 🔑 Cloud API Keys`)

1. **Security Guarantee**:
   - All keys entered in the UI are stored **exclusively on your local machine** at `~/.aiteam/credentials.json` (`chmod 0600`, readable only by your OS user) — **never written into any project folder or committed to Git**.
   - Saved keys are always displayed masked (`sk-a****9f2e`). Leaving an input blank on save preserves your existing key; click **Clear** on a card to remove it.
2. **Supported Cloud Providers (2×2 Card Grid)**:
   - **DeepSeek / OpenAI-Compatible Direct API (Primary Recommendation)**:
     - Create an API key on the [DeepSeek Platform](https://platform.deepseek.com/).
     - **Works across all 5 roles with zero CLI installation** via the built-in pure-Python HTTP engine.
     - **Custom OpenAI-Compatible Gateways** (OpenRouter, SiliconFlow, OneAPI, NewAPI, Alibaba Bailian, vLLM, etc.): set **Base URL** to your gateway endpoint (e.g. `https://openrouter.ai/api/v1`), enter your gateway API key, then enter any target model ID inside `🤖 Models & Policy`.
   - **Kimi / Moonshot**: Enter a [Moonshot Platform](https://platform.moonshot.cn/) API key (automatically injected as `KIMI_API_KEY` and `MOONSHOT_API_KEY`). **If you use a Kimi Code subscription** (already signed in via `kimi` CLI), leave this blank — AI Team automatically detects `~/.kimi-code/config.toml` and labels billing as subscription.
   - **Anthropic (Claude)**: Enter your Anthropic API key (auto-injected as `ANTHROPIC_API_KEY`; leave blank if signed in via `claude` browser OAuth).
   - **OpenAI (Codex)**: Enter your OpenAI API key (auto-injected as `OPENAI_API_KEY`; leave blank if signed in via `codex` ChatGPT subscription).
3. **Save & 0-Token Connectivity Test**:
   - Click **「💾 Save All Changes」**, then click **「⚡ Test」** on any card — calls `/models` only (**0 tokens spent**) and reports latency in milliseconds plus available model IDs.

> **Credential Lookup Precedence**: `Web Settings (~/.aiteam/credentials.json)` > `Environment Variables (DEEPSEEK_API_KEY, etc.)` > `CLI Local Config Files`. Keys exported in `~/.zshrc` are detected automatically and shown as "Configured · From Env".

---

#### Step 2: Configure Local LLM with Ollama (`⚙ Settings → 🔑 API / CLI / Local LLM → 🖥 Local Ollama`)

For **free ($0) coding** or **fully offline private environments**:

1. **Install & Start Ollama, Pull a Coding Model**:
   ```bash
   # macOS
   brew install ollama
   # Linux: curl -fsSL https://ollama.com/install.sh | sh
   # Windows: download installer from https://ollama.com/download

   # Start the Ollama server
   ollama serve

   # In another terminal, pull a coding model matching your RAM/VRAM:
   ollama pull qwen2.5-coder:7b       # 8GB–16GB RAM (~5GB, fast & lightweight)
   ollama pull qwen2.5-coder:14b      # 16GB–24GB RAM (~9GB, reliable sweet spot)
   # ollama pull qwen3-coder:30b      # 32GB+ RAM (~18GB MoE, strongest local coding)
   ```
2. **Connect & Pick Model in Settings**:
   - **Server Base URL**: Defaults to `http://127.0.0.1:11434/v1`. If Ollama runs on another GPU machine on your LAN, enter `http://192.168.x.x:11434/v1`.
   - Click **「🔍 Test & Refresh」**: Lists all locally pulled models as clickable chips — **click any chip to select it as your default local model**.
3. **Optional Advanced Inference Parameters (`⚙ Advanced Inference Params`)**:
   - `num_ctx` (Context Window): Keep `8192` on 16GB machines; raise to `16384` or `32768` on 32GB+ RAM.
   - `num_predict` (Max Output Tokens): Defaults to `2048`; raise to `4096` if local Ollama also handles L1 long blueprints.
   - `keep_alive` (VRAM Residency): Defaults to `30m` to avoid reloading weights between consecutive tasks.
   - `idle_timeout` (Per-Step Timeout in Seconds): Defaults to `300`; raise to `600` on slower hardware.
4. **Save & Activate**:
   - Click **「💾 Save Config」**, or click **「🚀 Set as L3 Coding Model」** to assign Ollama to L3 immediately, or jump straight to **`🤖 Models & Policy`** to assign `ollama` to any role.

---

#### Step 3: External CLI Health Probe & Custom Paths (`⚙ Settings → 🔑 API / CLI / Local LLM → 🧰 CLI Tools`)

**Install only the CLIs you plan to use** (skip this step completely if you run purely on DeepSeek Direct API or Local Ollama):

| CLI Tool | Installation Command | Login / Authentication |
| :--- | :--- | :--- |
| **`claude`** | `npm install -g @anthropic-ai/claude-code` | Run `claude` to sign in via browser, or set Anthropic Key in Cloud API Keys |
| **`codex`** | `npm install -g @openai/codex` | Run `codex` to sign in, or set OpenAI Key in Cloud API Keys |
| **`kimi`** | `uv tool install kimi-cli` (or follow Kimi Code CLI docs) | Run `kimi` to sign in with membership, or set Kimi Key in Cloud API Keys |
| **`agy`** | Install Antigravity & enable the `agy` CLI | Sign in to Antigravity |
| **`deepseek`** | **No CLI install needed** (native pure-Python API engine built in) | Enter DeepSeek API Key in Cloud API Keys |
| **`ollama`** | `brew install ollama && ollama serve` | No API key required |
| **`git` / `gh`** | Built-in / `brew install gh` | `gh auth login` (only for repo/PR automation) |

- **CLI Installed But Shown as "Not Found"?**
  - Often happens when a binary lives in `/opt/homebrew/bin`, `~/.local/bin`, or an `nvm` shim directory outside the background process `PATH`.
  - Run `which claude` (or the target binary name) in your terminal, copy the absolute path → in **`🧰 CLI Tools`**, click **`⚙ Path`** on that row → paste the absolute path → click **「💾 Save Custom Paths」**. The status indicator immediately turns **✅ Ready**.

---

#### Step 4: Assign Models to the 5 Core Roles (`⚙ Settings → 🤖 Models & Policy`)

At the top sits the **⚡ Fixed Golden Workflow** card with 2 strategy toggles:
- **Allow L1 Rescue Assist**: Off by default to save top-tier quota; enable to allow L1 to draft a surgical plan before hard escalation.
- **Auto-Resume After Escalation**: On by default; automatically runs up to 3 lean surgical fix rounds using the root-cause diagnosis (stops immediately on repeated identical error).

Below are **5 clean core role cards** (**every change auto-saves live and takes effect on the next call**):
1. **L1 Blueprint & Task Planner**: Assign a strong reasoning/vision model (`agy`, `claude`, `codex`, `kimi`, or `deepseek-reasoner`).
2. **L3 Coding (Implementation & Tests)**: High-frequency coding workhorse — **`deepseek (cloud)` + `deepseek-chat`** (fast, low cost, atomic multi-hunk edits, 95%+ KV Cache) or **local `ollama`** ($0).
3. **R Read-Only Code Audit & Judge**: **`deepseek (cloud)` + `deepseek-chat`** (tool-free JSON direct call, ~1s per review).
4. **L2 Content Review & Takeover**: Assign a strong review/vision model (`agy`, `claude`, `kimi`, `codex`). Whenever L2 edits code directly, an independent fresh session with the same model performs final review automatically.
5. **🎨 UI Visual Audit & Polish**: Follows L2/L1 by default, or pin a dedicated vision-capable model specialized in UI design.

> **Don't Forget**: Click **「🌍 Save as Global Default」** at the bottom so every new project you open or initialize inherits your preferred 5-role lineup automatically!

---

#### Step 5: Other Settings Tabs

- **`🎨 General & Look`**: Dark / Light theme, English / Chinese UI toggle, and **🛠 Developer Mode** switch (plain-language view when off; Git branches, commands, and raw logs when on).
- **`🌐 Live Browser Inspection`** *(Web projects only; skip for desktop/CLI scripts)*: Configure target URL (e.g. `http://127.0.0.1:5173`), routes (e.g. `/, /settings`), visual audit cadence (default **"Final UI task & manual UI Polish only"** to save time and tokens), and optional startup commands.
- **`🚨 Workflow Errors`**: Cross-project error, rejection, and escalation history with per-project filtering and one-click clear.

---

### 5. Workflow Usage (Web Studio & Full CLI Reference)

#### Option 1: Web Visual Studio (Recommended)
```bash
# Option A: Launch from the AI_team directory and switch/create projects via top-left picker
python3 web.py

# Option B: With the `aiteam` alias, launch directly inside any target repository
cd /path/to/your-project
aiteam ui
```
Open `http://127.0.0.1:8765` and move through the 4 top tabs:
1. **1. Blueprint (L1)**: Chat with the right-side **L1 Product Co-Creation Assistant** (paste mockups with `⌘V`), confirm core features & desired UI aesthetic, generate the human-readable Product Map / Mind Map + `.ai/SPEC.md`, and refine iteratively by adopting suggestions.
2. **2. Task Board & Quick Fix**: Use the right-side **L1 Task Planning Assistant** to split or sync tasks, click **「▶ Auto-Build All Pending Tasks」**; use **「⚡ Quick Fix」** for small bug fixes; run **「🎨 UI Visual Audit & Polish」** with screenshots once features are complete.
3. **3. Live Monitor**: Watch the live execution pipeline, per-round gate durations, rejection diagnostics, and auto-resume progress.
4. **🚀 Run & Delivery Center**: Click **「▶ Run」** in the top bar (or the green completion banner) to install dependencies, launch your app, auto-retry alternate ports on port conflicts, send startup crashes directly to Quick Fix, and sync standalone run commands into the target project's `README.md`.
5. **4. Cost Billing & Lessons**: Inspect real API spend vs subscription/free local usage, click **「💰 DeepSeek Balance」** for a 0-token official balance check, and review auto-curated Project Lessons.

#### Option 2: Full CLI Reference
```bash
aiteam ui                                               # Launch Web Studio
aiteam -C ~/Projects/my-app ui                          # Launch Web Studio targeting a specific folder
aiteam init                                             # Initialize .ai/config.json (inherits global defaults)
aiteam spec "I want to build..."                        # Interactive multi-turn L1 blueprint co-creation
aiteam spec --one-shot "Detailed product requirements"  # Generate blueprint in one shot
aiteam spec --refine "Add dark mode and PDF export"     # Incrementally revise blueprint & save diff snapshot
aiteam plan "Phase 1 core features"                     # Smart L1 task planning (locks done tasks)
aiteam plan --fresh "Re-plan from scratch"              # Archive old tasks & re-plan cleanly from SPEC.md
aiteam exec                                             # Start autonomous build loop
aiteam exec --task T3                                   # Run a single specific task
aiteam exec --branch                                    # Run on an isolated feature branch (protects main/master)
aiteam exec --continue-on-block                         # Skip blocked downstream tasks and continue independent ones
aiteam exec --dry-run                                   # Preview execution plan (0 tokens)
aiteam quick "Fix empty password validation"            # Lean Quick Fix (40 steps × up to 4 rounds, supports --image)
aiteam quick "Fix T5 failure" --for-task T5             # Task-linked Quick Fix (auto-marks T5 done on pass)
aiteam polish "Upgrade to clean macOS style" --image ui.png  # 🎨 Vision-guided UI audit & polish
aiteam status                                           # View task board status
aiteam report                                           # View per-role duration, tokens & exact cost breakdown
aiteam logs --list / aiteam logs --task T2              # Inspect per-task execution logs
aiteam github status                                    # Inspect GitHub remote, branch & working tree status
```

---

### 6. Configuration Reference (Global vs Per-Project)

AI Team cleanly separates credentials from project settings so **personal secrets can never leak into Git**:

| File | Location | Committed to Git? | Contents |
| :--- | :--- | :--- | :--- |
| **Global Machine Config** | `~/.aiteam/credentials.json` (`chmod 0600`) | **No** (user home dir) | Cloud API keys & Base URLs, custom CLI binary paths, global Ollama params, and your saved 5-role Global Default lineup |
| **Per-Project Config** | `<your-project>/.ai/config.json` | **No** (auto-added to `.git/info/exclude`) | Active role engines & model IDs for this project, `lint_cmd` / `verify_cmd`, Playwright settings, and GitHub push policy |

Sample `<your-project>/.ai/config.json` reference:

```json
{
  "l1_cmd": ["agy", "-p", "{prompt}"],
  "l2_cmd": ["agy", "-p", "{prompt}"],
  "final_review_cmd": ["agy", "-p", "{prompt}"],
  "ui_polish_cmd": ["agy", "-p", "{prompt}"],
  "r_cmd": ["deepseek", "--workspace", ".", "--no-global", "--read-only", "--quiet", "--max-steps", "{max_steps}", "--prompt", "{prompt}"],
  "l3_cmd": ["deepseek", "--workspace", ".", "--no-global", "--quiet", "--max-steps", "{max_steps}", "--prompt", "{prompt}"],
  "role_models": {
    "l1": "",
    "l2": "",
    "final_review": "",
    "ui_polish": "",
    "r": "deepseek-chat",
    "l3": "deepseek-chat",
    "l3_local": "qwen2.5-coder:14b"
  },
  "ollama_base_url": "http://127.0.0.1:11434/v1",
  "ollama_num_ctx": 8192,
  "ollama_num_predict": 2048,
  "ollama_keep_alive": "30m",
  "ollama_idle_timeout_s": 300,
  "use_native_deepseek_agent": true,
  "l3_max_steps": 60,
  "l3_retry_max_steps": 40,
  "quick_max_steps": 40,
  "max_retries": 3,
  "max_total_attempts": 6,
  "enable_l1_assist": false,
  "auto_resume_after_escalation": true,
  "escalation_resume_max_rounds": 3,
  "github_auto_push": true,
  "github_auto_pr": false,
  "protected_branches": ["main", "master"],
  "lint_cmd": "",
  "verify_cmd": "",
  "browser_inspect": {
    "enabled": false,
    "only_frontend_tasks": true,
    "visual_audit_mode": "final_ui_only",
    "url": "http://127.0.0.1:5173",
    "routes": ["/"],
    "frontend_cmd": "",
    "backend_cmd": "",
    "backend_health_url": "",
    "block_on_runtime_error": true
  }
}
```

---

### 7. Frequently Asked Questions (FAQ)

1. **I don't have `agy`, `kimi`, or `claude` — only 1 DeepSeek API key (or only local Ollama). Can I run everything?**
   - **Yes!** Open **`⚙ Settings → 🔑 API / CLI / Local LLM`**, enter your DeepSeek key (or connect Ollama), switch to **`🤖 Models & Policy`**, set all 5 role cards to `deepseek (cloud)` (or `ollama (local)`), and click **「🌍 Save as Global Default」**. Zero external CLIs needed.
2. **Error: `command not found: claude / kimi / agy`?**
   - Either the CLI is not installed, or it resides outside the background server's `PATH`. Open **`⚙ Settings → 🔑 API / CLI / Local LLM → 🧰 CLI Tools`**, find the absolute path via `which claude` in your terminal, click **`⚙ Path`** on that row, paste the path, and click **「💾 Save Custom Paths」** — or switch that role to `deepseek` / `ollama`.
3. **Error: `Target directory is not a Git repository`?**
   - AI Team uses Git during task execution for whitelist rollback and atomic per-task commits. Click **"Initialize Current Project"** in the top bar or run `git init && git add -A && git commit -m "init"` in the project directory. *(Configuring API keys, Ollama, and global defaults works anytime without Git!)*
4. **How accurate is Cost Billing? How are Kimi memberships handled?**
   - **DeepSeek** uses exact Beijing Time peak/off-peak pricing (full rate Mon–Fri 09:00–12:00 & 14:00–18:00 CST; 50% off nights, lunch break & weekends) and offers a 0-Token **「💰 DeepSeek Balance」** live check against DeepSeek's official API.
   - **Kimi Code memberships** are auto-detected via `~/.kimi-code/config.toml` and marked as subscription usage rather than pay-as-you-go API spend.
5. **How do I launch and test the finished project?**
   - Click **`▶ Run`** in the top-right bar (or the green completion banner) to open the **「🚀 Run & Delivery Center」**: one-click dependency install & launch, automatic alternate-port retry on port conflicts, one-click crash handoff to Quick Fix, and copyable standalone terminal commands.
6. **I pulled newer `AI_team` code — why didn't the Web UI reflect backend changes yet?**
   - The Web Studio automatically watches `run.py` and `web.py` and displays a **`🔄 Backend Updated · Click to Restart`** button in the top-right corner for one-click in-place hot restart.
7. **How should Windows users run AI Team Studio?**
   - **WSL2 (Ubuntu)** is strongly recommended (follow the Linux steps and open `http://127.0.0.1:8765` in your Windows browser). On native Windows, install Python 3.9+ and Git for Windows, then start with `python web.py`.
