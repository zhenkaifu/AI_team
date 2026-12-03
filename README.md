# AI Team 工作流

L1 决策 (`agy`) → L2 拆解/审查 (`kimi` 或自定义 CLI) → L3 执行 (`deepseek`) 的多项目闭环工具，带分层共享记忆与省 Token 优化。

## 快速在任意项目使用

推荐在 `~/.zshrc` 配置别名：

```bash
alias aiteam="python3 /Users/fuzhenkai/Desktop/AI_team/run.py"
```

进入任意 Git 项目目录后即可直接使用（无需把 `run.py` 复制进项目，且 `.ai/` 会自动写入 `.git/info/exclude`，不污染项目 Git 提交）：

```bash
aiteam init                         # 初始化 .ai/config.json 并自动探测技术栈与测试命令
aiteam spec "实现用户 JWT 登录模块"   # L1 生成精简规格书 .ai/SPEC.md
aiteam plan "先完成 token 工具与中间件" # L2 拆解带依赖与上下文提示的 .ai/tasks.json
aiteam exec                         # L3+L2 闭环执行、校验、审查并提交
aiteam exec --dry-run               # 仅预览待执行任务
aiteam exec --no-review             # 跳过 L2 Diff 审查以进一步省 Token
aiteam status                       # 查看任务进度
aiteam memory                       # 查看项目共享记忆 .ai/memory.md
aiteam memory --compact             # 记忆过长时调用 L2 压缩
```

也可以从任意位置通过 `-C /path/to/project` 指定目标仓库：

```bash
aiteam -C ~/Projects/my-app status
```

## 自定义模型/CLI 后端

编辑目标项目下的 `.ai/config.json`，可按项目替换 `l1_cmd` / `l2_cmd` / `l3_cmd`、关闭或开启 `auto_escalate_to_l2`（L3 连续两次同错自动升级 L2 修一次），以及配置 `lint_cmd`（0 Token 前置门禁）。
