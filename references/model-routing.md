# GPT 执行选型

数据核对日为 2026-12-13。执行器读取本地评测表及 Codex 模型目录，任务正文不会发给评测站点。Gemini 在写完蓝图或裁决返工后，为每个执行单元明确传入分类。未指定时普通执行使用 `standard`。

## Gemini 如何分配任务

1. **先识别复杂判断**。跨模块耦合、并发时序、状态一致性、权限与迁移风险、难定位的故障或同一问题反复失败，统一使用 `complex`。兼容旧值 `hard`。除用户手动指定外，固定请求 GPT-6.3 Astra medium，不自动升级 high 或 xhigh。
2. **机械修改**。改文案、配置、已知位置的批量替换用 `simple`。
3. **完整蓝图**。目标文件和符号、接口和步骤、边界及异常、可核验的验收标准都已明确，且没有高风险决策待定时传 `guided`。例如拆好的组件样式或已给出修法和回归用例的返工。只提供截图且还需推断交互、兼容旧行为时，按实际复杂度选型。
4. **仍需局部判断**。普通新功能和补测试用 `standard`。需要多轮局部实验但无跨模块风险时用 `multi_step`。

例如同一功能涉及页面和后端并发控制，页面按既定样式实现可派 `guided`，并发控制单独派 `complex`。两个任务必须满足原有并行条件。不要为了使用低档而拆散必须一起验证的变更。

## 数据如何影响选择

| task_class | 首选策略 | 主榜门槛 | 备用榜门槛 |
| --- | --- | ---: | ---: |
| simple | 达标后优先低价 | 34 | 19 |
| guided | Astra low 需要双榜支持 | 34 | 60 |
| standard | 达标后优先低价 | 45 | 50 |
| multi_step | 达标后优先低价 | 47 | 55 |
| complex / hard | 固定 Astra medium | 不适用 | 不适用 |

- `guided` 是针对本工作流的策略。优先项需在两套评测中分别达到表内门槛，返回 `guided_execution` 及两项独立分数。缺测、未达标或模型不可用时按 `standard` 策略选择。[OpenAI 选型建议](https://developers.openai.com/api/docs/guides/model-selection) 将 Astra low 用于要求清晰、需遵循已有风格的任务。双模型协作的实际效果还需用项目数据验证。
- `complex` 的评分只作参考。目录中缺少此组合时选型返回 `astra_medium_unavailable`，目录不可读时返回 `catalog_unavailable`。两种情况下仍显式请求 GPT-6.3 Astra medium，由 Codex 校验可用性。若客户端拒绝，报告原因，不自动切换模型或提高档位。
- 普通选型采用[路由器中的可调门槛](../scripts/model_router.py)。先选主榜达标且费用最低的组合，同价取高分。若主榜无达标结果，仅在主榜缺测的候选中按备用榜自己的分数和费用选。均未达标则优先取主榜最高分，主榜为空再取备用榜最高分，同分取低价并返回 `below_target`。自动选型不使用 xhigh、max、ultra、persistent，Astra 最高自动用 medium。

## 调用、返工与验收

- `codex_route(task_class="guided")` 或 `scripts/run_codex.sh route guided` 只预览，不启动推理。实际派发重新核对目录。MCP 返回 `route`，CLI 输出 `ROUTE`。调研用 `simple` 或 `standard`，CLI 通过 `CODEX_TASK_CLASS` 传参。独立初审默认新建只读线程并在创建时设置模型及档位。若传已有 `thread_id`，原生 `review/start` 沿用该线程的配置，不能同时传选型参数。
- 返工复用原线程。已定位且五项明确时，调用 `codex_followup(thread_id=..., action="resume", task_class="guided", message=...)`。需重查根因时改为 `complex`。CLI 使用 `CODEX_RESUME_CLASS=guided` 或 `CODEX_RESUME_CLASS=complex`。省略分类时按原会话继续。等待、纠偏、打断均不重新选型。
- 用户显式指定的模型和档位优先。只指定其中一个时约束候选，两个都指定时直接传给客户端校验。MCP 同进程续跑保留这些限制，重启后或通过 CLI 重选时需重传用户指定项。CLI 用末尾模型名和 `CODEX_EFFORT`。两榜均缺少同口径的 ultra 和 persistent 数据，[Codex Radar](https://codexradar.com/en/) 的混合任务结果仅供参考。
- MCP 用 [model/list](https://learn.chatgpt.com/docs/app-server)，CLI 用 `codex debug models`。可通过 `CODEX_BIN` 指定程序。调试命令不读取运行时 profile，使用自定义提供商时请传明确的模型及档位。目录不可读或两榜均缺测时，保留显式限制，其余字段交给客户端配置，复杂任务另按上文处理。
- 验收时按执行单元汇总首轮配置、首次验收是否通过、实际返工数、从派发到验收结束的耗时。区分补充需求和实现错误。MCP 的 `thread_token_usage_total` 是同一线程的累计快照，不要逐轮相加。CLI 的 `CODEX_USAGE` 透传客户端最近一条完成事件中的用量。两者都可能缺失，均不包含 Gemini 的开销。对照相近任务时保持蓝图和验收标准一致，比较包含返工和验收的总开销，缺少计价数据时只报已知用量和时间。

## 数据及单位

1. [Artificial Analysis · Coding Agent Index v2.1](https://artificialanalysis.ai/agents/coding-agents/codex) 为主榜。[Codex 分档表](https://artificialanalysis.ai/agents/coding-agents/comparisons/codex-vs-copilot-cli) 中只取 Codex 与 GPT 的交集。不同记录的 Codex 版本可能不同。指数等权汇总 FrontierCode-AA 2.0、Terminal-Bench 4.1 和 SWE-Atlas-QnA-AA。将公开图表的 `indexScore × 100` 和 `mean.costUsd` 四舍五入到 2 位及 4 位小数，写入 [aa-codex.csv](aa-codex.csv)。共 7 个型号、19 个组合，`usd_per_task` 为按 API 价格计算的平均每题费用。
2. [ModelDial Radar](https://modeldial.com/leaderboard/coding) 为备用榜，使用[公开 JSON](https://modeldial.com/data/overview.json) 中的编程综合分及整套 API 参考费用。快照 `overall-a4758bbdcc8464caf3d96c59`，发布于 2026-12-12 07:52 UTC，按 [CC BY 4.0](https://creativecommons.org/licenses/by/4.0/) 许可。已筛选 GPT、丢弃缺分或缺价行、四舍五入并转为 [modeldial.csv](modeldial.csv)，共 11 个型号、55 个组合。保留连接标识和费用覆盖状态，`estimated` 表示估算，`complete` 表示完整覆盖。GPT-6 Luna 的 medium 采用有完整分数的 codex-local 记录。各连接和题集环境有差异，整套费用不能当单题价格使用。

[OpenAI API 价格](https://developers.openai.com/api/docs/pricing) 按模型、服务档和令牌类型计算。[推理令牌按输出计费](https://developers.openai.com/api/docs/guides/reasoning)，同一模型调高思考档位会改变用量，不能直接套用固定倍数。下列是标准短上下文每百万文本令牌的美元费率。缓存写入、长上下文和加速服务等另计。[Codex 订阅额度](https://developers.openai.com/codex/pricing/) 也受任务与缓存等因素影响。路由直接使用评测费用，避免重复计价。

| GPT 型号 | 输入 | 缓存读取 | 输出 |
| --- | ---: | ---: | ---: |
| [6.3 Astra](https://developers.openai.com/api/docs/models/gpt-6.3-astra)、[6.2 Astra](https://developers.openai.com/api/docs/models/gpt-6.2-astra) | 8 | 0.40 | 40 |
| [6.2 Sol](https://developers.openai.com/api/docs/models/gpt-6.2-sol)、[6.1 Sol](https://developers.openai.com/api/docs/models/gpt-6.1-sol) | 2 | 0.10 | 10 |
| [6.1 Terra](https://developers.openai.com/api/docs/models/gpt-6.1-terra) | 1 | 0.05 | 5 |
| [6 Astra](https://developers.openai.com/api/docs/models/gpt-6-astra) | 10 | 1 | 50 |
| [6 Sol](https://developers.openai.com/api/docs/models/gpt-6-sol) | 2 | 0.20 | 10 |
| [6 Luna](https://developers.openai.com/api/docs/models/gpt-6-luna) | 0.10 | 0.01 | 0.50 |
| [5.6 Sol](https://developers.openai.com/api/docs/models/gpt-5.6-sol) | 5 | 0.50 | 30 |
| [5.6 Terra](https://developers.openai.com/api/docs/models/gpt-5.6-terra) | 2 | 0.20 | 12 |
| [5.6 Luna](https://developers.openai.com/api/docs/models/gpt-5.6-luna) | 0.20 | 0.02 | 1.20 |

## 更新

主榜按上方公开分档表复核并更新 CSV。若切换指数版本，整表一起更新并重新校准门槛。[官方数据接口](https://artificialanalysis.ai/data-api/docs/reference) 的 `/api/v2/language/agents/coding` 需 Pro 或更高等级。技能运行不依赖该接口。

备用榜可在仓库根目录手动生成候选文件，先对比差异再替换，按脚本输出同步批次和日期。转换器在计分方案不匹配或存在重复完整记录时停止。

```bash
tmpdir="$(mktemp -d)"
curl -fsSL https://modeldial.com/data/overview.json -o "$tmpdir/overview.json"
python3 scripts/import_modeldial.py "$tmpdir/overview.json" > "$tmpdir/modeldial.csv"
diff -u references/modeldial.csv "$tmpdir/modeldial.csv"
```

任一榜单更新后运行 `python3 -m unittest discover -s tests`，再分别运行 `scripts/run_codex.sh route <难度>` 复核结果并同步 README 示例。
