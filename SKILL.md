---
name: codex-flow
description: >-
  Orchestrate software changes using Gemini for high-precision architectural planning
  and final acceptance review, while delegating codebase reconnaissance, code edits,
  test/build loops, and first-pass review to local Codex via the warm `codex-bridge`
  MCP server (with `run_codex.sh` CLI fallback). Use whenever the user asks to design
  a plan with Gemini and execute it via Codex, wants to conserve Gemini quota while
  utilizing abundant Codex quota, or triggers "codex-flow" / "你出方案 codex 来做" / "用 codex 执行".
---

# Codex-Flow 2.0: Gemini 深度方案 + Codex 热连接执行 + Gemini 精准验收

将 **Gemini 的高阶架构设计/验收优势** 与 **本机 Codex 的充裕额度与长驻热引擎（`codex app-server`）** 深度结合：Gemini 产出零歧义施工蓝图并做最终把关，Codex 承担所有高 token 消耗的扫库调研、编码、调试、跑测和初审工作。

---

## 核心铁律

1. **方案质量至上（绝不敷衍规划）**：
   - 使用 Gemini 的核心价值在于方案质量。给 Codex 的方案必须达到**零歧义施工蓝图**级别（精确到文件、接口签名、数据结构、核心逻辑步骤、边界条件、不变量、禁区与测试清单）。
   - 在写方案前，若调研报告对核心契约有任何不清之处，Gemini **必须**用 `read_file` 精准抽查 1~3 个关键源文件核实细节——宁可花少量 token 把设计钉死，也不要基于猜测写方案。
2. **严控 Gemini 额度与回合开销**：
   - **禁止 Gemini 广度扫库**：大范围文件搜索、调用链梳理一律交给 `codex_research`（或 `run_codex.sh research`）。
   - **禁止文件乒乓与日志灌上下文**：优先直调 `codex-bridge` MCP 工具直接传参并接收精简 JSON 摘要（底层过程日志自动落盘到 `/tmp/codex-flow/`，严禁读入上下文）。
   - **禁止多路 Gemini 子 Agent**：并发加速一律通过**并行派发多路 Codex 线程**实现，不在验收或调研阶段拉起多个 Gemini 子 Agent。
   - **职责边界**：Gemini 只做规划、精准抽查和验收，**不直接编辑业务代码**（除非用户明确要求由 Gemini 直接修改）。
3. **按任务复杂度与额度性价比动态路由模型（`model`）与思考程度（`effort`）**：
   - **经济学依据**（参考 Artificial Analysis 与公开定价）：`gpt-6.3-astra` 输入/输出单价约为 `gpt-6.2-sol` 的 **4 倍**（\$8/\$40 vs \$2/\$10 per 1M），且思考 token 按高价输出计费；同时 `gpt-6.2-sol` 拥有 **500K 上下文**（高于 Astra 的 272K），极适合多轮读文件扫库。`gpt-6.3-astra` 在 `low/medium` 下思考开销虽小，但多轮 Agent 循环的输入上下文成本仍是 `6.2-sol` 的 4 倍，因此应按以下矩阵择优派发：
     - **极简机械小改**（文案/样式/配置/单行修复）：`gpt-6-luna` 或 `gpt-6.2-sol` + `effort="low"`
     - **广度扫库调研（`research`）**：`gpt-6.2-sol` + `effort="low" | "medium"`（500K 大窗口 + 1/4 输入成本最省额度）
     - **日常编码 / 单测适配 / 明确蓝图常规施工**：`gpt-6.2-sol` + `effort="medium" | "high"`（覆盖大多数常规开发，性价比最高）
     - **中等偏难且要求一次做对（减少返工）**：`gpt-6.3-astra` + `effort="low" | "medium"`（旗舰直觉 + 低思考开销，避免弱模型多轮返工反而更费额度）
     - **计划类 / 架构设计 / 复杂多文件并发与状态机开发**：`gpt-6.3-astra` + `effort="medium" | "high"`（黄金甜点区，避免常规任务无脑上 `xhigh/ultra`）
     - **疑难 Bug 排障 / 独立深度初审（`review`）**：`gpt-6.3-astra` + `effort="high" | "xhigh"`（仅极端长程攻坚才考虑 `max`/`ultra`）
   - 注：`gpt-6.3-astra` 需 `codex-cli >= 0.177.3`（推荐安装至 NVM Node 24 全局路径 `~/.nvm/versions/node/<version>/bin/codex`，`codex_mcp_server.py` 重启后自动优先加载）。
4. **保留客户端联通**：所有会话默认持久化到 `~/.codex`（非 `--ephemeral`），返回的 `thread_id` 与 Codex 桌面端实时互通。

---

## 联通通道选择（MCP 优先 + 极速 CLI 兜底）

### 首选通道：`codex-bridge` 原生 MCP 工具（常驻热进程、零冷启动、支持实时纠偏）
当 `<mcp_servers>` 中已挂载 `codex-bridge` 时（配置于 `~/.gemini/config/mcp_config.json`，实现于 [codex_mcp_server.py](./scripts/codex_mcp_server.py)；在 Antigravity 中通常以 **Lazy MCP** 挂载，直接通过 `call_mcp_tool(ServerName="codex-bridge", ToolName="<工具名>", Arguments={...})` 调用，首次可按需读 `<appDataDir>/mcp/codex-bridge/<工具名>.json` 或直接按下方签名传参），**一律优先使用 MCP 工具**，省去读写临时文件的胶水回合：
- **`codex_research(workdir, prompt, effort="medium")`**：只读广度调研，一步返回报告与 `thread_id`。
- **`codex_exec(workdir, plan, effort="high", structured_output=true)`**：执行蓝图（`plan` 可直接传文本，或传 `@/abs/path/to/plan.md` 引用已落盘给用户审阅的方案文件），直接按 [handoff-schema.json](./references/handoff-schema.json) 返回结构化交付 JSON。
  - **多模块并行**：前后端或独立包无文件冲突时，可在同一回合并行发起多个 `codex_exec`（或设 `wait_seconds=0` 异步启动，再用 `codex_followup(action="wait")` 汇合）。
- **`codex_followup(thread_id, action, message?)`**：
  - `action="resume"`：向已完成线程发送架构裁决或返工单（毫秒级热续跑）；
  - `action="steer"`：任务仍在 `inProgress` 时，**不中断上下文实时注入纠偏指令**；
  - `action="wait"` / `action="interrupt"`：继续等待异步任务或立即急停失控任务。
- **`codex_review(workdir, target_type="uncommitted")`**：调用原生 `review/start` 做静态初审。
- **`codex_inspect(thread_id?, include_quota?)`**：实时偷看运行中任务的当前命令/部分输出，或查看 Codex 实时额度。

### 兜底通道：极速版 [run_codex.sh](./scripts/run_codex.sh)
若当前会话尚未加载 `codex-bridge` MCP（例如刚写入配置尚未新开会话），无缝回退到 CLI 脚本（已内置 `~/.codex/codex-flow.config.toml` 极速 Profile、自动分级推理、`CODEX_STRUCTURED=1` 与 `parallel` 批量并发）：
```bash
# 只读调研 (默认 effort=medium)
~/.agents/skills/codex-flow/scripts/run_codex.sh research "$WORKDIR" "$RUN_DIR/research_prompt.md" "$RUN_DIR/context.md" "$RUN_DIR/research.log"

# 结构化闭环执行 (默认 effort=high)
CODEX_STRUCTURED=1 ~/.agents/skills/codex-flow/scripts/run_codex.sh exec "$WORKDIR" "$RUN_DIR/plan.md" "$RUN_DIR/handoff.json" "$RUN_DIR/exec.log"

# 续跑返工 / 裁决 (默认 effort=high)
CODEX_STRUCTURED=1 ~/.agents/skills/codex-flow/scripts/run_codex.sh resume "$WORKDIR" "$THREAD_ID" "$RUN_DIR/rework_1.md" "$RUN_DIR/handoff_1.json" "$RUN_DIR/rework_1.log"

# 独立初审 (默认 effort=xhigh)
~/.agents/skills/codex-flow/scripts/run_codex.sh review "$WORKDIR" "$RUN_DIR/codex_review.md" "$RUN_DIR/review.log"

# 多任务并发 (jobs.txt 每行一条子命令参数，如: exec /repo /tmp/fe.md /tmp/fe.out /tmp/fe.log)
~/.agents/skills/codex-flow/scripts/run_codex.sh parallel "$RUN_DIR/jobs.txt"
```

---

## 工作流（4 阶段）

### Phase 0: 复杂度分级
1. 确认目标仓库路径 `WORKDIR`。
2. 判断任务规模：
   - **标准模式（默认）**：涉及多文件、架构调整、新功能、复杂重构或定位不明的 bug → 完整执行 Phase 1 → 2 → 3 → 4。
   - **轻量模式**：单文件或 1~2 处明确小改动、补单测、清晰的小 bug → 跳过 Phase 1，Gemini 直接 `read_file` 读 1~2 个目标文件出精炼蓝图，进入 Phase 2 → 3 → 4。

### Phase 1: Codex 只读调研（广度扫库）
1. 参照 [plan-template.md](./references/plan-template.md) 第 1 节组织调研问题，直接调用 `codex_research(workdir=WORKDIR, prompt=..., effort="medium")`（CLI 兜底则跑 `run_codex.sh research`）。
2. 阅读返回的精简技术上下文。如关键函数签名/类型契约仍有模糊点，针对性 `read_file` 抽查 1~3 个核心文件钉死细节。

### Phase 2: Gemini 深度出方案（核心价值区）
1. 严格参照 [plan-template.md](./references/plan-template.md) 第 2 节撰写施工蓝图，必须覆盖：
   - **目标与非目标（Scope 边界）**
   - **架构与关键设计决策（含权衡与数据流）**
   - **逐文件改动蓝图（精确路径、接口/函数签名、字段类型、实现步骤、关键伪代码）**
   - **边界条件、错误处理与不可破坏的不变量**
   - **禁止事项与中途熔断条件（遇到前提冲突立刻以 `NEED_DISCUSSION` 停手上报）**
   - **验证命令与测试用例清单（要求 Codex 自测全绿）**
2. **确认闸门**：
   - **默认**：将蓝图写入 `/tmp/codex-flow/<timestamp>-<slug>/plan.md`（或会话 artifact），向用户展示核心设计要点与文件链接，确认后再进入 Phase 3。
   - **跳过确认**：若用户已明确指令“直接执行 / 不用确认方案 / 全自动跑完”，直接调用 `codex_exec` 进入 Phase 3（甚至无需先落盘 `plan.md`）。

### Phase 3: Codex 闭环执行、中途熔断与初审
1. 调用 `codex_exec(workdir=WORKDIR, plan="@/tmp/.../plan.md" 或蓝图文本, effort="high", structured_output=true)`（若任务可拆分为无文件交集的前后端/多子包，可并行发起多个 `codex_exec`）。
   - 若长任务中途返回 `turn_status="inProgress"`，先用 `codex_inspect(thread_id)` 检查当前命令与输出：正常推进则 `codex_followup(thread_id, action="wait")`；若跑偏则直接 `codex_followup(thread_id, action="steer", message="...")` 实时纠偏。
2. **中途熔断分支（`handoff_status == "NEED_DISCUSSION"`）**：
   - 收到 `NEED_DISCUSSION` 后**跳过验收**，读取 `handoff.discussion` 中的冲突依据与备选方案，必要时 `read_file` 核实 1~2 个冲突文件：
     - **纯技术细节冲突**：Gemini 直接裁决修订点，调用 `codex_followup(thread_id, action="resume", message=...)` 继续执行。
     - **涉及产品取舍/范围扩张/破坏性变更**：将冲突事实 + Gemini 推荐方案呈现给**用户**拍板后再 `resume`。
   - 同一任务中途讨论续跑上限默认为 **2 轮**。
3. **可选 Codex 独立初审（推荐用于改动 > 3 文件或核心逻辑变更，仅在 `DONE` 时执行）**：
   - 调用 `codex_review(workdir=WORKDIR, target_type="uncommitted")`。若初审抓出明显 bug 或遗漏，直接 `codex_followup(thread_id, action="resume", message=...)` 让原执行线程先行修复，再进入 Phase 4。

### Phase 4: Gemini 轻量精准验收 & 返工闭环
1. 查看结构化 `handoff` 报告（及 `codex_review` 结论）。
2. 在 `$WORKDIR` 执行轻量 Git 检查（严禁把 lockfile、dist、自动生成文件读入上下文）：
   ```bash
   git -C "$WORKDIR" status --short
   git -C "$WORKDIR" diff --stat
   git -C "$WORKDIR" diff -- . ':(exclude)*lock*' ':(exclude)*.snap' ':(exclude)dist/*' ':(exclude)build/*'
   ```
3. 对照蓝图逐项核验：**方案一致性**、**正确性与边界**、**范围控制**、**测试覆盖与真实性**。
4. **验收结论与返工**：
   - **通过**：向用户给出精简交付总结（核心改动、验证结果、文件路径、Codex `thread_id`）。
   - **不通过**：按 [plan-template.md](./references/plan-template.md) 第 4 节列出精准返工清单，直接调用 `codex_followup(thread_id, action="resume", message=...)`（热续跑无冷启动）修复后复验。自动打回上限默认为 **2 轮**，超限则汇报用户介入。
