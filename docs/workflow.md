# OpenCOCKeeper 工作流与时序图

[Home](../README.md) › [docs](./README.md) › workflow

参考页：用图谱展示 [架构设计](./architecture.md) 的跨模块数据流、单回合渐进披露时序与四层上下文隔离边界。

---

## 全局运行拓扑

```mermaid
flowchart TD
    subgraph Import["模组导入期与世界开场期"]
        ModFile["模组文件（PDF / DOCX）"] --> Importer["Module Importer<br/>（/module import 或 WebUI 上传/重生成）"]
        Importer --> Blueprint["模组级《全局故事大纲》与带 scope 的初始 Storylets<br/>data/modules/.blueprints/*.json"]
        ModFile --> Opening["Opening Agent（Turn 0）<br/>对齐 PC 背景 + 写入初始 scene_state + 克隆切片池"]
    end

    subgraph Runtime["单回合同步主链路"]
        Input["玩家输入"] --> Adapter["Adapter（映射 world_id）"]
        Adapter --> Assembler["Assembler（纯函数四层装配 + 双模式目录 + token_budget）"]
        Assembler --> Mode{"combat_runtime.in_combat?"}

        Mode -->|"False"| Director["Director 自主循环"]
        Mode -->|"True"| Combat["Combat Agent 轮序循环"]

        subgraph Tools["原子工具集"]
            direction LR
            Stats["check_and_update_stats / manage_tags<br/>（检定试算、数值背包与标签）"]
            Story["list_storylets / open_storylet<br/>read_rule_skill / query_archivist / search_rule"]
            CombatTools["start_combat / combat_resolve<br/>（dry_run 试算与 override_hp_loss）"]
        end

        Director <-->|"0..N 步按需翻书与自由裁决"| Tools
        Combat <-->|"先攻顺位与对抗结算"| Tools

        Narrator["Narrator 无状态演播<br/>（接收大纲 + 检定区 + table_profile）"]
        Commit["apply_turn_change 落库 + 管线回写<br/>（state_diff + prev_scene_state + hidden_notes）"]
        Director -->|"NarrativeDirective"| Narrator
        Combat -->|"NarrativeDirective"| Narrator
        Director -->|"apply_turn_change（state_diff / scene_state / hidden_notes）"| Commit
        Combat -->|"NarrativeDirective + state_diff"| Commit
        Narrator -->|"管线回写玩家视角叙事覆盖 assistant"| Commit
        Commit --> Reply["返回玩家响应"]
    end

    subgraph Store["持久化存储层"]
        SQLite[("SQLite（按 world_id 隔离）<br/>world_state(scene_state) / entities<br/>world_storylets(scope) / storylet_history / recent_turns")]
        Mem0[("Mem0 向量库（按 world_id + turn_num 隔离）")]
    end

    Blueprint -.->|"按 module_name 本地读取"| Assembler
    Opening --> SQLite
    SQLite -.-> Assembler
    Tools <--> SQLite
    Tools <--> Mem0
    Commit --> SQLite

    subgraph Background["回合后异步结算与双轨固化"]
        Commit -.->|"本轮存在 opened_storylets 时调度"| Settle["Storylets 局部结算<br/>（仅 opened ids：consume / update / retire）"]
        Settle --> SQLite
        Commit -.->|"on_turn_committed 非阻塞唤醒"| Worker["Consolidation Worker"]
        Worker -->|"事实轨"| Fact["提炼原子事件写 Mem0 + 刷新 global_recap"]
        Worker -->|"风格轨"| Profile["平滑归纳刷新 world_state.table_profile"]
        Worker -->|"切片维护"| Maintain["周期 Storylets 维护<br/>（读取 hidden_notes；仅未来钩子；add / update / retire）"]
        Fact --> Mem0
        Fact --> SQLite
        Profile --> SQLite
        Maintain --> SQLite
    end

    subgraph Eval["离线可回放评测基座"]
        Golden["Golden Scenarios / world_save 存档断点"] --> Runner["Eval Harness 回放器"]
        Runner -.-> Assembler
        Runtime -.->|"事件流"| Trace["TraceBus & TraceStore"]
        Trace --> Runner
        Runner --> Report["硬不变量断言（零泄密/账本自洽/预算/实体+切片+时空回档零残留）<br/>+ 新旧演播并排对照报告"]
    end
```

## 单回合渐进披露与裁决时序

```mermaid
sequenceDiagram
    autonumber
    actor P as 玩家
    participant A as Assembler
    participant TB as TraceBus
    participant DB as SQLite / .blueprints
    participant D as Director / Combat Agent
    participant T as 原子工具集
    participant N as Narrator
    participant S as Storylets Runtime
    participant W as Consolidation Worker

    P->>A: 发送戏内行动
    A->>DB: 读取 L2 大纲、L3(global_recap, table_profile)、活跃 Storylets 与 scope、L4 面板与 scene_state
    Note over A,DB: 目录只含活跃卡元数据；卡片正文、规则全文与 hidden_notes 均不预注入
    DB-->>A: 返回确定性数据
    A->>D: 提交 ContextBundle（L1 附 CoC 规则技能目录，L4 附双模式情境目录与 token_budget）
    D->>TB: 回合入口发布 context_budget
    Note over D: 装配前仅短暂等待前序局部结算，不发起回合前 LLM 路由

    loop 自主交织裁决（0..N 步，无固定“先算骰后裁决”顺序）
        alt 慢节奏沉浸留白 或 显性线索/盘外招直接满足逻辑
            Note over D: 0 次检定，不强推主线任务
        else 玩家行动真实触及某情境或规则
            D->>T: list_storylets(scope?, query?) 或 open_storylet(ids=1..5)
            T-->>D: 目录元数据（不含正文）或翻开卡片正文，并登记 opened_storylets
            opt 需要基础规则细则
                D->>T: read_rule_skill(skill_id) 或 search_rule(query)
                T-->>D: CoC 规则技能卡全文或规则库原文切片
            end
            opt 目录未覆盖的冷门原文细节
                D->>T: query_archivist(query)
                T-->>D: 单步速查事实切片
            end
        else 分步检定、戏剧追投与向前失败代价转化
            D->>T: check_and_update_stats(仅传 skill_or_attribute) 或 combat_resolve(dry_run=True)
            T-->>D: 返回客观骰点与理论后果（此时 state_diff 为空）
            opt 规则级联追投 或 戏剧即兴追投
                D->>T: check_and_update_stats(skill_or_attribute="幸运")
                T-->>D: 返回追加检定骰点
            end
            D->>T: check_and_update_stats(hp_change / items_to_remove) & manage_tags
            T-->>D: 记录转化后的最终 state_diff
        end
    end

    D->>T: present_directive(narrative_directive, scene_state?, hidden_notes?)
    T-->>D: 收尾调用被闭环拦截，返回参数供提取
    D->>DB: apply_turn_change 原子落库（state_diff + prev_scene_state + hidden_notes）
    D->>N: 提交 NarrativeDirective + table_profile（hidden_notes 不透传）
    N->>DB: 管线以玩家视角叙事覆盖 assistant，手记保留在 directive 键
    DB-->>P: 返回演播文本

    par 回合后局部结算
        DB-)S: 本轮 opened_storylets 非空时串行调度
        S->>DB: 仅对 opened ids 应用 consume / update / retire 并记 storylet_history
    and 后台非阻塞固化
        DB-)W: 达阈值时经 on_turn_committed 触发记忆固化
        W->>DB: 写 Mem0 事件 + 刷新 global_recap + 平滑更新 table_profile
        W->>DB: maintain_storylets 等待局部结算，读取 hidden_notes 与近期摘要，仅维护未来钩子
    end
```

## 四层上下文排布与隔离边界

```mermaid
flowchart LR
    subgraph Prefix["稳定缓存前缀（由静态到低频）"]
        direction TB
        L1["L1 静态契约层（system 消息）<br/>director.system 四条原则 + 【CoC 规则技能目录】<br/>工具定义经 tools 参数注入"]
        L2["L2 模组骨架层（user 顶部 · 单世界恒定）<br/>【全局故事大纲】.blueprints/<module_name>.json"]
        L3["L3 演进记忆层（低频固化刷新）<br/>【前情提要】global_recap + 【玩家风格侧写】table_profile"]
        L1 --> L2 --> L3
    end

    subgraph Tail["动态热态尾部（每回合变化）"]
        L4["L4 实时现场层<br/>【模组情境目录】双模式 + 【全局标志】<br/>+ 【调查员状态】+ 2 行【当前时空】<br/>+ 近程历史对话 + 【本轮行动】"]
    end

    Prefix --> Tail

    subgraph Blocked["物理隔离区"]
        B1["未翻开的 Storylet 正文"]
        B2["未读取的规则技能卡全文"]
        B3["模组完整原文（仅 Module Importer、Opening Agent 与 Archivist 读取）"]
        B4["hidden_notes（仅入库供周期维护读取，不透传 Narrator）"]
    end

    Blocked -.-x|"Assembler / 管线阻断"| Tail
```

## 回合后触发顺序

- **局部结算** — 管线仅在本轮 `opened_storylets` 非空时调度后台结算；结算任务在同一世界内串行等待前序任务，只允许操作本轮实际翻开的卡片 ID。
- **周期维护** — `ConsolidationWorker` 在记忆固化成功后调用 `maintain_storylets`，后者先等待该世界挂起的局部结算结束，再读取近期 `hidden_notes`、导演裁决摘要与活跃切片；维护契约与写入上限见[存储、回档与记忆](./storage-and-memory.md)。

## 相关

- [架构设计](./architecture.md)
- [存储、回档与记忆](./storage-and-memory.md)
- [模组导入、渐进披露与规则技能](./module-and-retrieval.md)
