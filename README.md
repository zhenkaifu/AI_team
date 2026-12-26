# AI Team Studio — Multi-Role Autonomous Coding Workflow

> [中文文档](#中文) | [English Documentation](#english)

**AI Team Studio** 是一个**零 Python 第三方依赖**（纯 Python 3.9+ 标准库 + 零构建单文件 Web 控制台）的多角色 AI 协同研发工作台。它可无侵入接入任意本地 Git 仓库（`.ai/` 自动写入 `.git/info/exclude`，绝不污染你的项目提交历史），把不同能力与价格梯队的模型编排成从「想法 → 蓝图 → 拆任务 → 写代码 → 自动自检与审查 → 一键运行交付」的完整闭环。

- **上手零门槛**：**不需要安装任何外部 CLI**！只要有 **1 个 DeepSeek API Key**（或任意 OpenAI 兼容中转 Key），或者本地装了 **Ollama（0 元离线）**，直接在网页 **「⚙ 设置」** 里填好、点一下一键配队预设就能开跑；如果你手头有 `claude` / `codex` / `kimi` / `agy` CLI，也能按角色自由混搭。
- **开箱即交付**：所有任务跑完后，内置 **「🚀 运行与交付中心」** 自动识别启动命令、支持一键运行体验、端口冲突自动换端口重试、并自动同步独立启动说明到目标项目 `README.md`。

---

<a id="中文"></a>
## 中文文档

### 目录
1. [核心架构与角色分工](#一核心架构与角色分工)
2. [核心特性一览](#二核心特性一览)
3. [下载与启动（1 分钟跑起来）](#三下载与启动1-分钟跑起来)
4. [完整配置指南：API Key、CLI 工具、本地大模型与配队（重点）](#四完整配置指南api-keycli-工具本地大模型与配队重点)
5. [使用流程（Web 控制台 & 命令行）](#五使用流程web-控制台--命令行)
6. [配置文件参考（全局 vs 单项目）](#六配置文件参考全局-vs-单项目)
7. [常见问题排查（FAQ）](#七常见问题排查faq)

---

### 一、核心架构与角色分工

用单个顶级模型从头写到尾，通常会遇到 4 个痛点：**Token 成本失控**、**自写自审放水**、**单点卡死死循环**、**需求与任务割裂**。AI Team 把研发拆成 4 个各司其职的角色，且**每个角色都可以自由替换为你拥有的任意引擎或模型**：

| 角色 | 职责 | 支持引擎 | 说明 |
| :--- | :--- | :--- | :--- |
| **L1 总管 & 规划层** | 交互式蓝图共创（人话产品导图 + `.ai/SPEC.md`）、智能任务拆解与增量同步、超大任务二次拆细 | `agy` / `claude` / `codex` / `kimi` / `deepseek` / `ollama` | 负责把架构与任务粒度定准；执行期默认不调用 L1 省 Token（可在设置中按需开启「强模型救急」） |
| **L3 执行开发层** | 编写业务代码与测试（60 步）、常规极简修错（40 步）、Quick 轻量快修（40 步） | 云端 `deepseek`（原生直连）/ 本地 `ollama` / 任意 CLI | 第 2 轮起自动切换**极简纯修错提示词**（砍掉 >70% 冗余上下文）；支持原生 API 直连吃满 90% KV Cache 折扣 |
| **R 代码审计 & 判重** | 在 L2 前拦截逻辑 Bug / 越界 / 假通过；执行连续报错语义判重（`R-judge`） | `deepseek`（原生零工具 JSON 直连）/ 本地 `ollama` / 任意 CLI | 严格只读不改文件，零工具直连省去 >2,000 Token 工具 Schema 开销 |
| **L2 验收 & 排错接管** | 验收产品功能与真实体验（可结合 Playwright 截图与报错证据）；L3 卡壳时出修改方案或亲自修码 | `kimi` / `claude` / `codex` / `deepseek` / `ollama` | L2 亲自修完的代码自动交由**独立新会话终审**，杜绝自写自审 |

```mermaid
flowchart TD
    U[用户想法] --> L1S["L1 蓝图共创<br/>人话导图 + .ai/SPEC.md"]
    L1S --> L1P["L1 智能任务拆解 / 增量同步<br/>锁定 done + 仅拆超大任务"]
    L1P --> L3["L3 编码 (云端 DeepSeek 原生直连<br/>或本地 Ollama / 任意 CLI)"]

    L3 --> GATE["0-Token 确定性门禁<br/>零改动拦截 → 白名单回滚 → Lint → 单测 → 可选 Playwright 巡检"]
    GATE -- 未通过 --> JUDGE
    GATE -- 通过 --> R["R 只读代码审计 (零工具 JSON 直连)"]
    R -- 打回 --> JUDGE
    R -- 通过 --> L2R["L2 内容与体验验收"]
    L2R -- 打回 --> JUDGE
    L2R -- 通过 --> COMMIT["自动 Git 提交 + 沉淀避坑铁律 → 🚀 运行与交付中心"]

    JUDGE["判重裁判 (哈希快判 → R-judge 语义判重)"]
    JUDGE -- "不同新问题 & 第 1~3 轮" --> L3FIX["L3 极简纯修错 (40 步)"]
    L3FIX --> GATE
    JUDGE -- "同错 或 达到升级阈值" --> ESC1["升级 1：L2 出修改方案 → L3 执行"]
    ESC1 -- 仍未过 --> ESC2["升级 2：L2 亲自修码 → 独立新会话终审"]
    ESC2 -- 仍未过 --> DIAG["熔断诊断 → 自动带诊断极简续跑 (最多 3 轮，同错立停)"]
```

---

### 二、核心特性一览

- **可视化统一设置中心（⚙ 设置）**：无需手改配置文件或终端环境变量！在网页即可一站式配置 **API Key / 自定义中转 Base URL**、**本地大模型（Ollama）地址与参数**、**CLI 安装检测与自定义路径**、**按角色选模型 + 一键配队预设**、**保存为所有新项目全局默认**。
- **多模态贴图输入 & 🎨 强模型 UI 视觉精修**：在 **蓝图共创助手、任务规划助手、Quick 快修、UI 精修** 均支持直接 `⌘V` 粘贴/拖拽/上传参考图与运行截图（仅存 `.ai/uploads/` 绝不进 Git）；L1 蓝图阶段主动询问期望的 UI 呈现风格并落盘视觉设计系统；低成本 L3 做完功能后支持 **末位 UI 任务看图验收** 及一键 **「🎨 UI 体检与精修」**，用 1 次强模型彻底拉升界面颜值。
- **双轨零 CLI 原生直连引擎**：**DeepSeek（含任意 OpenAI 兼容中转站）** 与 **本地 Ollama** 均内置纯 Python 原生编码与对话引擎，L1 / L2 / R / L3 / 终审全角色无需安装任何外部 CLI 即可跑通。
- **双轨可视化蓝图 + 极简人话视角**：默认提供非程序员友好的产品导图、交互式思维导图与人话进度卡片；右上角设置里可随时切换「🛠 开发者模式」查看完整 `.ai/SPEC.md`、Git 分支、单测命令与原始日志。
- **🚀 运行与交付中心**：项目完成后自动探测运行方式（Web / API / Electron 桌面端 / Python 脚本），支持一键启动与停止、**端口冲突自动换端口重试**、启动报错一键带日志送 Quick 修、复制独立启动命令，并自动将启动说明同步到项目 `README.md`。
- **Playwright 无头浏览器巡检（可选，0 Token）**：验收前自动打开真实页面采集 `console.error`、4xx/5xx、白屏/死按钮状态与截图，作为真实证据交给 L2。
- **真实成本账单 & 项目避坑铁律**：按模型精确统计输入/输出/缓存命中 Token 与人民币预估花费（区分按量 API 与 0 元本地 Ollama）；自动沉淀最多 15 条去重避坑铁律并注入后续任务。
- **GitHub 一体化 & 防误推保护**：Web 端一站式 Commit / Pull / Push / 建分支 / 创建 PR；强制保护 `main` / `master` 不被 AI 自动直推。

---

### 三、下载与启动（1 分钟跑起来）

#### 1. 基础环境要求
- **操作系统**：macOS / Linux（Windows 建议使用 WSL2）
- **Python**：`3.9+`（**不需要 `pip install` 任何第三方包**）
- **Git**：`2.23+`
- **可选依赖**：
  - **Node.js 18+ & Playwright**：仅在需要「🌐 真机巡检」功能时安装
  - **GitHub CLI (`gh`)**：仅在需要「一键创建 GitHub 仓库 / 自动发 PR」时安装

验证基础环境：
```bash
python3 --version   # 需 >= 3.9
git --version       # 需 >= 2.23
```

#### 2. 下载并启动 Web 控制台
```bash
git clone https://github.com/zhenkaifu/AI_team.git
cd AI_team

# 直接启动可视化工作台（默认监听 http://127.0.0.1:8765 并自动打开浏览器）
python3 web.py
```

#### 3. 强烈推荐：添加全局 `aiteam` 命令别名
把下面一行加入 `~/.zshrc`（macOS）或 `~/.bashrc`（Linux），**把路径换成你实际克隆的绝对路径**：
```bash
echo 'alias aiteam="python3 /你的实际路径/AI_team/run.py"' >> ~/.zshrc
source ~/.zshrc
```
之后在任意目录都可以直接运行 `aiteam ui`、`aiteam exec`、`aiteam quick "..."` 等命令。

#### 4. 可选依赖安装（按需跳过）
```bash
# 如需启用「🌐 真机巡检（Playwright 无头浏览器自动验收）」
cd /你的实际路径/AI_team
npm install
npx playwright install chromium

# 如需启用「一键创建 GitHub 仓库 / 创建 PR」（macOS 示例）
brew install gh
gh auth login
```

---

### 四、完整配置指南：API Key、CLI 工具、本地大模型与配队（重点）

打开 `http://127.0.0.1:8765` 后，点击右上角 **`⚙ 设置`**，所有配置都在这里可视化完成——**即使你当前目录还没 `git init`，也可以先把 API Key、本地模型和默认配队全配好！**

---

#### 🚀 30 秒选好你的入门方案（任选其一）

| 适合人群 | 需要的东西 | 在「⚙ 设置」里的 3 步操作 |
| :--- | :--- | :--- |
| **方案 A：最省事云端版（零 CLI！）** | **只需 1 个 DeepSeek API Key**（或任意 OpenAI 兼容中转站 Key） | 1. **`🔑 API / CLI / 本地模型`** → 填入 DeepSeek Key（如用中转站顺手填 Base URL）→ 点 **保存** + **⚡ 测试连通**<br/>2. 切到 **`🤖 模型与策略`** → 点预设 **`🔑 仅 DeepSeek（零 CLI）`**<br/>3. 点 **`🌍 设为所有新项目默认`** → 完成！ |
| **方案 B：全本地 0 元离线版** | 本机安装 **Ollama**（无需任何 API Key） | 1. 终端跑 `ollama serve` 和 `ollama pull qwen2.5-coder:14b`<br/>2. **`🔑 API / CLI / 本地模型`** → 本地大模型卡片点 **🔍 测试连接并刷新模型** → 选中你的模型 → 点 **保存**<br/>3. 切到 **`🤖 模型与策略`** → 点预设 **`🖥 纯本地 Ollama（0 元）`** → 点 **`🌍 设为所有新项目默认`** → 完成！ |
| **方案 C：Claude / Codex + DeepSeek** | `claude`（或 `codex`）CLI + DeepSeek Key | 1. 安装并登录 `claude`（或 `codex`），在 **`🔑 API / CLI / 本地模型`** 确认 CLI 显示 **✅ 已就绪**，并填好 DeepSeek Key<br/>2. 切到 **`🤖 模型与策略`** → 点预设 **`🛠 Claude + DeepSeek`**（或自行把 L1/L2 改成 `codex`）<br/>3. 点 **`🌍 设为所有新项目默认`** → 完成！ |
| **方案 D：多模型旗舰混搭** | `agy` + `kimi` + DeepSeek Key | 1. 在 **`🔑 API / CLI / 本地模型`** 填好 DeepSeek Key，确认 `agy`、`kimi` 显示 **✅ 已就绪**<br/>2. 在 **`🤖 模型与策略`** 点 **`👑 旗舰混搭（agy+Kimi+DS）`** → 完成！ |

---

#### 步骤 1：配置云端 API Key 与接口地址（`⚙ 设置 → 🔑 API / CLI / 本地模型`）

1. **安全说明（重要）**：
   - 你在设置里填的所有 API Key **只保存在本机 `~/.aiteam/credentials.json`（文件权限 `0600`，仅当前系统用户可读）**，**绝不会写入任何项目文件夹，也不会被 `git commit` 上传**。
   - 保存后页面只显示脱敏掩码（如 `sk-a****9f2e`），留空输入框直接点保存不会清空已有 Key；如需删除，点击对应卡片的 **「清空」** 按钮即可。
2. **各服务商配置说明**：
   - **DeepSeek / OpenAI 兼容直连（主力推荐）**：
     - 前往 [DeepSeek 开放平台](https://platform.deepseek.com/) 申请 API Key。
     - **零 CLI 优势**：只要填了 DeepSeek Key，L1 / L2 / R / L3 / 终审全部支持纯 Python 原生直连，**不用装任何外部 CLI**。
     - **支持第三方 OpenAI 兼容中转站**（如 OpenRouter、SiliconFlow、OneAPI、NewAPI、阿里云百炼、vLLM 等）：把 **Base URL** 改成中转地址（如 `https://api.siliconflow.cn/v1`），填入对应 Key，再在「🤖 模型与策略」的「模型名」输入框填入目标模型 ID 即可！
   - **Kimi / Moonshot**：填写 [Moonshot 开放平台](https://platform.moonshot.cn/) API Key，保存后自动作为 `KIMI_API_KEY` 与 `MOONSHOT_API_KEY` 注入 Kimi CLI（如果你已通过 `kimi` 命令登录订阅账号，也可留空）。
   - **Anthropic (Claude)**：填写 Claude API Key，保存后自动注入 `ANTHROPIC_API_KEY`（如已用 `claude` 浏览器 OAuth 登录可留空）。
   - **OpenAI (Codex)**：填写 OpenAI API Key，保存后自动注入 `OPENAI_API_KEY`（如已用 `codex` 登录 ChatGPT 订阅可留空）。
3. **点击「⚡ 测试连通」**：只请求 `/models` 校验密钥与网络，**消耗 0 Token**，会直接显示延迟毫秒数和可用模型列表。

> **密钥读取优先级**：`网页设置 (~/.aiteam/credentials.json)` > `系统环境变量 (DEEPSEEK_API_KEY 等)` > `CLI 本地配置文件 (~/.deepseek/config.*)`。所以如果你习惯在 `~/.zshrc` 里用 `export DEEPSEEK_API_KEY="sk-..."`，页面也会自动识别并显示「已配置 · 来自环境变量」。

---

#### 步骤 2：配置本地大模型 Ollama（`⚙ 设置 → 🔑 API / CLI / 本地模型 → 2. 本地大模型`）

如果你希望 **0 元免费写代码** 或 **完全离线私有部署**：

1. **安装并启动 Ollama**：
   ```bash
   # macOS（Linux 可执行 curl -fsSL https://ollama.com/install.sh | sh）
   brew install ollama
   ollama serve

   # 另开一个终端窗口，按本机内存拉取代码模型：
   ollama pull qwen2.5-coder:7b       # 8GB~16GB 内存推荐（约 5GB）
   ollama pull qwen2.5-coder:14b      # 16GB~24GB 内存推荐（约 9GB，稳且强）
   # ollama pull qwen3-coder:30b      # 32GB+ 内存推荐（约 18GB MoE）
   ```
2. **在设置里连接并微调参数**：
   - **服务地址 (URL)**：本机默认 `http://127.0.0.1:11434/v1`；如果 Ollama 跑在局域网另一台显卡机器上，直接填 `http://192.168.x.x:11434/v1`！
   - 点击 **「🔍 测试连接并刷新模型」**：成功后页面会列出已拉取的全部本地模型标签，**点一下标签即可设为默认本地模型**。
   - **常用参数建议**：
     - `num_ctx`（上下文窗口）：16GB 内存保持 `8192`；32GB+ 可调到 `16384` 或 `32768`。
     - `num_predict`（单次最大输出）：默认 `2048`（若让本地模型也负责 L1 写长蓝图，可调到 `4096`）。
     - `keep_alive`（显存常驻时间）：默认 `30m`，避免连续任务反复重新加载大模型。
     - `idle_timeout`（单步推理超时秒数）：默认 `300` 秒，老机器首次加载慢可调大到 `600`。
   - 点击 **「💾 保存本地模型配置」**（或者直接点 **「🚀 保存并切换 L3 为本地混合起步」**：首轮 0 元本地写，失败才自动升云端 DeepSeek）。

---

#### 步骤 3：CLI 工具安装检测与自定义路径（`⚙ 设置 → 🔑 API / CLI / 本地模型 → 3. CLI 工具`）

只需要安装你打算使用的 CLI（**如果走 DeepSeek 原生直连或纯 Ollama，这一步全跳过即可**）：

| CLI 工具 | 安装方式 | 登录 / 鉴权 |
| :--- | :--- | :--- |
| **`claude`** | `npm install -g @anthropic-ai/claude-code` | 终端跑 `claude` 登录，或在设置里填 Anthropic Key |
| **`codex`** | `npm install -g @openai/codex` | 终端跑 `codex` 登录，或在设置里填 OpenAI Key |
| **`kimi`** | `uv tool install kimi-cli`（或按 Kimi CLI 官方文档） | 终端跑 `kimi` 登录，或在设置里填 Kimi Key |
| **`agy`** | 安装 Antigravity 并开启 `agy` CLI | 完成 Antigravity 登录 |
| **`deepseek`** | **无需安装**（填上方 DeepSeek Key 即可原生直连） | 设置里填 DeepSeek API Key |
| **`ollama`** | `brew install ollama && ollama serve` | 无需 Key |

- **找不到已安装的 CLI？** 很多时候 CLI 装在 `/opt/homebrew/bin`、`~/.local/bin` 或 `nvm` 目录里，导致后台进程找不到。直接在该工具行的 **「自定义路径」** 里粘贴可执行文件绝对路径（可在终端用 `which claude` 查到），点 **「💾 保存自定义 CLI 路径」** 即可立刻变绿 **✅ 已就绪**！

---

#### 步骤 4：按角色分配模型与执行策略（`⚙ 设置 → 🤖 模型与策略`）

1. **快捷配队预设**：顶部提供 4 个一键配队按钮（`仅 DeepSeek 零 CLI` / `Claude + DeepSeek` / `纯本地 Ollama` / `旗舰混搭`），点完自动填充全部 7 个角色。
2. **自定义任意角色**：每个角色（`L1`、`L2`、`R`、`L3`、`L3 常规排错`、`L3 深度排错升级`、`独立终审`）都可以单独选 CLI 引擎、选预设模型或**手动输入任意自定义模型名**（留空则使用该 CLI 默认模型）。
3. **L3 执行模式**：
   - **`cloud`（全云端，默认）**：DeepSeek 起步 → 连败 3 次升级深度排错。
   - **`hybrid`（混合）**：首轮本地 Ollama 起步 → 失败立即切 DeepSeek → 连败 3 次升级深度排错。
   - **`local`（本地起步）**：本地 Ollama 跑前 2 轮 → 失败 2 次切 DeepSeek → 连败 3 次升级深度排错。
4. **🌍 设为所有新项目默认**：调好你最顺手的配队后，点一下底部的 **「🌍 设为所有新项目默认」**，以后每次初始化新项目都会自动套用这套配队，**不需要每个项目重新选一遍！**

---

#### 步骤 5：其他设置项速览

- **🎨 常规与外观**：深色 / 亮色主题、中 / 英文、**🛠 开发者模式**（关闭时为极简人话视角，开启后显示 Git 分支、单测命令与原始日志）、**🧠 强模型救急（L1 协助排错）**、**⚡ 熔断后自动带诊断续跑**。
- **🌐 真机巡检（Playwright）**：填入前端 URL（如 `http://127.0.0.1:5173`）、巡检路由列表（如 `/, /dashboard`）以及可选的前后端启动命令，即可在 L2 验收前 0-Token 自动抓真实白屏、控制台报错、接口报错与页面截图。
- **🚨 流程报错**：汇总本机所有项目的打回 / 熔断 / 报错记录，支持按项目筛选与一键清空。

---

### 五、使用流程（Web 控制台 & 命令行）

#### 方式 1：Web 可视化工作台（推荐）
```bash
# 方式 A：在 AI_team 目录直接启动，然后在页面左上角点项目选择器切换或新建项目
python3 web.py

# 方式 B：配合 alias 在目标项目目录直接启动
cd /path/to/your-project
aiteam ui
```
打开 `http://127.0.0.1:8765` 后按顶部 4 步推进：
1. **1. 项目蓝图 (L1)**：在右侧「L1 产品共创助手」输入你的想法，L1 会追问关键细节并生成人话产品导图 / 思维导图（同时后台维护完整工程规格 `.ai/SPEC.md`）。
2. **2. 任务看板 & 快修**：用右侧「L1 任务规划助手」拆解或增删改任务，点击 **「▶ 一键自动制作全部待办」**；日常改小 Bug 可直接用底部 **「⚡ Quick 轻量快修」**。
3. **3. 实时监控台**：查看实时执行流水线、分轮进展卡片、熔断诊断与一键修复。
4. **🚀 运行与交付中心**：任务跑完后点顶部 **「▶ 运行」**（或看板绿色完成横幅），一键安装依赖、启动项目体验效果、自动处理端口冲突，并一键同步启动教程到目标项目的 `README.md`。
5. **4. 成本账单 & 避坑铁律**：查看各模型真实 Token 消耗与预估费用，管理项目避坑铁律。

#### 方式 2：纯命令行使用
```bash
aiteam init                                  # 初始化 .ai/config.json（自动继承你的全局默认配队）
aiteam spec "我想做一个..."                   # L1 交互式多轮追问共创蓝图
aiteam spec --one-shot "详细产品需求"         # 跳过访谈，一步生成蓝图
aiteam spec --refine "增加导出 PDF 功能"      # 增量修订蓝图并保存版本快照
aiteam plan "第一阶段核心功能"                # L1 智能规划（自动锁定已完成任务）
aiteam plan --fresh "按最新蓝图从零拆解"       # 归档旧任务表并从零全新拆解
aiteam exec                                  # 启动自动研发闭环
aiteam exec --task T3                        # 仅执行指定任务
aiteam exec --branch                         # 自动切到独立功能分支执行，保护 main/master
aiteam exec --continue-on-block              # 某任务熔断时跳过下游，继续其他独立任务
aiteam exec --dry-run                        # 预览执行计划，不消耗 Token
aiteam quick "修复登录空密码无提示问题"        # 轻量快修（40 步 × 最多 4 轮，支持 --image 贴截图）
aiteam quick "修补 T5 报错" --for-task T5    # 关联任务快修，验收通过自动标记 T5 done
aiteam polish "做成精致 macOS 风格" --image shot.png  # 🎨 强模型看图 UI 体检与精修（不破坏逻辑与单测）
aiteam status                                # 查看任务进度
aiteam report                                # 查看各角色耗时、Token 与预计花费
aiteam logs --list / aiteam logs --task T2   # 查看按任务拆分的运行日志
aiteam github status                         # 查看 GitHub 关联、分支与未提交改动
```

---

### 六、配置文件参考（全局 vs 单项目）

AI Team 将配置清晰分为两层，**绝不会把你的个人密钥带进项目 Git 仓库**：

| 配置文件 | 存放位置 | 是否进 Git | 存放内容 |
| :--- | :--- | :--- | :--- |
| **本机全局配置** | `~/.aiteam/credentials.json`（权限 `0600`） | **否**（在用户家目录） | 各平台 API Key / Base URL、自定义 CLI 路径、全局 Ollama 参数、以及你点「设为所有新项目默认」保存的默认配队 |
| **单项目配置** | `<你的项目>/.ai/config.json` | **否**（已自动写入 `.git/info/exclude`） | 该项目当前使用的角色模型、门禁命令（`lint_cmd` / `verify_cmd`）、Playwright 巡检配置、GitHub 自动推送策略 |

如果你想手动微调某个项目的 `<你的项目>/.ai/config.json`，常用字段参考：

```json
{
  "l1_cmd": ["agy", "-p", "{prompt}"],
  "l2_cmd": ["kimi", "-p", "{prompt}"],
  "final_review_cmd": ["kimi", "-p", "{prompt}"],
  "r_cmd": ["deepseek", "--workspace", ".", "--no-global", "--read-only", "--quiet", "--max-steps", "{max_steps}", "--prompt", "{prompt}"],
  "l3_mode": "cloud",
  "l3_cmd": ["deepseek", "--workspace", ".", "--no-global", "--quiet", "--max-steps", "{max_steps}", "--prompt", "{prompt}"],
  "l3_retry_cmd": ["deepseek", "--workspace", ".", "--no-global", "--quiet", "--max-steps", "{max_steps}", "--prompt", "{prompt}"],
  "l3_local_cmd": ["deepseek", "--base-url", "http://127.0.0.1:11434/v1", "--api-key", "ollama", "--workspace", ".", "--no-global", "--quiet", "--max-steps", "{max_steps}", "--prompt", "{prompt}"],
  "l3_kimi_cmd": ["kimi", "-p", "{prompt}"],
  "role_models": {
    "l1": "",
    "l2": "",
    "final_review": "",
    "r": "deepseek-chat",
    "l3": "deepseek-chat",
    "l3_retry": "deepseek-chat",
    "l3_local": "qwen2.5-coder:14b",
    "l3_deepseek": "deepseek-chat",
    "l3_kimi": ""
  },
  "ollama_base_url": "",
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

1. **我没有 `agy` 或 `kimi`，只有 DeepSeek Key（或只有 Ollama / Claude），能用吗？**
   - **完全可以！** 打开 **`⚙ 设置 → 🔑 API / CLI / 本地模型`** 填好你的 Key（或启动 Ollama），再去 **`🤖 模型与策略`** 点对应的一键配队预设（如 **`🔑 仅 DeepSeek（零 CLI）`** / **`🛠 Claude + DeepSeek`** / **`🖥 纯本地 Ollama（0 元）`**），再点 **`🌍 设为所有新项目默认`** 即可。
2. **提示 `未找到命令 claude / kimi / agy`？**
   - 要么该 CLI 没安装，要么装在了非默认 PATH 目录。打开 **`⚙ 设置 → 🔑 API / CLI / 本地模型 → 3. CLI 工具`**，先点「🔄 重新检测」；如果终端 `which xxx` 能找到，直接把绝对路径填进对应行的「自定义路径」并保存即可；或者直接把该角色切到 DeepSeek / Ollama。
3. **报错 `目标目录不是 Git 仓库`？**
   - 开始制作任务前，AI Team 需要 Git 做白名单回滚与版本保护。可以直接在页面顶部点「初始化当前项目」或在目标目录执行 `git init && git add -A && git commit -m "init"`。（注意：配置 API Key、Ollama 和默认配队不受此限制，随时都能配！）
4. **项目做好了，怎么运行和验证效果？**
   - 直接点击右上角 **`▶ 运行`**（或任务全部完成后的绿色交付横幅）打开 **「🚀 运行与交付中心」**：一键装依赖、一键启动、端口被占时自动换端口重试、报错可一键送 Quick 修，并支持复制脱离 AI Team 独立运行的终端命令。
5. **拉取或修改了 `AI_team` 最新代码，Web 页面没生效？**
   - 控制台会自动检测 `run.py` / `web.py` 改动，右上角会亮起 **`🔄 后端已更新·点此重启`**，点一下即可原地热重启并刷新页面。

---

<a id="english"></a>
## English Documentation

**AI Team Studio** is a **zero-pip-dependency** (pure Python 3.9+ stdlib + standalone single-file Web UI) multi-role autonomous coding studio that attaches cleanly to any local Git repository (`.ai/` is automatically ignored via `.git/info/exclude`).

- **Zero-CLI Quickstart**: You do **not** need to install any external AI CLIs to get started! With just **1 DeepSeek API key** (or any OpenAI-compatible gateway) — or **local Ollama (100% free & offline)** — you can configure everything visually inside **⚙ Settings** and run the entire L1 → L3 → Gate → R → L2 → Delivery loop immediately.
- **Bring Your Own CLIs**: Optionally mix and match `claude`, `codex`, `kimi`, `agy`, `deepseek`, and `ollama` independently for every role.

### 1. Installation & Launch

**Requirements**: Python `3.9+`, Git `2.23+`. Optional: Node.js 18+ & Playwright (for live browser inspection), GitHub CLI `gh` (for one-click repo/PR creation).

```bash
git clone https://github.com/zhenkaifu/AI_team.git
cd AI_team

# Start Web Studio immediately (opens http://127.0.0.1:8765)
python3 web.py

# Recommended: add a global shell alias (replace with your actual path)
echo 'alias aiteam="python3 /path/to/AI_team/run.py"' >> ~/.zshrc
source ~/.zshrc
```

Optional extras:
```bash
# Optional: Playwright headless browser auto-inspection
npm install && npx playwright install chromium

# Optional: GitHub CLI for one-click repo & PR creation
brew install gh && gh auth login
```

### 2. Visual Configuration Guide (`⚙ Settings`)

Open `http://127.0.0.1:8765` and click **`⚙ Settings`** in the top-right bar. Everything can be configured in the UI (even before initializing a Git repository):

#### Tab 1 · `🔑 API / CLI / Local LLM`
1. **Cloud API Keys & Base URLs**:
   - Stored **strictly on your local machine** at `~/.aiteam/credentials.json` (`chmod 0600`), never inside any project directory or Git repository. HTTP responses always mask keys (`sk-a****9f2e`).
   - **DeepSeek / OpenAI-Compatible Direct API**: Enter your DeepSeek API key (or any OpenAI-compatible gateway Base URL + key) and click **⚡ Test** (0-token `/models` check). Works natively for **all roles** with **zero external CLI installation**.
   - **Kimi / Moonshot, Anthropic (Claude), OpenAI (Codex)**: Optional keys automatically injected into CLI subprocesses (`KIMI_API_KEY` / `MOONSHOT_API_KEY`, `ANTHROPIC_API_KEY`, `OPENAI_API_KEY`).
2. **Local LLM (Ollama · Free & Offline)**:
   - Run `brew install ollama && ollama serve && ollama pull qwen2.5-coder:14b`.
   - Configure server URL (default `http://127.0.0.1:11434/v1` or any LAN GPU host), click **🔍 Test & Refresh Models**, pick any detected local model, and tune `num_ctx`, `num_predict`, `keep_alive`, and `idle_timeout_s`.
3. **CLI Health Probe & Custom Binary Paths**:
   - Automatically checks `agy`, `kimi`, `deepseek`, `ollama`, `claude`, `codex`, `git`, and `gh`.
   - If a CLI is installed outside your default `PATH` (e.g., nvm or Homebrew), paste its absolute executable path into **Custom Path** and save.

#### Tab 2 · `🤖 Models & Policy`
- **4 One-Click Team Presets**:
  - **`🔑 DeepSeek Only (Zero-CLI)`** — Runs all roles via native DeepSeek HTTP API using just 1 API key.
  - **`🛠 Claude + DeepSeek`** — Claude Code CLI for L1/L2/final review + DeepSeek for L3/R.
  - **`🖥 Local Ollama Only (Free)`** — Runs all roles 100% locally & offline via Ollama.
  - **`👑 Flagship Mix (agy + Kimi + DeepSeek)`** — Default multi-model lineup.
- Customize any role's engine & model ID independently, pick L3 mode (`cloud` / `hybrid` / `local`), and click **`🌍 Save as Global Default`** so every future project inherits your setup automatically!

#### Other Settings & Run Center
- **`🎨 General & Look`**: Light/Dark theme, ZH/EN language, non-coder friendly vs. Developer Mode, L1 Rescue Assist toggle, and Auto-Resume after escalation.
- **`🌐 Live Inspect`**: Configure Playwright headless browser verification URL, routes, and startup commands.
- **`▶ Run` (Run & Delivery Center)**: One-click project launch, automatic alt-port retry on port conflicts, startup-crash Quick Fix handoff, standalone terminal commands, and automatic `README.md` run-section sync.

### 3. CLI Quick Reference

```bash
aiteam ui                                    # Launch Web Studio
aiteam -C ~/Projects/my-app ui               # Launch Web Studio on a specific project
aiteam init                                  # Initialize .ai/config.json (inherits your global defaults)
aiteam spec "Describe your product idea..."  # Interactive L1 blueprint co-creation
aiteam plan "Phase 1 scope"                  # Smart task planning (locks done tasks)
aiteam exec --branch                         # Run autonomous loop on an isolated feature branch
aiteam quick "Fix empty password validation" # Lean Quick Fix (40 steps × up to 4 rounds)
aiteam status && aiteam report               # Task status & real token/cost breakdown
```
