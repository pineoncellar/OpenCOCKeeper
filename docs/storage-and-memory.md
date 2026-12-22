# 存储、回档与记忆

[Home](../README.md) › [docs](./README.md) › storage-and-memory

参考页：定义 `src/storage/` 的 SQLite 表结构与回档账本、`src/memory/` 的后台双轨固化以及 `src/tools/world_save.py` 的全量存档边界。

---

## SQLite 五表结构

系统使用单库多世界模式，所有业务表以 `world_id` 隔离，由 `src/storage/schema.py` 的版本迁移自动建表与升级。

| 表名 | 职责 | 关键字段 |
|---|---|---|
| `world_state` | 世界全局状态与长期摘要 | `module_name`、`global_flags`、`global_recap`、`table_profile`、`active_scene_key`、`combat_runtime` |
| `entities` | 调查员与 NPC 面板账本 | `entity_type`、`hp`/`san`/`mp` 及上限、`attributes_and_skills`、`inventory`、`tags` |
| `turns` | 导演视角逐轮事件与可逆差异 | `turn_num`、`player_action`、`narrative_directive`、`state_diff`、`solidified` |
| `player_history` | 玩家可见演播历史 | `turn_num`、`player_action`、`narration` |
| `scene_notes` | 局部场景冷热双列手记 | `scene_key`、`base_note`、`clues`、`revealed_clues`、`arrival_snapshot` |

## 四分区可逆账本与回档

`Storage.apply_turn_change` 在单事务内写入 `turns` 与 `player_history` 并应用 `state_diff`。每个 `state_diff` 最多包含四个分区：`entities`（数值与背包增删）、`tags`（实体标签增删）、`world`（全局标志与场景/战斗状态切换）、`scene`（`revealed_clues` 解锁记录）。

执行 `/rollback` 时，`Storage.undo_from(world_id, start_turn)` 倒序逆转 `turn_num >= start_turn` 的每一轮 `state_diff` 并删除对应轮次记录，随后由 `Memory.undo` 按 `turn_num >= start_turn` 物理剔除 `Mem0` 中对应的语义记忆点。

## 后台双轨固化

`ConsolidationWorker` 在每轮落库后经 `on_turn_committed` 非阻塞唤醒；当未固化轮次达到阈值时，`Memory.consolidate` 集中执行两条提炼轨并在全部成功后统一落库。

- **事实轨** — 从未固化轮次提炼原子事件写入 `Mem0`（按 `user_id=world_id` 与 `turn_num` 隔离），并滚动刷新 `world_state.global_recap`。
- **风格轨** — 过滤 `[KP 主动结团]` 与 `（战斗轮自动推进）` 等纯机械轮后，跨多轮平滑修订 `world_state.table_profile`，刻画玩家的节奏偏好、情感温度与盘外招习惯。

## 全量存档与恢复

`src/tools/world_save.py` 将单个世界导出至 `data/backups/<world_id>/<save_name>/`，包含 `meta.json`、`world.json`（SQLite 全表原始行）、`rag.json`（`Mem0` 记忆点 ID、向量与 `payload`）与 `trace/` 目录。`restore_world` 支持改名恢复到新 `world_id`，同时改写 SQLite 与 `Mem0` 的世界隔离键；`FakeMemoryBackend.import_rag` 兼容读取真实 `Mem0` 导出的 `payload` 结构以支撑离线回放。

## 失败模式与边界

- **固化期 LLM 报错或返回空串** — `Memory.consolidate` 采用副作用后置，直接抛 `MemoryOperationError`；旧 `Mem0` 记忆、`global_recap`、`table_profile` 与 `solidified` 标记均保持原状，留待下一周期重试。
- **纯机械轮冲刷风格侧写** — 批次内无真实玩家发言时，`Memory.consolidate` 跳过风格轨调用并保留原 `table_profile`。
- **旧版存档缺列** — `Storage.import_world` 显式读取 `table_profile`，旧版无该字段的 `world.json` 自动回退为空串。
- **Qdrant 本地文件锁冲突** — `Mem0Memory.delete_since`、`export_rag` 与 `import_rag` 复用已打开的 `vector_store.client`，进程退出时经 `close()` 释放客户端句柄。

## 相关

- [架构设计](./architecture.md)
- [工作流与时序图](./workflow.md)
- [模组导入、检索与场景手记](./module-and-retrieval.md)
