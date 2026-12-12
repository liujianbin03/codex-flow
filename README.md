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
│   ├── model-routing.md             # 评测口径、价格、分级和维护方式
│   ├── aa-codex.csv                 # Codex 编程指数及每题均价
│   ├── modeldial.csv                # 备用编程榜单及整套费用
│   ├── handoff-schema.json           # Codex 结构化交付 / NEED_DISCUSSION 熔断协议
│   └── plan-template.md              # 调研、施工蓝图、返工单标准模板
└── scripts/
    ├── model_router.py              # MCP 与 CLI 共用的执行选型器
    ├── import_modeldial.py          # 转换公开 JSON 快照
    ├── codex_mcp_server.py           # 原生 MCP Server（codex-bridge，常驻热进程）
    └── run_codex.sh                  # 无 MCP 时的极速 CLI 兜底脚本（含 parallel 并发）
```

---

## 执行时如何选择 GPT

Gemini 4 Neon High 负责规划与验收。写完方案后按每个执行单元还需多少判断来传 `task_class`。复杂任务统一用 **GPT-6.3 Astra medium**，旧参数 `hard` 也沿用此策略。仅用户明确指定时才使用 Astra high 或更高档。

| task_class | 场景 | 模型及档位 | 编程指数 | 美元/题 |
| --- | --- | --- | ---: | ---: |
| `simple` | 定向查找、机械修改 | GPT-6.2 Sol low | 37.16 | 0.3253 |
| `guided` | 完整蓝图执行、已定位的修复 | GPT-6.3 Astra low | 34.36 | 0.5203 |
| `standard`（默认） | 常规自主开发、广度调研 | GPT-6.2 Sol medium | 45.35 | 0.5718 |
| `multi_step` | 多轮局部试验 | GPT-6.2 Sol high | 47.46 | 0.7638 |
| `complex` | 跨模块推理、疑难排障、独立初审 | GPT-6.3 Astra medium | 49.96 | 1.0543 |

进入 `guided` 前，Gemini 要确认目标位置、接口和步骤、边界行为、验证标准均已明确，且没有高风险问题待定。执行器根据显式分类选型，不从计划字数或关键词推断。尚需自行排查时用 `complex`，返工时可在同一线程重选。

数据来自 2026-12-13 核对的 [Artificial Analysis 编程指数 v2.1](https://artificialanalysis.ai/agents/coding-agents/codex)。表中展示本机可用时的结果。平均每题费用仅供比较。另用 [ModelDial](https://modeldial.com/leaderboard/coding) 核对蓝图执行候选并补充缺测记录。两套评测均未直接验证 Gemini 与 Codex 的组合。参见[数据、回退及验证方法](./references/model-routing.md)。

在仓库根目录可直接预览，不启动模型推理。修改 MCP 脚本后需重新加载 `codex-bridge` 进程。

```bash
scripts/run_codex.sh route guided
scripts/run_codex.sh route complex
python3 -m unittest discover -s tests
```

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
- `codex_research(workdir, prompt, task_class?, model?, effort?)` — 只读广度调研
- `codex_route(task_class?, model?, effort?)` — 预览选型
- `codex_exec(workdir, plan, task_class?, model?, effort?, structured_output?, wait_seconds?)` — 照图闭环施工（`wait_seconds=0` 支持多路异步并发）
- `codex_followup(thread_id, action, message?, task_class?, model?, effort?)` — 支持 `wait` / `steer`（运行中实时纠偏）/ `resume`（毫秒级热续跑）/ `interrupt`
- `codex_review(workdir, target_type?, task_class?, model?, effort?)` — 原生 `review/start` 独立初审
- `codex_inspect(thread_id?, include_quota?)` — 实时查看运行中命令与 Codex 额度

### 3. CLI 兜底用法（`run_codex.sh`）

```bash
# 只读调研
~/.agents/skills/codex-flow/scripts/run_codex.sh research /path/to/repo prompt.md out.md run.log gpt-6.2-sol

# 五项检查通过的完整蓝图
CODEX_TASK_CLASS=guided CODEX_STRUCTURED=1 \
  ~/.agents/skills/codex-flow/scripts/run_codex.sh exec /path/to/repo plan.md handoff.json exec.log

# 返工需要重新定位根因，沿用线程并切换到复杂任务配置
CODEX_RESUME_CLASS=complex CODEX_STRUCTURED=1 \
  ~/.agents/skills/codex-flow/scripts/run_codex.sh resume /path/to/repo "$THREAD_ID" fix.md result.json fix.log

# 独立代码初审
~/.agents/skills/codex-flow/scripts/run_codex.sh review /path/to/repo review.md review.log
```
