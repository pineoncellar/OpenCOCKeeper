# OpenCOCKeeper 架构设计

[Home](../README.md) › [docs](./README.md) › architecture

参考页：定义极简主脑 Harness 的核心边界、模块职责地图、四层上下文栈、渐进披露目录与失败模式。

---

## 核心边界原则

- **叙事优先于规则** — 物理检定与随机数服务于戏剧张力，`Director` 与 `Combat Agent` 在非终幕阶段可将无意义暴毙或调查卡死转化为负伤、装备损毁或危机升级。
- **硬真相归确定性代码** — `Storage` 与 `src/rules` 独占 d100 掷骰、HP/SAN/MP 增减、背包、实体 `tags`、`world_storylets` 切片账本、`scene_state` 时空坐标与 `state_diff` 回档逆转。
- **软裁量归大模型** — `Director` 与 `Combat Agent` 决定何时发起检定、是否追加戏剧检定、镜头切入深度、失败代价转化以及本轮需要翻开哪些情境卡或规则技能卡。
- **最小底座与渐进披露** — Harness 只提供全局视野、长期风格侧写、确定性账本、按需翻阅的规则与模组目录以及离线回放门禁，不设回合前专用路由通道、静态场景手记或重型 NPC Schema。

## 模块组成与职责

| 模块 | 输入 | 核心职责 | 输出 |
|---|---|---|---|
| `Module Importer` | 模组原文文件 | 导入期通读模组并归档《全局故事大纲》与带 `scope` 分组的初始 Storylets 模板，支持重生成覆盖 | `data/modules/.blueprints/<name>.json` |
| `Opening Agent` | 模组开篇与 PC 背景 | Turn 0 对齐调查员身份与开场切入点，写入初始 `scene_state` 并克隆初始切片池 | 开场契约与 Turn 0 演播记录 |
| `Archivist` | 模组原文与历史记忆 | 仅响应 `query_archivist`，对目录未覆盖的冷门原文细节执行单步速查 | 事实切片 |
| `Storylets Runtime` | 本轮实际翻开卡片、导演裁决与状态变化 | 回合后仅对本轮实际翻开的卡片做局部结算，并在后台固化周期维护切片池 | `world_storylets` 变更与 `storylet_history` 快照 |
| `Assembler` | SQLite 状态、大纲、活跃切片与规则技能包 | 按稳定前缀顺序执行纯函数拼装，L1 附规则技能目录，L2/L3 后注入双模式情境目录，L4 渲染 2 行【当前时空】 | `ContextBundle` 与分层 `token_budget` |
| `Director` | `ContextBundle` | 自主按需调用 `list_storylets` / `open_storylet` / `read_rule_skill` / `query_archivist`，自由交织检定并调用 `present_directive` 交卷 | `NarrativeDirective` 与 `state_diff` |
| `Combat Agent` | 战场切片与实体面板 | 推进 DEX 先攻顺位、挂起反应、非终幕致死缓冲与战术脱战 | `CombatTurn` 与 `state_diff` |
| `Narrator` | 大纲、检定区与风格侧写 | 无状态文学演播，按侧写调节笔触密度与情感克制度 | 玩家可见叙事文本 |
| `Consolidation Worker` | 未固化轮次记录与切片池 | 后台异步提炼原子事件写 `Mem0`，刷新摘要、风格侧写并在成功后维护切片池 | `global_recap`、`table_profile` 与切片 Patch |
| `Eval Harness` | 基准存档断点与 `Trace` | 离线重放存档断点，执行代码硬断言与软体验并排比对 | `ScenarioEvalResult` 评测报告 |

## 四层上下文栈

`Assembler` 以纯函数按变化频率从低到高单向排布上下文并计算分层 `token_budget`，不发起网络请求或 LLM 调用；`Director` 在回合入口向 `TraceBus` 发布 `context_budget` 事件。

- **L1 静态契约层** — `system` 消息承载 `director.system` 守秘准则与末尾附着的【CoC 规则技能目录】，工具定义经 `tools` 参数注入，跨所有世界恒定。`director.system` 只保留渐进披露、PC 有限视角、检定克制与交卷契约四条原则，估算不超过 `1,100` tokens。
- **L2 模组骨架层** — `user` 消息顶部读取当前绑定模组的 `.blueprints/<module_name>.json` 全局故事大纲，单世界内恒定。
- **L3 演进记忆层** — 承载 `world_state.global_recap` 与 `world_state.table_profile`，仅随后台固化周期低频刷新。
- **L4 实时现场层** — 承载双模式【模组情境目录（Storylets）】、`global_flags`、调查员实时面板、2 行【当前时空】、近程对话与本轮玩家行动。

Storylets 目录只读取 `status='active'` 的卡片，按活跃数量在直出列表与顶层分组地图之间切换；空池不注入段落，直出模式含 `id`/`scope`/`title`/`when`，大模组分组地图含 `scope`、数量与前 5 个标题，正文均不进入上下文。具体模式与阈值见[模组导入、渐进披露与规则技能](./module-and-retrieval.md)。

## 渐进披露与自由交织裁决

裁决阶段不设固定的“先掷骰后裁决”流水线，唯有 `Narrator` 固定在收束末尾。

- **渐进披露** — `Director` 仅在本轮玩家行动真实触及某情境或规则时按需调用 `list_storylets`、`open_storylet` 或 `read_rule_skill`；目录未覆盖的冷门原文细节再交 `query_archivist`，规则库兜底走 `search_rule`。目录中存在卡片不构成提前走位、敲门或跨拍推进的理由。
- **零检定留白** — 面对慢节奏沉浸动作、显性线索或逻辑严密的盘外招，`Director` 零工具调用直接输出留白或推进大纲。
- **分步试算与即兴追投** — `Director` 先调用 `check_and_update_stats` 仅传 `skill_or_attribute` 获取客观骰点（此时 `state_diff` 为空）；看到骰点后，可按规则级联提示追投理智或体质，也可出于戏剧张力即兴追投幸运或守卫反应，拍板后再提交数值、背包与 `manage_tags` 变更。
- **战斗致死缓冲** — `combat_resolve` 提供 `dry_run` 试算模式与 `override_hp_loss` 扣血覆盖参数。`Combat Agent` 在非终幕阶段面对足以秒杀调查员的极端伤害时，先试算骰点再结合幸运追投、护具损毁或重伤标签完成免死不免灾转化；进入终幕高潮则按原额致死结算。

`present_directive` 是主 Agent 的唯一收尾工具：`scene_state` 仅在时空变化时提交 `time` / `location` / `present`，`hidden_notes` 记录未演给玩家但会影响未来遭遇的 1~2 句隐性后果。`Director` 将本轮 `ToolRunner.opened_storylets` 附入契约供回合后局部结算；`hidden_notes` 只写入本轮 `context_data`，不拼入 `narrative_directive`，也不传给 `Narrator`。

## 离线可回放评测门禁

`Eval Harness`（`src/eval/harness.py` 与 `scripts/eval_harness.py`）在临时隔离工作区内还原 `world_save` 存档断点或内置基准情境，走完整 `run_narrated_turn` 管线并核验四项硬不变量：显式禁漏真相零泄露（`no_truth_leak`）、实体数值在合法区间内（`ledger_consistent`）、上下文预算总量未超限（`token_budget_ok`）、执行真实回档后实体面板、`world_storylets` 与 `scene_state` 零残留复原（`rollback_clean`），同时支持 `baseline_llm` 并排输出演播对照报告。

## 失败模式与边界

- **战斗试算刷骰风险** — `combat_resolve` 启用 `dry_run=True` 时照常扣减本轮 `runner.actor_pool` 行动名额并登记 `collected_checks`，但返回空 `state_diff`，同一行动者在同一相位内无法二次投掷攻击骰。
- **默认模型解析断裂** — `Director.run_turn` 未显式传入 `llm` 时经 `_resolve_llm` 动态读取 `src.llm.call_llm`，并同步注入工具执行器与工具循环，避免 `query_archivist` 等工具因空客户端报错。
- **后台代谢失败不阻断交付** — 局部结算与周期维护的 LLM 调用失败、输出无法解析或异常只记 warning 并返回空 Patch；装配前等待前序局部结算默认上限 `1.5` 秒，超时直接放行本轮。
- **评测污染生产目录** — `scripts/eval_harness.py` 在 `TemporaryDirectory` 内隔离 SQLite、`MODULES_DIR`、`TRACE_DIR`、检索索引缓存与单例总线，退出时恢复全局路径。

## 相关

- [工作流与时序图](./workflow.md)
- [存储、回档与记忆](./storage-and-memory.md)
- [模组导入、渐进披露与规则技能](./module-and-retrieval.md)
