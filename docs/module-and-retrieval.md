# 模组导入、渐进披露与规则技能

[Home](../README.md) › [docs](./README.md) › module-and-retrieval

参考页：定义 `src/module/` 文件层、`Module Importer` 模组大纲与初始切片归档、`src/rules/skills/` CoC 7th 规则技能包、`src/retrieval/` 检索层以及主 Agent 的渐进披露目录与 `query_archivist` 兜底定位。

---

## 模组文件层与导入归档

`src/module/` 负责读取 `data/modules/` 下的 PDF 与 DOCX 模组原文，并按 `world_state.module_name` 为每个世界绑定模组。

**全局故事大纲与初始切片** — `Module Importer`（`src/agent/module_importer.py`）在模组上传或执行 `/module import` 时通读模组原文，产出两类归档写入 `data/modules/.blueprints/<module_name>.json`：`macro_blueprint`（500 到 800 字模组级底图，含核心真相与人物底牌、幕后自然演进计划、弹性戏剧节点指引）与 `storylets`（初始语义切片模板数组，每张含 `id`、`scope`、`title`、`when`、`content`、`repeatable`）。管理员可通过 `/module import`、`/module regenerate` 或 WebUI 接口 `POST /api/modules/{name}/regenerate` 重新生成并覆盖归档。

切片导入规范要求 `scope` 使用简短地点或主题分组名（如「葬礼现场」「玛丽家」「镇上与警局」「幕后与全局」），同组卡片共用同一名称；避免将已在《全局故事大纲》中的纯宏观背景重复切为大背景卡，并将模组关键地点的公开常规风貌与在场情境纳入可重复的地点情境卡。归一化只保留 `id` / `when` / `content` 均非空且 `id` 不重复的条目，`scope` 清洗后为空、缺失或来自无 `scope` 的旧蓝图时统一回落为 `'全局'`。初始切片提炼失败或返回非法 JSON 时降级为空模板，不阻断大纲归档。

## CoC 7th 规则技能包

`src/rules/skills/` 随版本受控保存 6 张精炼 Markdown 规则卡，卡片顶部以 `---` 包围的 `id`、`title`、`when`、`order` 元数据声明适用场景，正文只写规则边界与裁决要点。

| 规则技能 ID | 覆盖范围 |
|---|---|
| `checks_and_push` | 检定门槛与免检原则、成功等级、奖惩骰、孤注一掷与向前失败代价转化 |
| `investigation_social` | 侦查 / 图书馆利用 / 聆听 / 追踪的适用边界，以及心理学 / 说服 / 话术 / 取悦 / 恐吓的社交裁决与对抗 |
| `sanity_madness` | 理智检定触发、单次损失触发临时疯狂、单日累计不定性疯狂与发作处理 |
| `combat_basics` | 战斗轮建立条件、DEX 先攻与拔枪待击、近战闪避/反击、远程射击与掩体、贯穿与极限伤害 |
| `wounds_healing` | 重伤阈值、昏迷与濒死判定、急救临时止血与医学治疗的区别和使用限制 |
| `chase_stealth` | 潜行与搜索潜藏者、敏捷/力量对抗、追逐轮次与环境障碍处理 |

`src/rules/skill_loader.py` 纯本地零网络扫描技能目录并维护按目录签名失效的只读缓存。`list_rule_skills()` 返回有序元数据 `id / title / when`，`render_rule_skills_catalog()` 渲染每卡一行的目录并注入 L1 `【CoC 规则技能目录】`；`read_rule_skill(skill_id)` 仅接受目录登记过的白名单 ID，并再次校验解析路径仍在技能目录内，拦截 `../` 等路径穿越，返回 `id / title / when / content`，非法或不存在返回 `None`。

## 检索层与渐进披露目录

`src/retrieval/` 采用纯 Python BM25+ 索引（可选 `jieba` 分词）并在内存中缓存索引，服务模组原文与规则库两类离线检索：

- **模组原文检索** — 结合导入期缓存的章节锚点（`data/modules/.cache/<module_name>.json`）定位相关章节片段，供 Opening Agent 的 `search_module` 与 Archivist 的 `query_archivist` 使用；主 Agent 工具清单不暴露 `search_module`。
- **规则库检索** — 面向 `data/rules/*.md`（可经 `scripts/build_rules_from_chm.py` 生成），按 Markdown 标题切片建立 BM25 索引；`search_rule` 返回未加工规则原文，仅在规则技能卡未覆盖冷门条文时兜底。

开场时 `Opening Agent` 从模组蓝图调用 `get_module_storylets` 读取初始模板并克隆进 `world_storylets`，每张活跃卡保留 `scope` 分组。`Assembler` 在 L2/L3 之后注入【模组情境目录（Storylets）】，读取 `context.storylets.catalog_inline_threshold`（默认 `35`）切换双模式：

- **直出模式（活跃卡数 <= 阈值）** — 按 `scope` 稳定排序，每张一行 `- [{id}] ({scope}) {title}｜{when}`。
- **大模组分组地图模式（活跃卡数 > 阈值）** — 按 `scope` 聚合，每组一行列出分组名、卡片数与前 5 个标题，并提示主 Agent 调用 `list_storylets(scope=...)` 探查局部清单。
- **空池** — 不注入该目录段落；目录本身只含元数据，卡片正文绝不预注入。

主 Agent 通过以下本地只读工具按需翻阅：

- `list_storylets(scope?, query?)` — 调用 `Storage.search_storylets` 在活跃片中按分组或关键词过滤，最多返回 30 条 `id / scope / title / when / repeatable` 元数据，不含正文。
- `open_storylet(ids)` — 接受 1~5 个 ID（自动去重并截断），只返回仍为 `active` 的卡片正文并列出 `missing_ids`；`ToolRunner.opened_storylets` 按 ID 去重记录本轮实际翻开的有效卡片，并发布 `storylets_opened` Trace 事件。
- 回合后局部结算只消费 `opened_storylets` 中实际翻开的卡片；未翻卡零调度。目录中存在卡片不是提前走位、敲门或跨拍推进的依据。

## query_archivist 兜底定位

`query_archivist` 只用于【模组情境目录（Storylets）】与规则技能卡均未覆盖的冷门原文细节，如古籍署名、印记出处或非关键 NPC 琐事；一次只问一个具体问题，禁止用同义说法重复追问。

`src/agent/scene.py` 的 `quick_lookup` 承担单步速查：模组定向检索取 Top-3 章节，并在配置记忆后端时取 Top-3 语义记忆，随后单次调用 LLM 抽取简洁事实切片，不开启嵌套工具闭环。两路检索均为空或模型失败、空输出时抛 `SceneError`，不产生半成品。

## 失败模式与边界

- **老模组未经导入** — 直接放入 `data/modules/` 且无 `.blueprints/<module_name>.json` 时，`Assembler` 返回占位提示且 `has_blueprint` 为 `False`，不阻塞回合，也不触发在线隐式提炼。
- **导入期文件异常或大纲 LLM 失败** — WebUI 上传缺少文件名或空字节流时在 HTTP 层返回 `400`；解析失败或大纲 LLM 返回空文本时 `import_module` 抛 `ModuleImportError`，原子写入机制保证原归档文件保持不变。
- **非法规则技能 ID** — `read_rule_skill` 对非白名单 ID 或越界路径返回 `ok: false` 并附合法 `available_ids` 供模型自纠，不读取目录外文件。
- **翻卡目标缺失或已消费** — `open_storylet` 将不存在或非 `active` 的 ID 放入 `missing_ids`，不返回正文，也不登记进 `opened_storylets`。
- **速查无命中** — 模组检索与记忆召回均为空时 `query_archivist` 明确报空，不浪费模型调用；工具层把 `SceneError` 转为错误镜像回填模型，不产生无依据的事实切片。

## 相关

- [架构设计](./architecture.md)
- [工作流与时序图](./workflow.md)
- [存储、回档与记忆](./storage-and-memory.md)
