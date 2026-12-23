# OpenCOCKeeper 工作流与时序图

[Home](../README.md) › [docs](./README.md) › workflow

参考页：用图谱展示 [架构设计](./architecture.md) 的跨模块数据流、单回合自由交织裁决时序与四层上下文隔离边界。

---

## 全局运行拓扑

```mermaid
flowchart TD
    subgraph Import["模组导入期与世界开场期"]
        ModFile["模组文件（PDF / DOCX）"] --> Importer["Module Importer<br/>（/module import 或 WebUI 上传/重生成）"]
        Importer --> Blueprint["模组级《全局故事大纲》与初始 Storylets<br/>data/modules/.blueprints/*.json"]
        ModFile --> Opening["Opening Agent & Archivist（Turn 0）<br/>对齐 PC 背景开场 + 克隆切片池 + 建首份 scene_notes"]
    end

    subgraph Runtime["单回合同步主链路"]
        Input["玩家输入"] --> Adapter["Adapter（映射 world_id）"]
        Adapter --> Router["Archivist 轻量路由（fast 档）<br/>筛选本轮命中 Storylets（0..3 张）"]
        Router --> Assembler["Assembler（纯函数四层装配 + 计算 token_budget）"]
        Assembler --> Mode{"combat_runtime.in_combat?"}

        Mode -->|"False"| Director["Director 自主循环"]
        Mode -->|"True"| Combat["Combat Agent 轮序循环"]

        subgraph Tools["原子工具集"]
            direction LR
            Stats["check_and_update_stats<br/>（纯检定试算 / 追投 / 数值背包变更）"]
            Tags["manage_tags"]
            Scene["switch_scene & query_archivist & search_rule"]
            Strike["combat_resolve<br/>（支持 dry_run 试算与 override_hp_loss）"]
        end

        Director <-->|"0..N 步自由交织"| Tools
        Combat <-->|"先攻顺位与对抗结算"| Tools

        Director -->|"NarrativeDirective"| Narrator["Narrator 无状态演播<br/>（接收大纲 + 检定区 + table_profile）"]
        Combat -->|"NarrativeDirective"| Narrator

        Narrator --> Commit["apply_turn_change 原子落库<br/>（3 分区 state_diff + 玩家视角历史）"]
        Commit --> Reply["返回玩家响应"]
    end

    subgraph Store["持久化存储层"]
        SQLite[("SQLite（按 world_id 隔离）<br/>world_state / entities / scene_notes<br/>world_storylets / storylet_history / recent_turns")]
        Mem0[("Mem0 向量库（按 world_id + turn_num 隔离）")]
    end

    Blueprint -.->|"按 module_name 本地读取"| Assembler
    Opening --> SQLite
    SQLite -.-> Router
    SQLite -.-> Assembler
    Tools <--> SQLite
    Tools <--> Mem0
    Commit --> SQLite

    subgraph Background["回合后异步结算与双轨固化"]
        Commit -.->|"单轮异步局部结算"| Settle["Storylets 结算（consume / update）"]
        Settle --> SQLite
        Commit -.->|"on_turn_committed 非阻塞唤醒"| Worker["Consolidation Worker"]
        Worker -->|"事实轨"| Fact["提炼原子事件写 Mem0 + 刷新 global_recap"]
        Worker -->|"风格轨"| Profile["平滑归纳刷新 world_state.table_profile"]
        Worker -->|"切片维护"| Maintain["周期性 Storylets 池维护（add / retire）"]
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
        Runner --> Report["硬不变量断言（零泄密/账本自洽/预算/回档零残留）<br/>+ 新旧演播并排对照报告"]
    end
```

## 单回合自由交织裁决时序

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
    participant W as Consolidation Worker

    P->>A: 发送戏内行动
    A->>DB: 读取 L2 模组全局大纲 + L3(global_recap, table_profile) + L4(面板, 活跃手记, 命中切片, 近程对话)
    Note over A,DB: 未命中的 Storylets 正文不进入上下文，保持 L1–L3 缓存前缀稳定
    DB-->>A: 返回确定性数据
    A->>D: 提交 ContextBundle（纯函数装配 + 计算 token_budget）
    D->>TB: 回合入口发布 context_budget

    loop 自主交织裁决（0..N 步，无固定“先算骰后裁决”顺序）
        alt 慢节奏沉浸留白 或 显性线索/盘外招直接满足逻辑
            Note over D: 0 次检定，不强推主线任务
        else 跨场景快切（如“直接踹开鲍勃卧室门”）
            D->>T: switch_scene("鲍勃家")
            T-->>D: 返回场景手记与快照（按快切意图直入室内，不硬锁门外）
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

    D->>N: 提交 NarrativeDirective + table_profile
    N->>DB: 产出玩家视角叙事 -> apply_turn_change 原子落库
    DB-->>P: 返回演播文本

    par 后台非阻塞固化
        DB-)W: 达阈值时触发 Memory.consolidate
        W->>DB: 写 Mem0 事件 + 刷新 global_recap + 平滑更新 table_profile
    end
```

## 四层上下文排布与隔离边界

```mermaid
flowchart LR
    subgraph Prefix["稳定缓存前缀（由静态到低频）"]
        direction TB
        L1["L1 静态契约层（system 消息）<br/>director.system 守秘准则（工具定义经 tools 参数注入）"]
        L2["L2 模组骨架层（user 顶部 · 单世界恒定）<br/>【全局故事大纲】.blueprints/<module_name>.json"]
        L3["L3 演进记忆层（低频固化刷新）<br/>【前情提要】global_recap + 【玩家风格侧写】table_profile"]
        L1 --> L2 --> L3
    end

    subgraph Tail["动态热态尾部（每回合变化）"]
        L4["L4 实时现场层<br/>【全局标志】+ 【调查员状态】<br/>+ 【场景手记】+ 【本轮触发切片】<br/>+ 近程历史对话 + 【本轮行动】"]
    end

    Prefix --> Tail

    subgraph Blocked["物理隔离区"]
        B1["未命中的 Storylets 切片正文"]
        B2["模组完整原文（仅 Module Importer 与 Archivist 读取）"]
    end

    Blocked -.-x|"Assembler 代码阻断"| Tail
```

## 相关

- [架构设计](./architecture.md)
- [存储、回档与记忆](./storage-and-memory.md)
- [模组导入、检索与场景手记](./module-and-retrieval.md)
