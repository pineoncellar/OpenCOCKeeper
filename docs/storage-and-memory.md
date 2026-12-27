# 存储、回档与记忆

[Home](../README.md) › [docs](./README.md) › storage-and-memory

参考页：定义 `src/storage/` 的 SQLite 表结构与回档账本、`src/memory/` 的后台双轨固化与 Storylets 维护以及 `src/tools/world_save.py` 的全量存档边界。

---

## SQLite 表结构

系统使用单库多世界模式，所有业务表以 `world_id` 隔离，由 `src/storage/schema.py` 的 `MIGRATIONS` 按 `user_version` 顺序迁移，当前 schema 版本为 `15`。迁移 13 为 `world_storylets` 新增 `scope TEXT NOT NULL DEFAULT '全局'` 列并建立索引 `idx_world_storylets_scope(world_id, status, scope)`，为 `world_state` 新增 `scene_state TEXT NOT NULL DEFAULT '{}'` 列，并移除旧场景手记表；迁移 14 新建 `world_summary_history` 表与索引 `idx_world_summary_history_turn`，记录每次固化前的 `global_recap` / `table_profile` 快照，并幂等清洗 `world_storylets` 存量脏 `scope`（剥离首尾空白与成对外层 `【】` / `[]`，剥空回落 `'全局'`，仅在结果变化时 UPDATE）。DDL 均带 PRAGMA 预检或 `IF NOT EXISTS`，重复执行保持幂等。

| 表名 | 职责 | 关键字段 |
|---|---|---|
| `world_state` | 世界全局状态与长期摘要 | `module_name`、`global_flags`、`global_recap`、`table_profile`、`scene_state`、`combat_runtime` |
| `entities` | 调查员与 NPC 面板账本 | `type`、`hp`/`san`/`mp` 及上限、`attributes_and_skills`、`inventory`、`tags` |
| `pending_summary_turns` | 可回档批次的前缀及待补摘要的保留轮次 | `turn_num`、`context_data`、`batch_end` |
| `recent_turns` | 导演视角逐轮事件与可逆差异 | `turn_num`、`context_data`、`state_diff`、`solidified` |
| `chat_history_all` | 完整对话冷备流水 | `role`、`content`、`created_at` |
| `world_storylets` | 世界级动态剧情切片池 | `id`、`scope`、`title`、`when_cond`、`content`、`repeatable`、`status`、`source` |
| `storylet_history` | 切片变更前整行快照日志 | `turn_num`、`storylet_id`、`prev_row_json`（含 `scope` 的完整前值） |
| `world_summary_history` | 固化前摘要与侧写快照账本 | `first_turn_num`、`last_turn_num`、`prev_global_recap`、`prev_table_profile` |

`world_state` 物理表另含迁移 9 遗留的 `active_scene_key` 列，但 `Storage` 的显式列清单完全不读不写它；业务时空状态唯一由 `scene_state` 承载。

## 当前时空坐标与精确回档

`scene_state` 以 JSON 保存 `time`、`location`、`present` 三个短字符串字段，未知键忽略，空串或非法 JSON 解码为 `{}`。`get_world` / `list_worlds` 直接返回解码后的坐标；`set_scene_state` 与 `update_world(scene_state=...)` 将传入字段与当前值合并规范化，列表值过滤空白元素后以顿号拼接，`get_scene_state` 读取当前坐标（未设置返回 `{}`）。`extract_scene_state` 同样接受字符串列表并归一化为顿号拼接的字符串。

`commit_turn(..., context_data=...)` 在 `context_data` 携带 `scene_state` 或显式传入 `scene_state` 时，同一事务内先把变更前的旧值写入该轮 `context_data["prev_scene_state"]`，再合并写入 `world_state.scene_state`；坐标不进入 `state_diff`。Turn 0 开场把初始坐标随 `context_data.scene_state` 提交，同时留下 `prev_scene_state={}`，保证开场失败回滚时可一并清零。

`undo_turn` 在撤销单轮时，若该轮 `context_data` 含字段 `prev_scene_state` 且值为对象，就在同一事务内把 `world_state.scene_state` 精确回写为该旧值；`undo_from` 按轮次升序找到被撤销区间内最早携带合法 `prev_scene_state` 的轮次，恢复其前值。连续多轮变更可逐轮倒序精确回档；记录缺失或类型非法时不改动当前坐标。

## 三分区可逆账本与切片回档

`Storage.commit_turn` 在单事务内写入 `recent_turns` 并应用 `state_diff`。每个 `state_diff` 包含三个分区：`numeric_changes`（实体数值增量）、`tags`（实体标签增删）、`inventory`（背包物品增删）。

执行 `/rollback` 时，`Storage.undo_from(world_id, start_turn)` 在同一事务内先倒序逆转 `turn_num >= start_turn` 的 `state_diff`。再按 `id DESC` 重放 `storylet_history`，将 `world_storylets` 精确还原至目标轮次之前：`prev_row_json` 完整恢复含 `scope` 在内的整行，`prev_row_json` 为 `NULL` 的变更删除该行。随后恢复区间起点前的 `scene_state`，按 `world_summary_history` 区间语义取 `last_turn_num >= start_turn` 的最早快照恢复 `global_recap` 与 `table_profile` 并删除全部受影响快照，再删除对应轮次记录；之后由 `Memory.undo` 按 `turn_num >= start_turn` 物理剔除 `Mem0` 中对应的语义记忆点，`TraceStore.delete_since` 同步删除 `turn >= start_turn` 的调试 trace 文件。`undo_turn` 只匹配真正覆盖该轮的快照（`first_turn_num <= turn <= last_turn_num`）：无匹配（如 Turn 0 或未固化轮次）时不改摘要；若其后已有更新批次叠加则不修改 `world_state`、不删除快照，仅记 warning，避免破坏后续批次；仅当该轮属于最新覆盖批次时才恢复该批前值并只删除命中快照。同一固化批次中间执行 `undo_from` 仍会回到批前值。

回档时，批内保留的轮次已经写入向量库。`undo_from` 将这些轮次的上下文暂存到 `pending_summary_turns`，保留其 `solidified` 标记。下一批固化时，前情提要和玩家侧写会补入这段上下文，即使它已移出近程窗口。向量库只接收新轮次。固化成功时，同一事务为这些轮次标记新的批尾。只有批尾仍可回档时才需要保留已覆盖的前缀，批尾移出窗口后即清理。

`Memory.consolidate` 通过 `Storage.commit_consolidation` 在单事务内同时写入新摘要 / 侧写、固化前快照与 `recent_turns.solidified` 标记，三者原子一致。

`apply_storylet_patches` 是切片池唯一写入口：支持 `add`、`update`、`consume`、`retire`，单事务执行并在写入前记录整行快照；`add` 受 `max_active`、`max_add` 与重名校验约束，`scope` 空串或缺失时回落 `'全局'`，`update` 的 `scope` 为空串、纯空白或仅空括号（`【】` / `[]`）时保留原值；`_strip_scope_brackets` 剥离首尾空白与成对外层 `【】` / `[]`，`_normalize_scope` 剥空后回落 `'全局'`，读写与 `list_storylets` / `search_storylets` 的分组过滤均在解码归一后匹配，兼容直插库的旧脏行。`update` 仅在 `repeatable` 为非 `None` 且非纯空白字符串时改写该列，模型传 `None` 或空串时保留既有可重复属性；正文按 `max_content_chars` 截断。`seed_storylets` 幂等克隆初始模板并写 `prev_row_json=NULL` 快照，使 Turn 0 回档可清空切片池。

## 后台双轨固化与 Storylets 维护

`ConsolidationWorker` 在每轮落库后经 `on_turn_committed` 非阻塞唤醒；当未固化轮次达到阈值时，`Memory.consolidate` 集中执行两条提炼轨并在全部成功后统一落库。

- **事实轨** — 从未固化轮次提炼原子事件写入 `Mem0`（按 `user_id=world_id` 与 `turn_num` 隔离），并滚动刷新 `world_state.global_recap`。
- **风格轨** — 过滤 `[KP 主动结团]` 与 `（战斗轮自动推进）` 等纯机械轮后，跨多轮平滑修订 `world_state.table_profile`，刻画玩家的节奏偏好、情感温度与盘外招习惯。
- **回合后局部结算** — 管线在 `directive.opened_storylets` 非空时调度 `settle_storylets`；结算只允许操作本轮主 Agent 实际翻开的卡片 ID（`allowed_ids`），禁止 `add`，空卡片列表直接零 LLM 返回。
- **周期切片维护** — 记忆固化成功后，`maintain_storylets` 先等待该世界挂起的局部结算，再把近期 `hidden_notes`、导演裁决摘要、前情提要与含 `scope` 的活跃卡清单送入维护模型。维护严格禁止将已发生且已告知玩家的过去事实回灌成新卡。它只记录未来特定情境下影响遭遇的延迟后果、暗线隐患或 NPC 态度升级，优先 `update` 既有卡片，仅在出现新触碰面时 `add`。单次新增上限 `max_add_per_maintain` 默认 `2`、活跃池上限 `max_active` 默认 `50`，并对不可逆越过的旧阶段卡执行 `retire`。

后台固化节流：`memory.solidify_min_interval` 默认 `1800` 秒，慢节奏跑团下时间兜底不再频繁触发固化；周期维护累计新固化轮数达到 `context.storylets.maintain_min_turns`（默认 `3`）或 `force=True` 时才重扫切片池。维护以 `raise_on_error=True` 调用，成功返回后累计计数归零；缺失 LLM、LLM 报错、输出无法解析或运行异常时只记 warning 并保留累计计数待下次重试。回档或删除世界时仅在对应操作成功返回后重置该计数。

## 全量存档与恢复

`src/tools/world_save.py` 将单个世界导出至 `data/backups/<world_id>/<save_name>/`，包含 `meta.json`、`world.json`（SQLite 全表原始行，含 `world.scene_state`、带 `scope` 的 `world_storylets`、`world_summary_history` 与 `pending_summary_turns`）、`rag.json`（`Mem0` 记忆点 ID、向量与 `payload`）与 `trace/` 目录；`meta.counts` 统计 `entities`、`turns`、`history` 与 `rag`。`restore_world` 支持改名恢复到新 `world_id`，同时改写 SQLite 与 `Mem0` 的世界隔离键；旧存档缺少 `world_summary_history` 键时按空列表静默兼容，`FakeMemoryBackend.import_rag` 兼容读取真实 `Mem0` 导出的 `payload` 结构以支撑离线回放。

## 失败模式与边界

- **固化期 LLM 报错或返回空串** — `Memory.consolidate` 采用副作用后置，直接抛 `MemoryOperationError`；旧 `Mem0` 记忆、`global_recap`、`table_profile` 与 `solidified` 标记均保持原状，留待下一周期重试。
- **周期维护失败** — 维护内部 LLM 失败或输出非法 JSON 时显式抛错，Worker 只记 warning 且保留 `_maintain_pending_turns` 累计计数，不阻断已完成的记忆固化；下次维护成功后累计计数清零。回档与删除世界若失败，累计计数同样保留不丢。
- **纯机械轮冲刷风格侧写** — 批次内无真实玩家发言时，`Memory.consolidate` 跳过风格轨调用并保留原 `table_profile`。
- **旧版存档缺列或带冗余键** — `Storage.import_world` 对缺失 `table_profile` 回退空串、缺失 `scene_state` 回退 `{}`、切片缺失 `scope` 回落 `'全局'`，并静默忽略旧存档中多余的旧手记键；旧版无切片池字段的存档按空列表导入。
- **回档与待结算竞态** — 回档前经 `cancel_pending_settlement` 取消该世界挂起的局部结算；局部结算写入时校验目标轮次仍存在，已被撤销则整批放弃并返回 `turn_undone`，不写孤儿快照。
- **Qdrant 本地文件锁冲突** — `Mem0Memory.delete_since`、`export_rag` 与 `import_rag` 复用已打开的 `vector_store.client`，进程退出时经 `close()` 释放客户端句柄。

## 相关

- [架构设计](./architecture.md)
- [工作流与时序图](./workflow.md)
- [模组导入、渐进披露与规则技能](./module-and-retrieval.md)
