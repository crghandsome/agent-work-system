# Agent 全量短期记忆（STM）插件系统完整设计方案

> **定位**：基于 `agent-wokplat` 平台标准 DSH Cordis 双运行时插件体系（`MemoryProvider` 扩展点，`key = "memory_short_term"`），实现「热温冷分层上下文 + 页码/章节两级主题索引表 + 全量原文无损持久化 + 方案推翻防污染四道防线 + 双模按需无损召回与阅后卸载」。
> 短期记忆与长期记忆按职责解耦：本方案先落地**单会话级短期记忆插件** `memory_short_term`，后期再独立实现**跨会话级长期记忆插件**。

---

## 一、 设计目标与核心定位

### 1.1 解决的三大核心痛点

1. **防压缩失真与幻觉**：上下文达到窗口阈值压缩后，早期对话中的精确字段名、参数数值、代码片段、报错栈丢失导致 LLM“变蠢”或瞎编——通过 **100% 原始对话无损持久化 + 索引目录导航 + 按需原文召回** 解决。
2. **连续与穿插对话的主题聚合**：多轮追问、省略指代以及 `A → B → A` 话题穿插若按单轮建索引会迅速撑爆窗口——通过 **高低水位异步/后置批量切分 + 确定性三级漏斗兜底 + 二维区间映射（**`spans`**）** 解决。
3. **旧方案被否定后的记忆污染**：早期产出的方案在后续对话中被推翻或局部修改参数，直接召回旧原文会误导模型采用作废设计——通过 **时序有效性状态机 + 否定词实时轻钩子 + 检索降权 + 出库封条与读旧必带新补丁** 四道防线解决。



### 1.2 与长期记忆插件的职责边界


| 维度        | 短期记忆插件（`memory_short_term`）               | 后期长期记忆插件（独立演进）                  |
| --------- | ----------------------------------------- | ------------------------------- |
| **隔离作用域** | 单会话级（`agent_scope` + `session_id`）        | 跨会话级（`agent_scope` / `user_id`） |
| **存储形态**  | **100% 原始对话流（Append-Only 无损）** + 动态主题目录索引 | 蒸馏提炼后的长期事实、用户偏好、禁忌规则            |
| **核心目标**  | 解决单次长任务/长对话推进中压缩丢失上下文细节与旧方案误用             | 解决跨天、新开会话后的个性化背景延续              |


---



## 二、 总体架构与运行时上下文四区布局



### 2.1 上下文窗口四区内存模型（Context Window Layout）

每次请求组装发给 LLM 的上下文严格划分为四个逻辑区：

```text
┌────────────────────────────────────────────────────────────────────────────┐
│ Zone A: 静态系统前缀区 (System Prompt + Skill 指令 + 工具定义)              │
│   - 会话期间固定不变，最大化命中大模型底层 Prompt KV Cache                   │
├────────────────────────────────────────────────────────────────────────────┤
│ Zone B: 短期记忆目录区 (全局主线槽 + 主题索引表 + 裁决铁律) [封顶 ≤ 3,000 tk]│
│   - B1. 全局主线状态槽 (Rolling State, ≤250 tk)：当前总目标与最新生效全局约束 │
│   - B2. 主题索引表 (Topic Index Table)：已归档主题的 ID、轮次区间、体量、    │
│         有效性状态(生效/局部修订/已废弃)、结论摘要、精确实体锚点词           │
│   - *平时每轮保持静态；仅在“水位线批量压缩”或“否定词插队钩子”触发时更新*     │
├────────────────────────────────────────────────────────────────────────────┤
│ Zone C: 近期活动原话区 (Hot Sliding Window) [动态维持在 8,000 ~ 24,000 tk]  │
│   - 尚未归档的最近 N 轮（至少保留最近 min_hot_turns=8 轮）原始问答对话      │
│   - 保证正在进行的当前话题零损耗、零延迟衔接                                │
├────────────────────────────────────────────────────────────────────────────┤
│ Zone D: 本轮临时召回挂载区 (Ephemeral Recall Buffer) [单次上限 4,000~8,000tk]│
│   - 本轮推理内调用 recall_short_term_memory 拉回的历史原始对话片段          │
│   - 阅后即焚：仅对本轮推理可见，本轮结束后仅记轻量 tool_digest，不滞留历史   │
└────────────────────────────────────────────────────────────────────────────┘
```



### 2.2 全生命周期数据流转图

```mermaid
flowchart TD
    U["用户发起新一轮对话"] --> PRE["agent/pre-step: 组装上下文 Zone A + Zone B(索引表) + Zone C(近期热窗口)"]
    PRE --> LLM["LLM 推理决策"]

    LLM -- "需核实早期细节" --> TOOL["调用 recall_short_term_memory"]
    TOOL --> ENGINE["双模召回引擎: 精确区间读取 / 混合检索(有效性降权)"]
    ENGINE --> WRAP["时序包装器: 注入已废弃警告头 / 自动拼接后续修订补丁轮"]
    WRAP -- "挂载至 Zone D (仅本轮可见)" --> LLM

    LLM -- "输出最终回答" --> POST["agent/after-llm: 1. 无损追加写入 turns 库 (递增 turn_seq)<br/>2. Zone D 召回原文卸载，仅写轻量 tool_digest"]
    POST --> HOOK{"命中否定/变更信号词?<br/>(耗时 < 1ms 正则轻钩子)"}

    HOOK -- "是" --> FAST["实时轻钩子插队刷新:<br/>立即标记受影响旧主题为 SUPERSEDED / PARTIAL_PATCHED / REVERT"]
    HOOK -- "否" --> WATER{"Zone C 未归档原文 ≥ 高水位<br/>(24,000 tk 或 28 轮)?"}
    FAST --> WATER

    WATER -- "否 (0额外开销)" --> DONE["本轮结束"]
    WATER -- "是 (批量归档)" --> BATCH["滑动窗口批量切分引擎 (保留低水位热原文)"]
    BATCH --> OPS["执行 7 大主题算子:<br/>新建/续写/回跳合并/超长拆卷/作废/打补丁/反悔恢复"]
    OPS --> COMMIT["原子更新 idx 索引表 & 推进 archived_watermark_seq"]
```



---



## 三、 存储模型设计（双运行时共享文件存储 & 逻辑映射）



### 3.1 插件化双运行时存储布局（`plugin-storage` 共享持久化）

为同时兼容本平台 **Node.js Cordis Sidecar (**`plugin-runtime`**)** 与 **Python 回退执行器 (**`builtin.py`**)** 以及导出至 DSH 桌面端独立运行，插件采用基于 `ctx.storage` 的双文件分离存储（按 `agentScope` 隔离目录、按安全截断后的 `sessionId` 分文件，确保索引读写零全量轮次 IO 负担）：

- 目录路径：`<ARTIFACTS_ROOT>/plugin-storage/<safe_segment(agentScope)>/memory_short_term/`
- 会话键切分规则：`session_key = "<agentScope>:<sessionId>"`（若无冒号，则 `agentScope = session_key or agent_id or "default"`, `sessionId = "default"`）；`sid_slug = safe_segment(sessionId)[:60]`（保证与 `cordis_kernel.js` 的 80 字符文件名前缀拼接规则 100% 字节一致）。

1. **索引与水位状态文件** `idx_<sid_slug>.json`：
  ```json
   {
     "version": 1,
     "session_key": "pmo-planner:sess_123",
     "last_turn_seq": 34,
     "archived_watermark_seq": 26,
     "compaction_gen": 2,
     "rolling_state": "正在推进订单服务重构：存储层已改定为 TiDB 单表，当前实现支付回调幂等逻辑。",
     "next_topic_num": 6,
     "topics": [
       {
         "topic_id": "T_01",
         "parent_topic_id": null,
         "title": "订单MySQL分16表初版方案",
         "spans": [[1, 8], [12, 15]],
         "turn_count": 12,
         "total_tokens": 3100,
         "summary": "原定按tenant_id分16表+雪花主键（已在#25轮被彻底否定作废）",
         "anchors": ["orders_00..15", "snowflake"],
         "archive_status": "CLOSED",
         "validity": "SUPERSEDED",
         "superseded_by": {"topic_id": "T_05", "turns": [25, 26], "reason": "改用TiDB单表"},
         "patches": [],
         "last_hit_seq": 15,
         "centroid_vec": [0.012, -0.043, "..."],
         "vec_model": "bge-m3",
         "created_ts": 1764748800,
         "updated_ts": 1764749500
       }
     ]
   }
  ```
2. **全量原始轮次文件** `turns_<sid_slug>.json`（Append-Only 不可变真相源，每个元素对应一轮交互）：
  ```json
   [
     {
       "turn_seq": 1,
       "user_content": "...",
       "assistant_content": "...",
       "tool_digest": [{"tool": "recall_short_term_memory", "args": {"topic_id": "T_02"}, "chars": 1820}],
       "token_count": 420,
       "topic_id": "T_01",
       "is_archived": true,
       "vec": [0.021, -0.015, "..."],
       "vec_model": "bge-m3",
       "ts": 1764748800
     }
   ]
  ```



### 3.2 关系型三表逻辑映射规范（后续可无缝平滑迁移至 MySQL）

若后续需要跨节点强并发或千万级会话检索，上述 JSON 结构可直接 1:1 映射为三张 MySQL 表：

- `stm_turns(id, session_id, turn_seq, user_content, assistant_content, tool_digest, token_count, topic_id, is_archived, embedding_json, created_at)`
- `stm_topics(id, session_id, topic_id, parent_topic_id, title, spans_json, turn_count, total_tokens, summary, anchors_json, archive_status, validity, superseded_by, patches_json, last_hit_seq, centroid_vec, created_at, updated_at)`
- `stm_session_state(session_id, last_turn_seq, archived_watermark_seq, rolling_state, compaction_gen, updated_at)`

---



## 四、 索引表专项设计（映射、双态字段、视图格式与生命周期）



### 4.1 「页码 ↔ 章节」两级映射机制

- **底层对话索引（页码** `turn_seq`**）**：每轮对话按 `#1, #2, #3...` 严格连续编号，是物理定位最小单位。
- **上层索引主键（章节** `topic_id` **+ 二维区间** `spans`**）**：索引表按主题建行（短编号 `T_01`, `T_02`, `T_02_p2`），通过 `spans: [[1, 8], [12, 15]]` 映射到底层轮次区间。
  - **连续同主题**：直接聚合成一条 `T_01`，无需每轮占用索引行；
  - **穿插回跳（**`A → B → A`**）**：中间插聊 `#9~#11` 归入 `T_02`，`#12~#15` 聊回 `T_01` 时不新建碎片主题，直接向 `T_01.spans` 追加 `[12, 15]`。



### 4.2 存储态与上下文视图态双态分离

- **进上下文给 LLM 看的字段（6 项）**：`topic_id`、`spans`、`total_tokens`（体量预警）、`validity`（含替代/补丁跳转路标）、`title`（≤18字）、`summary`（60~120字结论+否决项）、`anchors`（5~10个精确文件名/表名/参数值/错误码）。
- **留后台不进上下文的字段（4 项）**：`archive_status`（仅末尾 `OPEN` 标 `*延续中`*）、`parent_topic_id`、`last_hit_seq`（LRU 淘汰依据）、`centroid_vec`（向量质心）。



### 4.3 注入 Zone B 的紧凑槽位行渲染模板

弃用冗余的 JSON 与 Markdown 表格，采用极高信噪比的单行槽位格式，并内置**两条强制裁决与调取铁律**：

```markdown
### 会话短期记忆目录（全量历史原文已无损持久化）
【当前全局主线】正在推进订单服务重构：存储层已改定为 TiDB 单表方案，当前正在编写支付回调幂等逻辑。

【历史主题索引表】格式：[主题ID] 轮次区间 (原文体量) | 有效性状态与标题 | 核心结论摘要 | 关键锚点词
- [T_01] turns: 1-8, 12-15 (~3.1k tk) | ❌[已废弃 → 已被 T_05(#25-26) 替代] 订单MySQL分16表初版方案 | 原定按tenant_id分16表+雪花主键（已在#25轮被彻底否定作废） | 锚点: orders_00..15, snowflake
- [T_02] turns: 9-11 (~0.7k tk) | ✅[当前生效] 本地Docker端口冲突修复 | 宿主机3306占用，MySQL容器改映射至23307端口 | 锚点: docker-compose.yml, 23307
- [T_03] turns: 16-24 (~2.6k tk) | 🔄[局部修订 → 补丁见 #28] JWT双Token鉴权设计 | 定下双Token与SETNX并发锁（注：Access TTL已在#28轮由900s改为7200s） | 锚点: auth_guard.py, TTL=7200s, SETNX
- [T_05] turns: 25-27 (~1.2k tk) | ✅[当前生效] 订单改用TiDB单表方案 | 推翻T_01分表设计，定稿TiDB单表+AUTO_RANDOM主键 | 锚点: TiDB, AUTO_RANDOM, orders
- [T_06] turns: 29-34 (~2.2k tk) *延续中* | ✅[当前生效] 支付回调幂等防重入 | 设计基于pay_order_no唯一索引+状态机乐观锁方案 | 锚点: pay_callback.py, pay_order_no

【记忆裁决与调取铁律】
1. 时序裁决铁律：下方「近期活动原话」优先级最高 > 全局主线 > `✅[当前生效]`大轮次号索引 > 旧轮次记录。前后冲突时无条件以最新轮次为准；严禁采用标有 `❌[已废弃]` 的旧方案（除非用户明确要求回顾历史）。
2. 细节调取铁律：上方索引仅作目录导航，**严禁仅凭摘要脑补未写明的具体代码、字段清单、精确数值或报错原文**。凡涉及历史细节，必须先调用 `recall_short_term_memory` 核实原文！
```



### 4.4 索引表防膨胀四步动态演进（增、续、拆、折）

1. **增（Create）**：新议题分配递增短编码 `T_xx`。
2. **续（Append / Reopen）**：顺延末尾未封口的 `OPEN` 主题，或向回跳命中的老主题追加 `spans` 区间并合并去重 `anchors`。
3. **拆（Split 超长分卷）**：单个主题累计超过 `topic_split_tokens`（默认 `4,500`）或 `topic_split_turns`（默认 `15 轮`）时强制封卷为 `T_xx`，创建带 `parent_topic_id` 的同源续卷 `T_xx_p2`（`T_xx_p3`...），防止单次按 `topic_id` 召回拉爆上下文。
4. **折（LRU 二级冷门折叠）**：当活跃索引条目超过 `index_max_active_rows`（默认 `30 条`）时，按 `last_hit_seq` 选出最久未回跳、未召回的早期 `CLOSED` 主题，在上下文视图中折叠为一行二级汇总目录（底层存储原封不动保留，LLM 仍可按原 `T_xx` 精确调取）。

---



## 五、 连续对话「同主题判定与切分」双引擎设计



### 5.1 默认主引擎：高低双水位线批量切分（Batch 7-Operator Segmenter）

- **高低双水位触发器（保护 KV Cache、避免抖动）**：
  - **高水位触发线**：Zone C 未归档原文累计 `>= high_watermark_tokens (24,000)` 或 `>= high_watermark_turns (28 轮)` 时触发归档。
  - **低水位保留线**：保留尾部最近至少 `min_hot_turns (8 轮)` 且总 Token 满足 `low_watermark_tokens (8,000)` 的热对话留在 Zone C，将中间滑出的最早批次 `batch_turns` 送入切分器。
- **7 大原子切分演进算子**：


| 算子名称              | 适用场景                            | 执行动作                                        |
| ----------------- | ------------------------------- | ------------------------------------------- |
| `APPEND_OPEN`     | 批次开头轮次延续上批末尾的 `OPEN` 主题         | 合并扩展末尾主题 `spans`，刷新摘要、锚点与质心                 |
| `CREATE_TOPIC`    | 开启全新业务/技术议题                     | 将前序 `OPEN` 置为 `CLOSED`，新建 `ACTIVE` 主题       |
| `REOPEN_MERGE`    | `A → B → A` 穿插后聊回已有历史主题         | 向目标老主题追加 `spans` 区间，刷新 `last_hit_seq`       |
| `SPLIT_SUBTOPIC`  | 同一主题累计超 `15 轮` / `4,500 tokens` | 封口前卷，创建带 `parent_topic_id` 的续卷 `T_xx_p2`    |
| `SUPERSEDE_TOPIC` | 新对话彻底推翻某已有旧主题方案                 | 旧主题标 `SUPERSEDED` 并写 `superseded_by`，新建替代主题 |
| `PATCH_TOPIC`     | 保留旧主题主框架，局部改参数/约束               | 旧主题标 `PARTIAL_PATCHED`，追加 `patches` 并刷新锚点摘要 |
| `REVERT_TOPIC`    | 连环反悔，宣布退回早期某版已废弃旧方案             | 新方案标 `SUPERSEDED`，原旧主题重新激活恢复为 `ACTIVE`      |




### 5.2 确定性三级漏斗切分引擎（实时/离线安全兜底引擎）

当 LLM 切分不可用、关闭 `llm_segment` 或模型返回异常时，无缝切换至零依赖确定性三级漏斗引擎，保证归档水位线 100% 稳定推进。**严格安全边界：确定性兜底引擎仅负责无损的章节聚拢、新建与回跳分卷（所有主题保持** `ACTIVE`**），绝不通过规则匹配打任何** `SUPERSEDED` **/** `PARTIAL_PATCHED` **/** `REVERT` **状态标签**，防止 LLM 不可用时产生误伤风险：ioghuigu;io

1. **L1 话语特征强规则锁（**`< 1ms`**，解决指代省略）**：
  - 短句且含指代/承接前缀（`那|这|它|如果|刚才|上面|前面|继续|接着|再|还是|不对|报错|为什么|怎么会|按.*改`）且间隔 `Δt < 5 分钟` → 强锁归入当前主题；
  - 含显式转折词（`另外|顺便问|换个话题|换个问题|不说这个|新问题`）或 `Δt > 60 分钟` → 标记切分候选。
2. **L2 问答双边向量质心门控（复用本地** `bge-m3`**，离线自动降级 256 维 FNV-1a 哈希向量）**：
  - 使用 `问(前300字) + 答(前250字)` 双边拼接文本生成轮次向量 $V_t$；
  - 计算综合内聚分：$S_{\text{cohesion}} = 0.4 \cdot \cos(V_t, V_{t-1}) + 0.6 \cdot \cos(V_t, C_{\text{open}})$；
  - $S \ge 0.62$：归入当前主题并指数滑动更新质心 $C_{\text{open}} \leftarrow \text{norm}(0.75 C_{\text{open}} + 0.25 V_t)$；
  - $S < 0.36$：扫描已有历史主题质心，若 $\max_i \cos(V_t, C_i) \ge 0.68$ 且词项重合充足，则判定为 **回跳合并（**`REOPEN_MERGE`**）**，否则新建主题；
  - $0.36 \le S < 0.62$（灰区）：结合 2-gram 锚点重合度与 `bge-reranker-large` 交叉打分裁决是否延续或切分。

---



## 六、 方案推翻与防旧记忆污染「四道防线」闭环

1. **第一道防线（目录层拦截）**：Zone B 索引显式标明 `❌[已废弃 → 已被 T_05(#25-26) 替代]` 与 `🔄[局部修订 → 补丁见 #28]`，目录导航期即跳过作废方案。
2. **第二道防线（消灭未压缩时间差）**：**「时序裁决铁律」+「纯 LLM 否定词实时轻钩子（Negation Fast-Hook）」**：
  - 每轮 `agent/after-llm` 用 `< 1ms` 正则检测用户输入是否命中否定/变更词库（`作废|推翻|算了|否定|否决|不要之前|取消刚才|改用|换成|改成|改为|调成|调整为|重新定|放弃|改回|退回|恢复`），普通对话（约 95%）零开销放行；
  - 仅当命中触发词时唤醒轻量 LLM 裁判进行高风险语义裁决，**严禁任何规则匹配兜底打标签**：
    - 若 LLM 判定用户只是在回顾/提问旧方案或无冲突（返回 `action="NONE"`），**立即无操作退出**；
    - 若 LLM 不可用、超时或关闭 `llm_segment`，**同样直接静默跳过**，不做任何有风险的状态修改，完全交由「时序裁决铁律」（最近轮次优先级最高）兜底；
    - 仅当 LLM 明确判定推翻、局部修改或恢复并核验状态前置条件合法时，才执行对应更新：
      - 全盘推翻：`validity = SUPERSEDED`，写入 `superseded_by`（若新方案轮次尚未归档则暂标 `PENDING_HOT`，待下次批量归档时自动回填新 `topic_id`）；
      - 局部修改：`validity = PARTIAL_PATCHED`，追加 `patches` 记录并刷新摘要/锚点；
      - 反悔恢复：`REVERT` 将目标废弃主题重新恢复为 `ACTIVE`，把替代它的主题标为 `SUPERSEDED`。
3. **第三道防线（检索排序降权）**：走 `query` 混合检索时，相关性基础分乘以有效性权重：
  - `ACTIVE`：`× 1.0`；`PARTIAL_PATCHED`：`× 0.9`；`SUPERSEDED`：`× 0.2` **大幅沉底**（仅当 `query` 显式包含 `旧版|第一版|初版|废弃|作废|否决|之前为什么` 等溯源词时解除降权）。
4. **第四道防线（出库动态红牌封条 + 读旧必带新补丁）**：
  - 召回归属 `SUPERSEDED` 主题的轮次时，顶部强制包裹警告头：
   `🚨【严重时序警告：已废弃方案 (SUPERSEDED)】以下 #x~#y 轮原文方案已在第 #z 轮被否定作废...`
  - 召回归属 `PARTIAL_PATCHED` 主题的轮次时，底部强制追加其 `patches` 指向的所有后续修订轮次原文（`🔄【自动附带后续局部修订补丁（以此最新修改为准！）】`），确保 LLM 读到早期原文时必定同步拿到最新参数。

---



## 七、 按需无损召回工具与“阅后即焚”机制



### 7.1 工具定义：`recall_short_term_memory`

通过 Cordis `ctx.tools.register` 动态暴露（`session_key` 由运行时服务端自动注入绑定，不对 LLM 暴露）：

```json
{
  "name": "recall_short_term_memory",
  "description": "从当前会话的全量短期记忆库中无损调取历史对话原文。当需要核实早期对话的具体代码、字段约定、精确数值、报错栈或顺口提过的细节时必须调用。",
  "parameters": {
    "type": "object",
    "properties": {
      "topic_id": { "type": "string", "description": "按短期记忆索引表中的主题编号调取（如 'T_02'）。" },
      "turn_range": { "type": "string", "description": "可选，指定精确轮次区间（如 '9-14'、'12' 或超长轮分段 '12:offset=1500'）。" },
      "query": { "type": "string", "description": "可选，关键词或语义搜索词，用于在不确定主题或查找细枝末节时混合检索。" },
      "max_tokens": { "type": "integer", "description": "单次返回原文最大 Token 预算，默认 4000，硬上限 8000。" }
    }
  }
}
```



### 7.2 双路召回与 Zone D 阅后即焚

- **精确区间路**：按 `topic_id` / `turn_range` 顺序读取 `turns` 原文，超 `max_tokens` 按整轮边界分页并返回剩余区间提示；同时刷新主题 `last_hit_seq`。
- **混合检索兜底路**：计算 `2-gram/BM25` 词项重合与 `bge-m3`/哈希向量余弦的 RRF 融合分（可选叠加 `bge-reranker-large` 重排），乘以有效性权重，对 Top-3 命中轮次自动扩展 `±1` 邻域轮并去重合并返回。
- **阅后即焚（Ephemeral Eviction）**：ReAct 本轮推理中 `recall_short_term_memory` 返回的原文仅驻留当轮临时上下文（Zone D）；本轮结束后 `tool_digest` 仅保留调用参数与返回长度摘要，不把召回旧原文复制塞进后续热对话窗口；同一轮内重复相同参数的召回调用直接去重短路，杜绝死循环。

---



## 八、 平台集成架构（DSH Cordis 双运行时）


| 组件层级                     | 文件位置                                                                                                                                                                                                                                                | 职责                                                                                                           |
| ------------------------ | --------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- | ------------------------------------------------------------------------------------------------------------ |
| **Plugin Bundle (Node)** | `plugins/memory_short_term/`                                                                                                                                                                                                                        | 标准 DSH Cordis Bundle：`agent/pre-step`、`agent/after-llm`、`systemPrompt.section`、`recall_short_term_memory` 工具 |
| **Bundle 模板生成器**         | `backend/app/services/dsh_bundle.py`                                                                                                                                                                                                                | 渲染与持久化一致的 `memory_short_term` ESM 源码与元文件                                                                     |
| **Python 回退实现**          | `backend/app/plugins/builtin.py`                                                                                                                                                                                                                    | `ShortTermMemoryPlugin`（与 Node 共享 `plugin-storage/<scope>/memory_short_term/` 文件）                            |
| **Runtime & 工具桥接**       | `plugin-runtime/src/server.js`, `run_service.py`, `tool_registry.py`                                                                                                                                                                                | 透传 `history_input`、`hot_history`、`tool_digest` 与线程绑定 `session_key`                                           |
| **推理与对话入口**              | `agent_loop.py`, `orchestrator_service.py`, `api_full.py`, `web/index.html`                                                                                                                                                                         | 传递真实 `session_id`，消费 `hot_history` 替代硬截断，并接入智能对话与会话清理                                                        |
| **配置默认值**                | `high_watermark_tokens=24000`, `high_watermark_turns=28`, `low_watermark_tokens=8000`, `min_hot_turns=8`, `topic_split_tokens=4500`, `topic_split_turns=15`, `index_max_active_rows=30`, `recall_default_max_tokens=4000`, `superseded_weight=0.20` | 可通过插件市场实时修改热生效                                                                                               |


