# 模组导入、检索与场景手记

[Home](../README.md) › [docs](./README.md) › module-and-retrieval

参考页：定义 `src/module/` 文件层、`src/agent/module_importer.py` 模组大纲导入、`src/retrieval/` 检索层与 `Archivist` 场景手记双列隔离机制。

---

## 模组文件层与导入归档

`src/module/` 负责读取 `data/modules/` 下的 PDF 与 DOCX 模组原文，并按 `world_state.module_name` 为每个世界绑定模组。

**全局故事大纲** — `Module Importer`（`src/agent/module_importer.py`）在模组上传或执行 `/module import` 时通读模组原文提炼的 500 到 800 字模组级底图，归档于 `data/modules/.blueprints/<module_name>.json`，独立于具体世界，包含核心真相与人物底牌、无人干预时的幕后自然演进计划、弹性戏剧节点指引三部分。管理员可通过 `/module import`、`/module regenerate` 或 WebUI 接口 `POST /api/modules/{name}/regenerate` 重新生成并覆盖归档。

## 全文检索层

`src/retrieval/` 采用纯 Python BM25+ 索引（可选 `jieba` 分词）服务两类离线检索，并在内存中缓存已建索引：

- **模组原文检索** — 结合导入期缓存的章节锚点（`data/modules/.cache/<module_name>.json`）定位相关章节片段，仅向 `Archivist` 开放，不直接暴露给玩家视角。
- **规则库检索** — 面向 `data/rules/*.md`（可经 `scripts/build_rules_from_chm.py` 生成），供 `Director` 通过 `search_rule` 工具按需查阅 CoC 7th 细则。

## 场景手记与双列隔离

`Archivist` 在世界运行时响应 `switch_scene`（首次建档与重返变故核验）和 `query_archivist`（冷门事实单步打靶），并将结果落入 `scene_notes` 表。

- **`base_note` 列** — 存放场景公开风貌、可见陈设与 NPC 表层防线，严禁混入未解锁的幕后真相。
- **`clues` 列** — 存放结构化线索条目（`id`、`gate` 触发门禁、`truth` 封存真相、`retired` 停用标记）。`Assembler` 拼装 L4 热视图时物理剔除所有未解锁条目的 `truth`，仅保留 `gate` 供 `Director` 判读；只有 `Director` 调用 `reveal_clue` 将 `clue_id` 写入 `revealed_clues` 后，该真相才进入可见上下文。

`switch_scene` 不设门前硬锁：`Director` 根据玩家行动与风格侧写决定将镜头停在门外留白，或直接切入室内冲突现场。

## 失败模式与边界

- **老模组未经导入** — 直接放入 `data/modules/` 且无 `.blueprints/<module_name>.json` 时，`Assembler` 返回占位提示且 `has_blueprint` 为 `False`，不阻塞回合也不触发在线隐式提炼。
- **导入期文件异常或 LLM 失败** — WebUI 上传缺少文件名或空字节流时在 HTTP 层返回 `400`；解析失败或 LLM 返回空文本时 `import_module` 抛 `ModuleImportError`，原归档文件保持不变。
- **重返核验无章节结构** — 模组缺少章节划界缓存时，`Archivist` 重返核验按现状维持处理，不额外发起 LLM 调用。

## 相关

- [架构设计](./architecture.md)
- [工作流与时序图](./workflow.md)
- [存储、回档与记忆](./storage-and-memory.md)
