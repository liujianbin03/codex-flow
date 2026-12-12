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
3. **按 Gemini 规划后还留给 Codex 的判断量选型**。在 agy 可选时优先用 Gemini 4 Neon High 做方案和验收。Phase 2 结束后逐个执行单元选择 `task_class`，按以下顺序判断，默认不传 `model`、`effort`。用户明确指定的参数优先。
   - **`complex` → GPT-6.3 Astra medium**。需要跨模块推理、定位未知根因、处理并发或数据一致性等风险时直接用此档。复杂任务不自动升 high，旧值 `hard` 同样按 `complex` 处理。
   - **`simple` → GPT-6.2 Sol low**。仅改文案、配置、机械替换或定位已知符号。
   - **`guided` → GPT-6.3 Astra low**。下列五项均已确认才用。① 目标文件及符号明确。② 接口、数据和实现步骤已定。③ 边界及异常行为已定。④ 有可执行测试或可核验的验收标准。⑤ 没有待解决的高风险判断。适用于完整蓝图、给定样式和组件的 UI 实现、已定位的返工。计划篇幅和文件数不能替代这五项判断。
   - **`standard` → GPT-6.2 Sol medium**。常规开发仍有局部实现选择，信息不足时也用此档。**`multi_step` → GPT-6.2 Sol high** 适合需多轮局部试验但不涉及跨模块风险的工作。
   - 返回的 `route` 说明实际请求的模型、档位和依据。出现 `astra_medium_unavailable`、`below_target` 或 `catalog_unavailable` 时说明限制并复核结果。需要预览才调用 `codex_route`。详见[选型规则](./references/model-routing.md)。
4. **保留客户端联通**：所有会话默认持久化到 `~/.codex`（非 `--ephemeral`），返回的 `thread_id` 与 Codex 桌面端实时互通。

---

## 联通通道选择（MCP 优先 + 极速 CLI 兜底）

### 首选通道：`codex-bridge` 原生 MCP 工具（常驻热进程、零冷启动、支持实时纠偏）
当 `<mcp_servers>` 中已挂载 `codex-bridge` 时（配置于 `~/.gemini/config/mcp_config.json`，实现于 [codex_mcp_server.py](./scripts/codex_mcp_server.py)；在 Antigravity 中通常以 **Lazy MCP** 挂载，直接通过 `call_mcp_tool(ServerName="codex-bridge", ToolName="<工具名>", Arguments={...})` 调用，首次可按需读 `<appDataDir>/mcp/codex-bridge/<工具名>.json` 或直接按下方签名传参），**一律优先使用 MCP 工具**，省去读写临时文件的胶水回合：
- **`codex_research(workdir, prompt, task_class="standard")`**：只读广度调研，一步返回报告与 `thread_id`。
- **`codex_route(task_class="standard", model?, effort?)`** 预览选型与依据，不开线程。
- **`codex_exec(workdir, plan, task_class="standard", structured_output=true)`**：执行蓝图（`plan` 可直接传文本，或传 `@/abs/path/to/plan.md` 引用已落盘给用户审阅的方案文件），直接按 [handoff-schema.json](./references/handoff-schema.json) 返回结构化交付 JSON。
  - **多模块并行**：前后端或独立包无文件冲突时，可在同一回合并行发起多个 `codex_exec`（或设 `wait_seconds=0` 异步启动，再用 `codex_followup(action="wait")` 汇合）。
- **`codex_followup(thread_id, action, message?, task_class?)`**：
  - `action="resume"`：对已完成线程发送架构裁决或返工单。仅续跑时省略 `task_class`，已定位且五项明确时传 `guided`，需要重新诊断、反复失败或有风险时传 `complex`。
  - `action="steer"`：任务仍在 `inProgress` 时，**不中断上下文实时注入纠偏指令**；
  - `action="wait"` / `action="interrupt"`：继续等待异步任务或立即急停失控任务。
- **`codex_review(workdir, target_type="uncommitted", task_class="complex")`**：调用原生 `review/start` 做静态初审。
- **`codex_inspect(thread_id?, include_quota?)`**：实时偷看运行中任务的当前命令/部分输出，或查看 Codex 实时额度。

### 兜底通道：极速版 [run_codex.sh](./scripts/run_codex.sh)
若当前会话尚未加载 `codex-bridge` MCP（例如刚写入配置尚未新开会话），无缝回退到 CLI 脚本（已内置 `~/.codex/codex-flow.config.toml` 极速 Profile、自动分级推理、`CODEX_STRUCTURED=1` 与 `parallel` 批量并发）：
```bash
# 只读调研，定向查找用 simple，广度分析用 standard
~/.agents/skills/codex-flow/scripts/run_codex.sh research "$WORKDIR" "$RUN_DIR/research_prompt.md" "$RUN_DIR/context.md" "$RUN_DIR/research.log"

# 结构化闭环执行，按上面的条件设置 TASK_CLASS
CODEX_TASK_CLASS="$TASK_CLASS" CODEX_STRUCTURED=1 ~/.agents/skills/codex-flow/scripts/run_codex.sh exec "$WORKDIR" "$RUN_DIR/plan.md" "$RUN_DIR/handoff.json" "$RUN_DIR/exec.log"

# 返工需要重新诊断时设置 CODEX_RESUME_CLASS=complex，明确修复用 guided，原样继续则省略
CODEX_STRUCTURED=1 ~/.agents/skills/codex-flow/scripts/run_codex.sh resume "$WORKDIR" "$THREAD_ID" "$RUN_DIR/rework_1.md" "$RUN_DIR/handoff_1.json" "$RUN_DIR/rework_1.log"

# 独立初审，默认 Astra medium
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
1. 参照 [plan-template.md](./references/plan-template.md) 第 1 节组织调研问题，直接调用 `codex_research(workdir=WORKDIR, prompt=..., task_class="standard")`。仅查找文件或追踪已知调用链可用 `simple`（CLI 用 `CODEX_TASK_CLASS`）。
2. 阅读返回的精简技术上下文。如关键函数签名/类型契约仍有模糊点，针对性 `read_file` 抽查 1~3 个核心文件钉死细节。

### Phase 2: Gemini 深度出方案（核心价值区）
1. 严格参照 [plan-template.md](./references/plan-template.md) 第 2 节撰写施工蓝图，必须覆盖：
   - **目标与非目标（Scope 边界）**
   - **架构与关键设计决策（含权衡与数据流）**
   - **逐文件改动蓝图（精确路径、接口/函数签名、字段类型、实现步骤、关键伪代码）**
   - **边界条件、错误处理与不可破坏的不变量**
   - **禁止事项与中途熔断条件（遇到前提冲突立刻以 `NEED_DISCUSSION` 停手上报）**
   - **验证命令与测试用例清单（要求 Codex 自测全绿）**
2. 为每个可独立交付的单元标注 `task_class` 和一行依据。除纯机械修改外，若蓝图完整且满足五项检查，派发时明确传 `guided`。
3. **确认闸门**：
   - **默认**：将蓝图写入 `/tmp/codex-flow/<timestamp>-<slug>/plan.md`（或会话 artifact），向用户展示核心设计要点与文件链接，确认后再进入 Phase 3。
   - **跳过确认**：若用户已明确指令“直接执行 / 不用确认方案 / 全自动跑完”，直接调用 `codex_exec` 进入 Phase 3（甚至无需先落盘 `plan.md`）。

### Phase 3: Codex 闭环执行、中途熔断与初审
1. 调用 `codex_exec(workdir=WORKDIR, plan="@/tmp/.../plan.md" 或蓝图文本, task_class=该执行单元的分类, structured_output=true)`（若任务可拆分为无文件交集的前后端/多子包，可并行发起多个 `codex_exec`）。
   - 若长任务中途返回 `turn_status="inProgress"`，先用 `codex_inspect(thread_id)` 检查当前命令与输出：正常推进则 `codex_followup(thread_id, action="wait")`；若跑偏则直接 `codex_followup(thread_id, action="steer", message="...")` 实时纠偏。
2. **中途熔断分支（`handoff_status == "NEED_DISCUSSION"`）**：
   - 收到 `NEED_DISCUSSION` 后**跳过验收**，读取 `handoff.discussion` 中的冲突依据与备选方案，必要时 `read_file` 核实 1~2 个冲突文件：
     - **纯技术细节冲突**：Gemini 直接裁决修订点，调用 `codex_followup(thread_id, action="resume", message=..., task_class=按返工原因重新判断的分类)` 继续执行。
     - **涉及产品取舍/范围扩张/破坏性变更**：将冲突事实 + Gemini 推荐方案呈现给**用户**拍板后再 `resume`。
   - 同一任务中途讨论续跑上限默认为 **2 轮**。
3. **可选 Codex 独立初审（推荐用于改动 > 3 文件或核心逻辑变更，仅在 `DONE` 时执行）**：
   - 调用 `codex_review(workdir=WORKDIR, target_type="uncommitted")`。若初审抓出明显 bug 或遗漏，直接 `codex_followup(thread_id, action="resume", message=..., task_class=按返工原因重新判断的分类)` 让原执行线程先行修复，再进入 Phase 4。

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
   - 按执行单元记录首次验收是否通过、实际返工次数和从派发到最终验收的耗时。用量来自客户端，缺失时留空，评测均价不能当作账单。
   - **通过**：向用户给出精简交付总结（核心改动、验证结果、文件路径、Codex `thread_id`）。
   - **不通过**：按 [plan-template.md](./references/plan-template.md) 第 4 节列出精准返工清单，直接调用 `codex_followup(thread_id, action="resume", message=..., task_class=按返工原因重新判断的分类)`（热续跑无冷启动）修复后复验。自动打回上限默认为 **2 轮**，超限则汇报用户介入。
