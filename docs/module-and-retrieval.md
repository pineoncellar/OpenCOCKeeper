# 模组导入、检索与场景手记

[Home](../README.md) › [docs](./README.md) › module-and-retrieval

参考页：定义 `src/module/` 文件层、`src/agent/module_importer.py` 模组大纲与初始切片导入、`src/retrieval/` 检索层以及 `Archivist` 场景手记与动态 Storylets 机制。

---

## 模组文件层与导入归档

`src/module/` 负责读取 `data/modules/` 下的 PDF 与 DOCX 模组原文，并按 `world_state.module_name` 为每个世界绑定模组。

**全局故事大纲与初始切片** — `Module Importer`（`src/agent/module_importer.py`）在模组上传或执行 `/module import` 时通读模组原文，产出两类归档写入 `data/modules/.blueprints/<module_name>.json`：`macro_blueprint`（500 到 800 字模组级底图，含核心真相与人物底牌、幕后自然演进计划、弹性戏剧节点指引）与 `storylets`（初始语义切片模板数组，每张含 `id`、`title`、`when`、`content`、`repeatable`）。管理员可通过 `/module import`、`/module regenerate` 或 WebUI 接口 `POST /api/modules/{name}/regenerate` 重新生成并覆盖归档。

## 全文检索层

`src/retrieval/` 采用纯 Python BM25+ 索引（可选 `jieba` 分词）服务两类离线检索，并在内存中缓存已建索引：

- **模组原文检索** — 结合导入期缓存的章节锚点（`data/modules/.cache/<module_name>.json`）定位相关章节片段，仅向 `Archivist` 开放，不直接暴露给玩家视角。
- **规则库检索** — 面向 `data/rules/*.md`（可经 `scripts/build_rules_from_chm.py` 生成），供 `Director` 通过 `search_rule` 工具按需查阅 CoC 7th 细则。

## 场景手记与动态 Storylets

`Archivist` 分别承担静态场景底稿与动态剧情切片两项职责：

- **场景手记（`scene_notes`）** — 响应 `switch_scene`（首次建档与重返变故核验）与 `query_archivist`（冷门事实单步打靶），只维护 `base_note`（场景风貌与公开陈设、在场 NPC 心智约束）与 `arrival_snapshot`（入口外观快照）。`switch_scene` 不设门前硬锁，`Director` 根据玩家行动与风格侧写决定停在门外留白或直入室内。
- **动态切片池（`world_storylets`）** — 开场时从模组蓝图克隆初始切片入库；回合前由 `fast` 档轻量路由筛选 0 到 3 张满足 `when_cond` 的活跃切片注入 L4 `【本轮触发切片】`；回合落库后异步局部结算消费一次性卡（`consume`）或更新内容；后台固化周期再执行受限维护（`add` / `retire`）。

## 失败模式与边界

- **老模组未经导入** — 直接放入 `data/modules/` 且无 `.blueprints/<module_name>.json` 时，`Assembler` 返回占位提示且 `has_blueprint` 为 `False`，不阻塞回合也不触发在线隐式提炼。
- **导入期文件异常或 LLM 失败** — WebUI 上传缺少文件名或空字节流时在 HTTP 层返回 `400`；解析失败或 LLM 返回空文本时 `import_module` 抛 `ModuleImportError`，原归档文件保持不变。
- **重返核验无章节结构** — 模组缺少章节划界缓存时，`Archivist` 重返核验按现状维持处理，不额外发起 LLM 调用。

## 相关

- [架构设计](./architecture.md)
- [工作流与时序图](./workflow.md)
- [存储、回档与记忆](./storage-and-memory.md)
