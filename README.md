# Codex-Flow 2.0

> **Gemini 深度架构规划与验收 + 本机热连接 Codex 并发执行** 的高性价比 Agent 协作工作流（Antigravity Skill + Native MCP Bridge + CLI Fallback）。

## 核心理念

将 **Gemini 的高阶架构规划 / 最终验收优势** 与 **本机 Codex 的充裕额度与常驻热引擎（`codex app-server`）** 深度结合：

- **Gemini 负责**：按需精准核查关键契约 → 产出零歧义施工蓝图 → 并行编排多路无冲突 Codex 线程 → 轻量 Git 差异与测试验收。
- **Codex 负责**：大范围只读扫库调研（`codex_research`）、多路并行编码与测试闭环（`codex_exec`）、实时纠偏与热续跑（`codex_followup`）、独立静态初审（`codex_review`）。
- **零冷启动 & 零日志污染**：通过常驻 MCP 服务 `codex-bridge` 复用单个 `codex app-server --stdio` 进程，详尽日志自动落盘至 `/tmp/codex-flow/`，主上下文仅接收结构化 JSON 摘要（[handoff-schema.json](./references/handoff-schema.json)）。

---

## 目录结构

```text
codex-flow/
├── SKILL.md                          # Agent Skill 主规范（工作流、铁律与性价比路由矩阵）
├── references/
│   ├── handoff-schema.json           # Codex 结构化交付 / NEED_DISCUSSION 熔断协议
│   └── plan-template.md              # 调研、施工蓝图、返工单标准模板
└── scripts/
    ├── codex_mcp_server.py           # 原生 MCP Server（codex-bridge，常驻热进程）
    └── run_codex.sh                  # 无 MCP 时的极速 CLI 兜底脚本（含 parallel 并发）
```

---

## 性价比模型与思考程度（`effort`）路由矩阵

综合 API 成本比例、上下文窗口与推理边际收益，按任务复杂度动态选择 `model` 与 `effort`：

| 任务场景 | 推荐模型 | 推荐 `effort` | 核心理由 |
| :--- | :--- | :--- | :--- |
| 极简机械小改（文案/配置/单行修补） | `gpt-6-luna` / `gpt-6.2-sol` | `low` | 几乎零思考开销，成本最低 |
| 广度扫库调研（`research`） | `gpt-6.2-sol` | `low` ~ `medium` | 500K 超大窗口 + 约 1/4 输入单价，多轮读仓最省额度 |
| 日常编码 / 单测适配 / 清晰蓝图常规施工 | `gpt-6.2-sol` | `medium` ~ `high` | 覆盖约 80% 常规研发任务，性价比最高 |
| 中等偏难、希望一次做对减少返工 | `gpt-6.3-astra` | `low` ~ `medium` | 旗舰直觉 + 低思考开销，避免弱模型反复返工 |
| 计划类 / 架构设计 / 复杂并发与状态机开发 | `gpt-6.3-astra` | `medium` ~ `high` | 质量与额度最佳平衡点 |
| 疑难排障 / 独立深度初审（`review`） | `gpt-6.3-astra` | `high` ~ `xhigh` | 仅极端长程攻坚时使用 `max` / `ultra` |

> 注：使用 `gpt-6.3-astra` 建议安装 `codex-cli >= 0.177.3`（例如 `npm install -g @openai/codex@latest`）。

---

## 快速安装与配置

### 1. 安装为本地 Skill

```bash
git clone https://github.com/liujianbin03/codex-flow.git ~/.agents/skills/codex-flow
chmod +x ~/.agents/skills/codex-flow/scripts/run_codex.sh
```

### 2. 注册 `codex-bridge` MCP Server（推荐）

在 MCP 配置文件（例如 `~/.gemini/config/mcp_config.json`）中添加：

```json
{
  "mcpServers": {
    "codex-bridge": {
      "command": "python3",
      "args": ["-u", "/ABS/PATH/TO/.agents/skills/codex-flow/scripts/codex_mcp_server.py"],
      "env": {
        "PYTHONUNBUFFERED": "1"
      }
    }
  }
}
```

提供的 MCP 工具：
- `codex_research(workdir, prompt, model?, effort?)` — 只读广度调研
- `codex_exec(workdir, plan, model?, effort?, structured_output?, wait_seconds?)` — 照图闭环施工（`wait_seconds=0` 支持多路异步并发）
- `codex_followup(thread_id, action, message?)` — 支持 `wait` / `steer`（运行中实时纠偏）/ `resume`（毫秒级热续跑）/ `interrupt`
- `codex_review(workdir, target_type?)` — 原生 `review/start` 独立初审
- `codex_inspect(thread_id?, include_quota?)` — 实时查看运行中命令与 Codex 额度

### 3. CLI 兜底用法（`run_codex.sh`）

```bash
# 只读调研
~/.agents/skills/codex-flow/scripts/run_codex.sh research /path/to/repo prompt.md out.md run.log gpt-6.2-sol

# 结构化闭环执行
CODEX_EFFORT=high CODEX_STRUCTURED=1 \
  ~/.agents/skills/codex-flow/scripts/run_codex.sh exec /path/to/repo plan.md handoff.json exec.log gpt-6.3-astra

# 独立代码初审
~/.agents/skills/codex-flow/scripts/run_codex.sh review /path/to/repo review.md review.log "" gpt-6.3-astra
```
