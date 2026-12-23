# Agent 长期记忆（LTM）本体图谱与经验插件系统完整设计方案

> **定位**：基于 `agent-wokplat` 平台标准 DSH Cordis 无槽位双运行时插件体系（`MemoryProvider` 扩展点，`key = "memory_long_term"`），以 **纯 Neo4j 5.x 单库一体化（原生图谱 + 原生 HNSW 向量索引 + 原生 Lucene 全文索引 + 内置 Schema/提案/审计节点）** 为存储底座，构建 **「三大本体（用户画像 / 行业领域 / 公司与个人业务）+ 挂载式经验记忆卡」** 四位一体长期记忆架构，实现跨会话知识贯通、LLM 语义引导多跳关联推理、**可控的本体自我生长**、防旧事实污染演化与白盒可控治理。
> 本插件与现有单会话短期记忆插件 [memory_short_term](file:///e:/DeepseekHarnessWorkSpace/agent-wokplat/docs/short-term-memory-design.md) **并行挂载、上下游解耦协作**：STM 负责单会话 100% 原文无损留存与主题归档，LTM 负责跨会话本体沉淀与经验复用。

---

## 一、 设计目标与核心架构观

### 1.1 四大记忆模块与本质分工

长期记忆并非扁平的文本堆砌，而是由 **三套强逻辑拓扑的 Ontology（世界骨架与坐标系）** 与 **一套情境化的经验记忆库（贴在地图上的行车攻略）** 共同构成：

| 模块 | 认知定位 | 载体形态 | 作用域与共享粒度 | 变化频率与治理策略 |
| :--- | :--- | :--- | :--- | :--- |
| **1. 用户画像记忆** (`person`) | 跟人走的主体与社交网络（“我”与接触到的上级/同事/客户/伙伴） | **Ontology**（Neo4j 实体与人际关系图） | `user:<user_id>`（跨 Agent 跟人走） | 慢变；严格别名消歧 + **Upsert 合并丰满**；节点大类稳定，硬偏好永不衰减 |
| **2. 行业领域记忆** (`domain`) | 跨公司通用的行业客观规律、概念树、术语黑话、法规与市场基准 | **Ontology**（Neo4j 领域图谱 + YAML 可分发行业包） | `domain:<pack_id>`（跨租户/多 Agent 可插拔挂载） | 极慢变；以**自顶向下导入为主**，Schema 变更需人工审批 |
| **3. 公司/个人业务记忆** (`business`) | 某公司或个体自己的私有运作模型（流程、口径红线、自有系统、客户、在跑项目与决策） | **Ontology**（继承并特化行业本体的 Neo4j 业务图谱） | `business:<org_or_user_id>`（公司/团队内多 Agent 共享） | 中快变；**规则 Override + 决策 `SUPERSEDES` 版本链 + 结项冷归档 + 允许受控自生长** |
| **4. 经验记忆** (`experience`) | 在人、领域、业务交互中摸爬滚打出的活知识（生活/工作/避坑/协作打法） | **情境法则卡（Case + Playbook）**（Neo4j 独立节点 + 锚点挂载） | 跟随挂载坐标作用域（个人/业务/行业） | 持续生长；**挂载到三大本体坐标上**，高频验证后可**反哺晋升**进三大本体 |

### 1.2 与短期记忆插件（`memory_short_term`）的协同边界

- **职责解耦**：STM 管「当前会话不失真」，LTM 管「跨会话越用越懂你、懂公司、懂行业」。
- **上下游净水器机制**：LTM 不在每轮对话都调大模型硬抽记忆，而是监听 STM 的水位线归档与会话空闲事件，**只从 STM 已定稿的 `ACTIVE` 主题中蒸馏长期记忆**，天然滤除单会话内聊到一半被推翻（`SUPERSEDED`）的废话。
- **四区上下文协同布局**：

```text
┌────────────────────────────────────────────────────────────────────────────┐
│ Zone A: 静态系统前缀区 (System Prompt + Skill 指令 + 工具定义)              │
├────────────────────────────────────────────────────────────────────────────┤
│ Zone B: 双记忆目录区 [最大化保护 Prompt KV Cache]                           │
│   - B0. LTM 常驻硬准则 + 轻量本体导航目录 (≤ 600 tk)                        │
│         * 个人/公司 HARD 红线（不靠检索，每轮必带）                         │
│         * 高频活跃实体索引清单（活跃人物 / 在跑项目 / 已挂载行业包）        │
│   - B1/B2. STM 全局主线槽 + 当前会话主题索引表 (由 memory_short_term 注入)  │
├────────────────────────────────────────────────────────────────────────────┤
│ Zone C: 近期活动原话区 (Hot Sliding Window, 由 memory_short_term 维护)      │
├────────────────────────────────────────────────────────────────────────────┤
│ Zone D: 本轮临时召回挂载区 (Ephemeral Recall Buffer, 阅后即焚)              │
│   - 主 LLM 语义分析后主动调用 recall_ontology_memory 拉回的路径化图谱简报   │
│     与挂载经验卡；本轮结束后卸载，仅写轻量 tool_digest                      │
└────────────────────────────────────────────────────────────────────────────┘
```

---

## 二、 三大 Ontology + 经验卡的贯通建模

### 2.1 三层继承与四块贯通全景图

```mermaid
flowchart TB
    subgraph L1["1. 用户画像本体 (person.*)"]
        Self["Self (用户本尊)"]
        Person["Person (干系人/同事/客户)"]
        Org["OrgGroup (部门/外部公司)"]
        Self -- "REPORTS_TO / COLLABORATES_WITH" --> Person
        Person -- "BELONGS_TO" --> Org
    end

    subgraph L3["3. 公司/个人业务本体 (business.*)"]
        BizLine["BusinessLine / Process (业务线与流程)"]
        BizRule["BusinessRule (内部红线/口径)"]
        BizSys["BusinessSystem (自有系统/数据源)"]
        Project["Project (在跑项目/专项)"]
        Decision["Decision (版本化决策)"]
        Commit["Commitment (前瞻待办)"]
        Project -- "PART_OF" --> BizLine
        Decision -- "PART_OF" --> Project
        Decision -- "SUPERSEDES (版本替代)" --> Decision
        Project -- "CONSTRAINED_BY" --> BizRule
        Project -- "USES_SYSTEM" --> BizSys
        Commit -- "FOLLOWS_UP" --> Project
    end

    subgraph L2["2. 行业领域本体 (domain.*)"]
        DConcept["DomainConcept (行业概念/工种/黑话)"]
        DRule["DomainRule (行业法规/基准标准)"]
        DStage["DomainStage (行业标准生命周期)"]
        DConcept -- "IS_A / ALIAS_OF" --> DConcept
        DRule -- "GOVERNS" --> DConcept
    end

    subgraph L4["4. 经验记忆库 (Case + Playbook 情境法则卡)"]
        Exp["Experience 卡片<br/>When(触发) / Do(做法) / Why(原因) / Boundary(边界) / Evidence(案例)"]
    end

    Person -- "OWNS / STAKEHOLDER_OF" --> Project
    Person -- "EXPERT_IN" --> DConcept
    BizRule -- "EXTENDS / OVERRIDES (特化覆盖)" --> DRule
    BizLine -- "IN_DOMAIN" --> DConcept

    Exp -. "ANCHORED_TO (单点或跨层组合挂载)" .-> Person
    Exp -. "ANCHORED_TO" .-> Project
    Exp -. "ANCHORED_TO" .-> BizRule
    Exp -. "ANCHORED_TO" .-> DConcept
```

### 2.2 「窄骨架 + 宽载荷」设计原则（Thin Ontology, Fat Payload）

为了避免传统本体把细节拆成几十个死板布尔字段导致 LLM 填不准、丢语境、频繁改表，所有 Ontology 节点严格遵循 **“窄骨架给 Neo4j 建索引与连边，宽载荷给 LLM 读自然语言细节”**：

1. **用户画像本体（`person.*`）**：
   - **节点标签**：`:LtmNode:EntityNode:Self`、`:LtmNode:EntityNode:Person`、`:LtmNode:EntityNode:OrgGroup`
   - **窄骨架**：`node_id`, `layer="person"`, `scope_id`, `canonical_name`, `aliases[]`, `aliases_text`, `role_title`, `relation_to_self`, `rigidity`, `confidence`, `validity`, `embedding[]`
   - **宽载荷（`summary_md`）**：沟通与决策风格、审批/职责边界、雷区禁忌、近期关注点。
2. **行业领域本体（`domain.*`）**：
   - **节点标签**：`:LtmNode:EntityNode:DomainConcept`、`:LtmNode:EntityNode:DomainRule`、`:LtmNode:EntityNode:DomainStage`
   - **窄骨架**：`node_id`, `layer="domain"`, `scope_id`（行业包 ID）, `canonical_name`, `aliases[]`, `aliases_text`, `category`, `rigidity`, `version`, `validity`, `embedding[]`
   - **宽载荷（`summary_md`）**：行业定义、法规口径、市场参考基准范围（如工种别名与合理单价区间）。
3. **公司/个人业务本体（`business.*`）**：
   - **节点标签**：`:LtmNode:EntityNode:BusinessLine`、`:BusinessRule`、`:BusinessSystem`、`:Project`、`:Decision`、`:Episode`、`:Commitment`（以及自生长孵化期兜底标签 `:CandidateEntity`）
   - **窄骨架**：`node_id`, `layer="business"`, `scope_id`, `canonical_name`, `aliases[]`, `aliases_text`, `status`（`PLANNING | IN_PROGRESS | BLOCKED | CLOSED`）, `validity`（`ACTIVE | SUPERSEDED | ARCHIVED`）, `rigidity`, `deadline / occurred_at`, `embedding[]`
   - **宽载荷（`summary_md`）**：自有审批流/异常阈值、系统取数口径、项目背景、决策参数与取舍原因。
4. **经验记忆卡（`:LtmNode:Experience`，独立非僵化形态）**：
   - **5 核心槽位**：
     - `trigger_when`：**触发情境**（什么信号/困境下该想起它）
     - `action_do`：**做法与避坑**（推荐动作 / 严禁动作）
     - `reason_why`：**底层原因**（支撑 LLM 举一反三）
     - `boundary`：**适用边界**（何时不适用，防教条）
     - `evidence_cases_json`：**支撑案例列表**（`[{session_id, date, brief}]`）+ `verified_count`（验证有效次数）
   - **贯通方式**：通过 `(:Experience)-[:ANCHORED_TO {role: "PRIMARY"|"CONTEXT"}]->(:EntityNode)` 精准“钉”在三大本体的单个节点或**跨层组合节点**上（例如同时钉在 `@person:张总` + `@business:月报审批`）。

---

## 三、 纯 Neo4j 5.x 单库一体化存储架构

### 3.1 为什么暂用纯 Neo4j 5.x 单库？

长期记忆模块**不引入 Qdrant 双写、不依赖 MySQL 建表**，全部收口到 **Neo4j 5.x 单库**：
1. **零双写同步成本、强 ACID 事务**：节点属性更新 + 关系边建立 + 向量写入 + 审计留痕在**同一个 Neo4j 事务**内原子提交，彻底杜绝跨库脏数据；
2. **原生三合一检索引擎**：
   - **原生 HNSW 向量索引**（Neo4j 5.x `VECTOR INDEX`，直接支持本地 `model-service` 的 `bge-m3` 1024 维余弦检索）；
   - **原生 Lucene 全文索引**（`FULLTEXT INDEX`，替代外部 BM25 做关键词/别名模糊召回）；
   - **原生免索引邻接（Index-Free Adjacency）**（顺物理指针 $O(1)$ 遍历 1~4 跳关系，双向 BFS 毫秒级求双起点最短路径）；
3. **一条 Cypher 跑完“向量找起点 + 多跳找关联 + 经验卡交集”**，无需跨库 ID 映射与多次网络往返。

> **离线/桌面导出降级策略**：插件底层封装极薄的 `LtmStore` 接口。接入 `agent-wokplat` 平台时走 **Neo4j 5.x**；若打包为独立 DSH `.tgz` 插件导出到无 Neo4j 环境的桌面端时，自动降级为 `ctx.storage` JSON + 本地内存图邻接表 + 256 维 FNV-1a 哈希向量，保证插件 100% 可移植。

### 3.2 `docker-compose.yml` 新增 Neo4j 服务配置

```yaml
  neo4j:
    image: neo4j:5.26-community
    container_name: agent-wokplat-neo4j
    restart: unless-stopped
    environment:
      NEO4J_AUTH: ${NEO4J_USER:-neo4j}/${NEO4J_PASSWORD:-aws_neo4j_7k4m8x}
      NEO4J_PLUGINS: '["apoc"]'
      NEO4J_server_memory_heap_initial__size: 512m
      NEO4J_server_memory_heap_max__size: 1G
      NEO4J_server_memory_pagecache_size: 512m
    ports:
      - "${NEO4J_HTTP_PORT:-27474}:7474"
      - "${NEO4J_BOLT_PORT:-27687}:7687"
    volumes:
      - neo4j_data:/data
    healthcheck:
      test: ["CMD-SHELL", "cypher-shell -u ${NEO4J_USER:-neo4j} -p ${NEO4J_PASSWORD:-aws_neo4j_7k4m8x} 'RETURN 1' || exit 1"]
      interval: 10s
      timeout: 5s
      retries: 20
```

### 3.3 Neo4j 内置系统治理节点（取代外部关系表）

除了业务记忆节点（`:EntityNode` / `:Experience`），元配置、自生长蓄水池与审计日志同样以轻量节点存入 Neo4j，实现单库完全自闭环：

- **`:LtmSchema`（本体蓝图与行业包注册节点）**：存 `pack_key`、`layer`、`version`、`extends_pack`、`allowed_labels[]`、`allowed_rels[]`、`governance_json`、`enabled`、`updated_at`；
- **`:SchemaProposal`（本体自我生长候选蓄水池节点）**：存 `proposal_id`、`layer`、`kind`（`NODE_LABEL | REL_TYPE | FIELD`）、`proposed_name`、`description`、`hit_sessions[]`、`instance_count`、`sample_node_ids[]`、`risk_level`（`L1 | L2 | L3`）、`status`（`INCUBATING | PENDING_APPROVAL | APPROVED | REJECTED`）、`embedding[]`；
- **`:LtmAuditLog`（演化审计与回滚快照节点）**：存 `audit_id`、`scope_id`、`op_type`（`UPSERT | SUPERSEDE | MERGE | PROMOTE | SCHEMA_EVOLVE | DELETE`）、`target_node_id`、`before_json`、`after_json`、`reason`、`source_session_id`、`created_at`。

### 3.4 Neo4j 约束、Range / Fulltext / Vector 索引完整 DDL

```cypher
// ── 1. 唯一主键约束 ──
CREATE CONSTRAINT ltm_node_id_unique IF NOT EXISTS
FOR (n:LtmNode) REQUIRE n.node_id IS UNIQUE;

CREATE CONSTRAINT ltm_schema_key_unique IF NOT EXISTS
FOR (s:LtmSchema) REQUIRE s.pack_key IS UNIQUE;

CREATE CONSTRAINT ltm_proposal_id_unique IF NOT EXISTS
FOR (p:SchemaProposal) REQUIRE p.proposal_id IS UNIQUE;

CREATE CONSTRAINT ltm_audit_id_unique IF NOT EXISTS
FOR (a:LtmAuditLog) REQUIRE a.audit_id IS UNIQUE;

// ── 2. 高频 Range 索引（作用域、有效性、硬规则、经验验证次数）──
CREATE INDEX ltm_scope_layer_valid IF NOT EXISTS
FOR (n:LtmNode) ON (n.layer, n.scope_id, n.validity);

CREATE INDEX ltm_canonical_name IF NOT EXISTS
FOR (n:EntityNode) ON (n.scope_id, n.canonical_name);

CREATE INDEX ltm_rigidity_idx IF NOT EXISTS
FOR (n:LtmNode) ON (n.scope_id, n.rigidity, n.validity);

CREATE INDEX ltm_exp_status IF NOT EXISTS
FOR (e:Experience) ON (e.scope_id, e.status, e.verified_count);

CREATE INDEX ltm_candidate_type IF NOT EXISTS
FOR (c:CandidateEntity) ON (c.scope_id, c.proposed_type);

// ── 3. 原生 Lucene 全文索引（替代外部 BM25，支持别名与摘要关键词召回）──
CREATE FULLTEXT INDEX ltm_entity_fulltext_idx IF NOT EXISTS
FOR (n:EntityNode) ON EACH [n.canonical_name, n.aliases_text, n.summary_md];

CREATE FULLTEXT INDEX ltm_experience_fulltext_idx IF NOT EXISTS
FOR (e:Experience) ON EACH [e.title, e.trigger_when, e.action_do];

// ── 4. 原生 HNSW 向量索引（复用本地 bge-m3 1024 维余弦相似度）──
// 实体节点：向量化 canonical_name + aliases + summary_md
CREATE VECTOR INDEX ltm_entity_vec_idx IF NOT EXISTS
FOR (n:EntityNode) ON (n.embedding)
OPTIONS {indexConfig: {
  `vector.dimensions`: 1024,
  `vector.similarity_function`: 'cosine'
}};

// 经验卡节点：重点向量化 trigger_when(触发情境) + title，精准匹配当前困境
CREATE VECTOR INDEX ltm_experience_vec_idx IF NOT EXISTS
FOR (e:Experience) ON (e.embedding)
OPTIONS {indexConfig: {
  `vector.dimensions`: 1024,
  `vector.similarity_function`: 'cosine'
}};
```

> **Neo4j 原生向量过滤最佳实践**：Neo4j 5.x 社区版向量索引为“先 HNSW 召回 Top-K 再过滤 `WHERE`”。在多用户/多业务作用域下，查询时统一将 HNSW 候选数放大为 `topK * 4`（例如需要 Top-5 则查 Top-20），再在 `WHERE` 中按 `node.scope_id IN $allowed_scopes AND node.validity = 'ACTIVE'` 过滤，最后用本地 `bge-reranker-large` 精排，即可在零额外向量库的前提下保证高召回率。

---

## 四、 信息串联与写入流水线（写入期“织网”）

```mermaid
flowchart LR
    C1["通道1: 行业包YAML / 公司SOP离线导入"] --> CON
    C2["通道2: STM 归档 ACTIVE 主题异步蒸馏"] --> CON
    C3["通道3: 显式记忆指令/工具 (<1ms轻钩子)"] --> CON

    subgraph CON["Consolidator 归并裁决引擎"]
        ER["1. 三级实体消歧<br/>别名表 → Neo4j向量近邻 → LLM判重"]
        SUB["2. 局部子图提示建边<br/>(仅限已有1跳邻居+新节点+白名单边)"]
        GOV["3. 本体治理与蓄水池分流<br/>UPSERT / SUPERSEDE / APPEND / CandidateEntity"]
        ER --> SUB --> GOV
    end

    GOV --> NEO["Neo4j 单库原子事务写入<br/>(节点 + 关系边 + embedding + LtmAuditLog)"]
    NEO -. "后台睡眠整理<br/>(离线聚类补边 + 经验反哺 + 蓄水池转正评估)" .-> CON
```

### 4.1 三通道写入来源

1. **通道 1（行业包 & 公司骨架离线导入）**：
   - 将行业规范、现有 `skills/*/references/*.md`（如工种别名/单价标准）、公司 SOP、`pmo_members` 转化为标准 YAML/JSON，经 Pydantic Schema 校验与人工预览后批量写入 Neo4j（同步写入 `:LtmSchema` 注册节点）。
2. **通道 2（STM 归档异步蒸馏）**：
   - 当 `memory_short_term` 触发水位线归档或会话空闲超过阈值时，仅把 `validity = ACTIVE` 的主题摘要及关键轮次送给轻量 LLM（如 `MiniMax-M3.1-Flash`），按当前生效的 `:LtmSchema` 抽取增量对象、关系边、候选经验卡及潜在的新模式提议。
3. **通道 3（显式即时写入）**：
   - 每轮 `agent/after-llm` 跑 `<1ms` 正则轻钩子（命中“记住以后/以后都/记一下/忘掉之前说的”等）或主 LLM 主动调用 `remember_memory` / `forget_memory`，立即写入 `rigidity = HARD`、`confidence = 1.0` 的高优先级记忆。

### 4.2 写入期 4 大“织网”机制（防分裂、防幻觉、防污染）

1. **三级实体消歧漏斗（Entity Resolution）**：
   - 别名精确匹配（`<1ms`，如“三哥”直接命中 `@person:张三`）→ Neo4j `ltm_entity_vec_idx` 搜同 `layer + scope_id + label` 近邻 Top-3（相似度 `>= 0.78`）→ 轻量 LLM 判重；确认同一实体则把新称呼追加至 `aliases` 并复用原 `node_id`。
2. **局部子图提示建边（Local Subgraph Prompting）**：
   - 抽取关系边前，先查 Neo4j 拉出本次命中实体及其 **1 跳老邻居**（约 10~20 个节点）作为“候选连接池”放进 Prompt；**强制约束 LLM 只能使用连接池内已有 `node_id` 或本次新建 ID，且边类型必须在 `:LtmSchema` 白名单内**（若超出白名单，只能以通用兜底边 `:RELATES_TO {proposed_rel: "..."}` 入蓄水池）。
3. **确定性规则自动桥接（0 LLM 成本）**：
   - 业务层新概念若命中已挂载行业包术语/别名词典，代码自动建 `(:BusinessRule)-[:EXTENDS]->(:DomainRule)` 或 `[:SPECIALIZES]` 桥接边；
   - 同项目下新决策推翻旧决策时，在同一事务内建 `(:Decision {v2})-[:SUPERSEDES]->(:Decision {v1})` 并将旧节点置为 `validity = 'SUPERSEDED'`。
4. **后台“睡眠整理”与经验反哺晋升（Sleep-Time Consolidation）**：
   - 定时低峰任务利用 `ltm_entity_vec_idx` 扫描近期新增的 `Episode / Decision`，寻找**向量相似度 > 0.82 但尚无连边**的节点对，由 LLM 复核是否补连 `RELATES_TO` 或提炼为新 `Experience` 卡片；
   - **反哺晋升闭环**：当某张 `Experience` 卡片 `verified_count >= 3` 时，触发晋升提议（在白盒界面待用户一键确认）：
     - 钉在 `:Person` 上 → 固化进该人物画像的稳定沟通偏好；
     - 钉在 `:Business*` 上 → 晋升为 `:BusinessRule`（公司标准 SOP/红线）；
     - 普适行业规律 → 提议沉淀入 `:DomainConcept / :DomainRule`。

---

## 五、 本体自我生长与防盲目拓展治理规范（Self-Evolving Ontology）

为了使 Ontology 能随着对话自然演进、同时杜绝 LLM 乱造近义词标签（如同时长出 `:Client`、`:Customer`、`:甲方`）导致图谱熵增失控，严格区分 **实例层生长**（已有类型下自动新增节点）与 **模式层生长**（新增实体大类/关系类型/窄骨架字段），模式层生长必须走 **「蓄水池孵化 → 5 条硬规则门禁 → 分级转正 → 定期瘦身」** 闭环。

### 5.1 蓄水池孵化机制（严禁单轮冲动建类）

对话中当 LLM 发现现有 `:LtmSchema` 装不下的新概念（例如业务中开始频繁讨论“分包合同”或“担保关系”）时：
1. **数据先兜底落库，绝不丢信息**：
   - 新实体先以兜底标签 `:LtmNode:EntityNode:CandidateEntity` 落库，记录属性 `proposed_type: "Contract"`；
   - 新关系先以通用兜底边 `:RELATES_TO {proposed_rel: "GUARANTEES"}` 落库；
2. **写入候选蓄水池（`:SchemaProposal`）**：
   - 累加记录该提议出现过的独立会话列表 `hit_sessions[]`、涉及实例数 `instance_count`、典型样本节点 ID 与 LLM 提出的描述；
3. **达标后无缝转正升级**：
   - 通过全部 5 条硬规则并获批后，更新 `:LtmSchema` 白名单，并在 Neo4j 内用一条原子语句将历史候选节点无缝升级为正式本体节点：
     ```cypher
     MATCH (n:CandidateEntity {scope_id: $scope_id, proposed_type: $type_name})
     CALL apoc.create.addLabels(n, [$type_name]) YIELD node
     REMOVE node:CandidateEntity, node.proposed_type
     RETURN count(node) AS upgraded_count
     ```

### 5.2 防盲目拓展的「5 条硬规则（Expansion Guardrails）」

后台评估 `:SchemaProposal` 能否转正时，必须**同时通过以下 5 道硬门禁**：

| 规则 | 核心约束 | 工程判定逻辑 |
| :--- | :--- | :--- |
| **规则 1：跨会话复现阈值** *(防一次性偶发词)* | 绝不为偶发名词建类 | 必须在 **`>= 3` 个不同会话** 中出现，且累计产生 **`>= 5` 个独立实例**，否则永久留在宽载荷 `summary_md` 或候选池内 |
| **规则 2：语义正交与近义词拦截** *(防同义分裂)* | 绝不造重复标签 | 用 `bge-m3` 计算新提议描述与现有全部类型的余弦相似度；若 **`> 0.80`**，交轻量 LLM 判重——若与已有类型等价（如 `:Customer` vs `:OrgGroup(client)`），直接驳回并改为补充别名/枚举值 |
| **规则 3：独立价值双拷问** *(防过度建模)* | 必须有结构化收益 | 裁判 LLM 核验，**至少满足一条**才放行：① 拥有**独立的状态机/治理策略**（如合同有草拟/生效/到期）；② 存在**高频多跳关联查询需求**（如 `项目 → 合同 → 发票`）。否则一律打回宽载荷 `summary_md` |
| **规则 4：分层权限与总量熔断** *(防越权膨胀)* | 按层设权、设天花板 | • **`business.*`**：允许按规则生长，单作用域硬上限 **≤ 20 个实体类型、≤ 25 个关系类型**，每周自动提议上限 ≤ 2 个；<br>• **`person.*`**：节点大类锁死（`Self/Person/OrgGroup`），**禁止新增节点大类**，仅允许拓展关系边；<br>• **`domain.*`**：跨公司共享底座，**严禁对话自动改写**，必须人工审批 |
| **规则 5：L1 / L2 / L3 分级生效** *(人机协同)* | 低风险自动、中高风险确认 | • **L1 低风险**（新增别名、枚举值、弱关系）：通过规则 1~4 后**自动生效** + 写 `:LtmAuditLog`（可一键回滚）；<br>• **L2 中风险**（业务层新增实体大类或强关系边）：在插件白盒面板生成**「本体进化提议卡」**，用户一键批准后生效并自动回填历史节点；<br>• **L3 高风险**（修改行业领域本体、合并/废弃已有类型）：强制人工审批 |

### 5.3 配套机制：周期性瘦身与合并（Pruning & Merging）

在后台“睡眠整理”任务中同步执行防熵增剪枝：
1. **冷门休眠**：某自生长出的类型连续 **60 天零召回且零新增实例**，自动在 `:LtmSchema` 中标为 `DEPRECATED`（从 LLM 抽取 Prompt 中移除以减轻提示词负担，历史图节点原样保留可溯源）；
2. **重叠合并**：定期检测长期高度共现且载荷语义重叠的两个类型，向用户提议合并，经批准后批量重打标签并写审计日志。

---

## 六、 LLM 语义驱动的多跳召回与贯通流水线（召回期“串珠”）

摒弃“机械提取用户原话关键词硬塞模板”的脆弱做法，采用 **「Zone B 轻量本体目录导航 → 主 LLM 语义分析选实体填模板 → Neo4j 单库安全预编译模板查询 → LLM 语义剪枝接力深挖」** 闭环。

### 6.1 Zone B 轻量导航目录与常驻硬规则

每次 `agent/pre-step`（不调用 LLM，纯 Neo4j 索引读取 `< 5ms`），向 Zone B 注入 ≤ 600 tk 的静态导航块（低频变更，保护 Prompt KV Cache）：

```markdown
### 长期记忆红线与本体导航目录
【常驻硬准则 (HARD)】
- [个人准则] 代码修改必须附带类型注解；涉及删库/破坏性变更前必须二次确认。
- [公司红线] 劳务工资核查单日薪资超过行业基准 1.3 倍必须标红预警。

【活跃本体坐标目录（需要详情、关联关系或避坑经验时，请先语义分析消除指代，再调用 recall_ontology_memory）】
- 人物(Person): 张总(商务审批), 老李(前端负责), 王工(贵阳项目经理)
- 在跑业务(Business): 贵阳工地工资核查, 订单服务TiDB重构, 12月劳务月报审批
- 已挂载行业(Domain): 建筑劳务与工资保障(construction_labor)
```

### 6.2 主 LLM 自主选实体调工具：`recall_ontology_memory`

主 LLM 收到用户消息后，先结合对话上下文**消解指代（“他”→“张总”，“上次那个事”→“贵阳工地核查”）并洞察隐含需求**；普通闲聊直接跳过（0 延迟），需要记忆时自主挑选实体和模板参数调用工具：

```json
{
  "name": "recall_ontology_memory",
  "description": "基于三大本体（用户画像/行业领域/公司业务）与经验记忆库执行多跳关联检索。请先结合上下文消除指代，再选择目标实体与查询模板。",
  "parameters": {
    "type": "object",
    "properties": {
      "entities": {
        "type": "array",
        "items": { "type": "string" },
        "description": "语义分析后选定的 1~4 个目标实体名或 ID（如 ['张总', '贵阳工地工资核查']）。"
      },
      "template": {
        "type": "string",
        "enum": ["entity_neighborhood", "bridge_entities", "domain_hierarchy", "experience_search"],
        "description": "查询模板：单/多实体周边与经验(1-2跳) | 双实体隐藏桥梁(<=3跳) | 行业规则垂直溯源(<=4跳) | 纯情境经验检索。"
      },
      "intent_query": {
        "type": "string",
        "description": "可选，当前面临的具体问题或困境描述，用于 Neo4j 原生向量兜底与匹配经验卡的 When 触发条件。"
      },
      "max_hops": {
        "type": "integer",
        "description": "单次物理跳数上限（常规 1~2，桥接最多 3，继承溯源最多 4）。"
      },
      "include_superseded": {
        "type": "boolean",
        "description": "是否包含已废弃旧决策（仅在用户明确溯源历史方案时设为 true，默认 false）。"
      }
    }
  }
}
```

### 6.3 四大预编译安全 Cypher 模板（Neo4j 单库一体化执行）

后端绝不让 LLM 在日常召回中裸写 Cypher，而是将 LLM 选出的实体（经别名/向量解析为 `node_id`）填入 4 套预编译参数化安全模板：

1. **模板 1：`entity_neighborhood`（常规扩散，默认 1 跳、最多 2 跳 + 交集经验卡提取）**
   ```cypher
   // 1a. 1~2 跳免索引邻接扩散
   MATCH (seed:EntityNode)
   WHERE seed.node_id IN $seed_ids AND seed.validity = 'ACTIVE'
   OPTIONAL MATCH p = (seed)-[r*1..2]-(nbr:EntityNode)
   WHERE ALL(n IN nodes(p) WHERE n.validity = 'ACTIVE' AND n.scope_id IN $allowed_scopes)
     AND ALL(rel IN relationships(p) WHERE rel.validity = 'ACTIVE' AND type(rel) <> 'SUPERSEDES')
   RETURN seed, p LIMIT 40
   ```
   ```cypher
   // 1b. 同步摘取钉在命中实体（尤其是多实体交集）上的经验卡
   MATCH (exp:Experience)-[:ANCHORED_TO]->(e:EntityNode)
   WHERE e.node_id IN $seed_ids AND exp.status = 'ACTIVE' AND exp.scope_id IN $allowed_scopes
   WITH exp, collect(e.canonical_name) AS hit_anchors, count(DISTINCT e) AS anchor_hits
   ORDER BY anchor_hits DESC, exp.verified_count DESC
   RETURN exp, hit_anchors, anchor_hits LIMIT 8
   ```
2. **模板 2：`bridge_entities`（双起点最短路径桥接，双向 BFS，硬上限 ≤ 3 跳）**
   ```cypher
   MATCH (a:EntityNode {node_id: $src_id}), (b:EntityNode {node_id: $dst_id})
   MATCH p = shortestPath((a)-[r*1..3]-(b))
   WHERE ALL(n IN nodes(p) WHERE n.validity = 'ACTIVE' AND n.scope_id IN $allowed_scopes)
   RETURN p LIMIT 5
   ```
3. **模板 3：`domain_hierarchy`（垂直继承与行业规则溯源，单向树收敛，硬上限 ≤ 4 跳）**
   ```cypher
   MATCH (seed:EntityNode {node_id: $seed_id})
   OPTIONAL MATCH p = (seed)-[:EXTENDS|SPECIALIZES|IS_A|IN_DOMAIN*1..4]->(anc:EntityNode)
   OPTIONAL MATCH (rule:EntityNode)-[:GOVERNS|CONSTRAINED_BY]-(anc)
   WHERE rule.validity = 'ACTIVE' AND rule.scope_id IN $allowed_scopes
   RETURN p, collect(DISTINCT rule) AS inherited_rules LIMIT 20
   ```
4. **模板 4：`experience_search`（单条 Cypher 完成 Neo4j 原生向量召回 + 本体锚点背景回查）**
   ```cypher
   CALL db.index.vector.queryNodes('ltm_experience_vec_idx', $top_k_expanded, $query_embedding)
   YIELD node AS exp, score
   WHERE exp.status = 'ACTIVE' AND exp.scope_id IN $allowed_scopes AND score >= $min_score
   OPTIONAL MATCH (exp)-[:ANCHORED_TO]->(anchor:EntityNode)
   WHERE anchor.validity = 'ACTIVE'
   RETURN exp, score, collect({id: anchor.node_id, name: anchor.canonical_name, layer: anchor.layer}) AS anchors
   ORDER BY score DESC LIMIT 8
   ```

### 6.4 多轮 LLM 语义接力与防爆炸护栏

- **突破单次 2 跳限制**：遇到跨 4~6 跳的深度推理时，主 LLM 先查第 1 次（1~2 跳），从返回结果中**语义剪枝锁定 1 个关键中间线索**，再发起第 2 次工具调用顺藤摸瓜。
- **双保险护栏**：
  1. **单次返回上限**：按综合分 $\text{Score} = \text{SeedScore} \times \text{EdgeWeight} \times \frac{1}{\text{Hop}^{1.5}} \times \text{Confidence} \times \text{TimeDecay}$ 排序剪枝（双起点交集 `× 1.5`，`HARD` 规则不衰减），硬截断 ≤ 15 个节点 + ≤ 8 张经验卡（≤ 2000 tk）；
  2. **单轮深挖上限**：同一用户轮次最多允许调用 `recall_ontology_memory` **3 次**，重复参数直接去重短路，防止死循环。

### 6.5 路径化叙事渲染（注入 Zone D，阅后即焚）

召回结果不以平铺碎片返回，而是**显式保留串联路径**渲染进 Zone D：

```markdown
【长期记忆串联简报（Zone D 临时挂载，阅后卸载）】
1. 业务现状与行业规则链：
   - [贵阳工地工资核查 (Project)] ──(CONSTRAINED_BY)──► [本公司异常日薪红线: 超基准1.3倍预警 (BusinessRule)]
     └──(EXTENDS)──► [建筑劳务工种单价基准 (DomainRule · construction_labor)]
2. 干系人与双起点交集：
   - [贵阳工地工资核查] ◄──(STAKEHOLDER_OF)── [张总 (Person)]：偏好首页先看高风险汇总表，反感冗长铺垫
   - ★交集待办：[OPEN] 张总上周要求本月报告附带分包商明细（截止：2026-12-20）
3. 命中经验卡（★ 跨层坐标交集触发）：
   - [经验卡 · 钉在: @张总 + @12月劳务月报审批] 月报一次过审要点
     * When: 向张总提交月度劳务核查报告前
     * Do: 将分包商异常明细表直接附在正文第 2 页，并标注核查口径
     * Why: 张总习惯先核对分包明细再看结论，缺失会直接打回重做（已验证 3 次）
```

---

## 七、 DSH Cordis 插件化集成架构

### 7.1 模块分工与目录布局

| 组件层级 | 文件位置 | 职责 |
| :--- | :--- | :--- |
| **Plugin Bundle (Node)** | `plugins/memory_long_term/` | 标准 DSH Cordis Bundle：`plugin.json`、`index.js`（`agent/pre-step`、`agent/after-llm`、`systemPrompt.section`、`ctx.tools.register`、`commands`、`webServer` + `web` 白盒面板） |
| **后端 Neo4j 图谱引擎** | `backend/app/services/ltm_neo4j_store.py` | 封装 Neo4j Bolt 驱动、约束/Range/Fulltext/Vector 索引初始化、4 套安全 Cypher 模板、单事务写入与候选标签升级 |
| **后端核心编排服务** | `backend/app/services/ltm_service.py` | 统筹 `Neo4j + model-service (bge-m3 / bge-reranker-large) + LLM`：三级实体消歧、局部子图蒸馏、冲突裁决、本体自生长 5 规则评估、睡眠整理与经验晋升 |
| **后端 REST API** | `backend/app/routers/ltm_api.py` | 为插件和前端提供 `/api/ltm/directory`、`/api/ltm/recall`、`/api/ltm/ingest`、`/api/ltm/proposals`（进化提议审批）、`/api/ltm/packs/import` 等接口 |
| **基础设施编排** | `docker-compose.yml`、`backend/app/config.py` | 新增 `neo4j` 容器服务与 `AWS_NEO4J_URI / USER / PASSWORD` 环境变量配置 |

### 7.2 插件暴露的完整工具、指令与白盒界面

- **LLM 工具（`ctx.tools.register`）**：
  1. `recall_ontology_memory`：语义选实体 + 预编译安全 Cypher 模板查图与经验卡；
  2. `remember_memory`：用户显式要求记住偏好/规则/经验时立即入库；
  3. `forget_memory`：按实体或经验 ID 执行软删除/标记失效，写入 `:LtmAuditLog`；
  4. `analyze_memory_graph` *(默认关闭，可在插件配置按需开启)*：仅面向复杂统计分析的只读受限 Cypher 工具（强制 `READ ONLY` + 超时 3s + 跳数 ≤ 3 校验）。
- **斜杠快捷指令（`ctx.commands`）**：`/remember`、`/forget`、`/memory`。
- **白盒管理界面（`ctx.webServer` + `ctx.web`）**：
  - 5 个清晰视图：**「用户画像」/「行业领域包」/「公司业务图谱」/「经验法则卡」/「本体进化审批（蓄水池 & 经验晋升）」**；
  - 支持可视化浏览 Neo4j 关系网、手动增删改查、钉选 `HARD` 红线、一键批准/驳回本体拓展提议、一键回滚 `:LtmAuditLog` 快照、YAML 行业包导入/导出。

### 7.3 核心可配置项（`config_schema`，插件市场热生效）

| 配置项 | 默认值 | 说明 |
| :--- | :--- | :--- |
| `storage_mode` | `"platform_neo4j"` | `platform_neo4j`（连后端纯 Neo4j 5.x）或 `standalone_local`（离线导出降级本地存储） |
| `mounted_domain_packs` | `[]` | 当前 Agent 挂载的行业领域包 ID 列表（如 `["construction_labor", "software_pmo"]`） |
| `business_scope_id` | `"default"` | 所属公司/工作区业务作用域 ID |
| `directory_max_tokens` | `600` | Zone B 常驻硬规则 + 轻量本体目录 Token 上限 |
| `recall_max_tokens` | `2000` | 单次工具召回简报最大 Token 预算 |
| `default_max_hops` | `2` | 常规邻居模板最大物理跳数（上限 2） |
| `bridge_max_hops` | `3` | 双起点最短路径桥接最大跳数（上限 3） |
| `max_recalls_per_turn` | `3` | 单轮对话主 LLM 最多允许接力调用记忆工具次数 |
| `auto_distill_on_stm_archive` | `true` | 是否在 STM 水位线归档/会话空闲时自动触发异步蒸馏 |
| `promote_verify_threshold` | `3` | 经验卡验证达到多少次后触发反哺本体晋升提议 |
| `schema_evolve_min_sessions` | `3` | 本体自生长规则 1：候选类型转正最少跨会话数 |
| `schema_evolve_min_instances` | `5` | 本体自生长规则 1：候选类型转正最少独立实例数 |
| `schema_evolve_sim_block` | `0.80` | 本体自生长规则 2：近义词拦截余弦相似度阈值 |
| `schema_evolve_max_types` | `20` | 本体自生长规则 4：单作用域业务本体最大实体类型数上限 |

---

## 八、 分阶段实施路线图与验收标准

### Phase 1：纯 Neo4j 5.x 底座与核心召回闭环（MVP）
1. 在 `docker-compose.yml` 接入 `neo4j:5.26-community`（启用 APOC 插件），在 `config.py` 增加 Neo4j 连接配置；
2. 实现 `ltm_neo4j_store.py`（自动初始化唯一约束 + Range / Fulltext / HNSW Vector 索引 + 4 套预编译安全 Cypher 模板）与 `ltm_service.py`（接入本地 `bge-m3` / `bge-reranker-large` + 路径化渲染）；
3. 实现 `plugins/memory_long_term/` 基础插件壳（Zone B 目录注入 + `recall_ontology_memory` / `remember_memory` / `forget_memory` 工具）并与 `memory_short_term` 无槽位并行联调；
4. 编写首份行业领域包样板（如 `construction_labor.yaml` 或 `software_pmo.yaml`）完成离线导入验证。
- **验收标准**：纯 Neo4j 单库跑通图 + 向量 + 全文检索；新开会话中主 LLM 能消解指代，自主选实体调用工具，经 1~2 跳 + 交集经验卡拉出完整串联简报并在回答中准确体现；普通闲聊 0 次工具调用。

### Phase 2：自动织网、防污染演化与本体自我生长闭环
1. 打通 `memory_short_term` 归档回调事件 → 触发异步 LLM 蒸馏；
2. 上线 **Consolidator**：三级实体消歧漏斗 + 局部子图提示建边 + `UPSERT / SUPERSEDE / APPEND` 治理与 `:LtmAuditLog` 留痕；
3. 上线 **本体自我生长引擎**：`:CandidateEntity` / `:SchemaProposal` 蓄水池 + 5 条拓展硬规则门禁 + 批准后 `apoc` 自动升级存量节点；
4. 上线后台睡眠整理任务（离线近邻聚类补边 + 经验卡反哺晋升 + 60 天冷门类型休眠瘦身）。
- **验收标准**：连续多会话测试中，“老张/三哥/张总”准确归并至唯一 `:Person` 节点；业务新决策自动令旧决策置 `SUPERSEDED`；偶发名词不触发建类，跨 3 会话高频业务概念准确进入进化提议卡并支持一键转正。

### Phase 3：白盒可视化治理与离线可移植打包
1. 基于插件 `webServer` + `web` 上线五栏白盒管理面板（画像、行业包、业务图谱、经验卡、进化审批与审计回滚）；
2. 补齐 `standalone_local` 离线降级适配器，支持打包为标准 DSH `.tgz` 插件跨环境安装运行。
