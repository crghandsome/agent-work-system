# Agent 上下文 Zone D（当轮动态区）防爆压缩系统完整设计方案

> **定位**：作为 [《Agent 全量短期记忆（STM）插件系统完整设计方案》](./short-term-memory-design.md) 的配套姊妹篇，补齐运行时四区上下文模型（Zone A / B / C / D）中唯一面向**「当轮突发大输入与工具膨胀洪峰」**的防御与精读闭环。
> **核心铁律**：**「不超限零损耗直通；凡压缩必先旁路无损暂存；结构骨架驻留 D 区，局部原文按游标切片精读；ReAct 步间近清远淡 $O(1)$ 收敛」**。

---

## 一、 背景痛点与四区物理顺序校准（含 KV Cache 保护）

在四区上下文模型中，Zone A（静态系统指令与工具定义）、Zone B（`<= 3,000 tk` 记忆目录索引）和 Zone C（`8,000 ~ 24,000 tk` 近期滑动热窗口）的体积与增速均已通过高低水位机制受控；唯独 **Zone D（当轮动态输入与临时挂载区）** 面向不可预知的单轮突发数据，是当前最易在单次推理中直接撑爆模型上下文窗口、引发 `context_length_exceeded` 或注意力稀释的敞口。

### 1.1 Zone D 撑爆上下文的三大洪峰源头

1. **用户单次超长输入（Mega User Input）**：用户单轮一次性贴入数万行运行日志/Stacktrace、超大 JSON/SQL、或整份招标文件/合同正文。
2. **单次工具巨型返回（Mega Tool Observation）**：MCP 查询一次拉回数百条业务工单/明细、`skill_script` 输出长日志、知识库 RAG 拼接大段原文或子 Agent 委托返回万字报告。
3. **ReAct 单轮多步累加膨胀（Multi-Step Accumulation）**：即便单次工具输出不超过 4,000 tokens，一轮执行 4~8 步工具调用（多次 `recall_short_term_memory` + MCP + RAG），各步 `observation` 原文逐轮累加仍会在单轮内突破 30,000~60,000 tokens。

### 1.2 为什么拒绝“粗暴硬截断”与“前置 LLM 摘要”

| 方案 | 表面收益 | 致命缺陷 |
| :--- | :--- | :--- |
| **粗暴字符硬截断**（如 `[:2000]`） | 实现最简单 | 直接丢弃位于日志尾部的 `Caused by` 关键报错、JSON 后半截字段或粘贴文档末尾的用户真实提问，导致模型答非所问。 |
| **前置调用小模型做全文摘要** | 语义流畅度高 | ① 额外引入 1~3 秒首字延迟（TTFT 暴增）；② 摘要过程必然丢失精确字段名、数值、行号、ID 与报错码，直接诱发幻觉，违背 STM 无损溯源初衷。 |
| **本方案：旁路暂存 + 确定性结构压缩 + 游标精读** | **0 精度损失 + `< 5ms` 零延迟** | 未超限 100% 直通；超限时 `< 5ms` 确定性提炼结构骨架与坐标路标入 D 区，100% 原文暂存内存供模型按游标按需精读局部切片。 |

### 1.3 四区物理拼接校准（消除隐性翻倍与 KV Cache 击穿）

大模型底层的 **Prefix KV Cache（前缀缓存）** 遵循严格的「从首个 Token 起逐字匹配，前缀只要变动 1 个字符，其后所有 Token 缓存全部失效重算」规律。四区上下文的物理发送顺序必须严格遵守**变化频率由静到动（Zone A → B → C → D）**。

核查当前后端代码，存在两处会破坏缓存命中率与放大 Zone D 体积的物理拼接缺陷，需在落地 Zone D 压缩时一并校准：

1. **`backend/app/services/orchestrator_service.py`（`chat_stream` 第 793~795 行）**：
   - **现状**：将本轮动态产生的 `rag_block` 和 `tool_block` 拼在 `system` 字符串尾部，而 `stm_hist`（Zone C）放在 `msgs` 中排在 `system` 之后。每轮问答的 RAG 结果与工具结果都在变化，导致排在其后的整个 Zone C（8k~24k tokens 历史热对话）Prefix KV Cache 每轮 100% 失效重算。
   - **校准**：`system` 仅保留跨轮稳定的 `GENERAL_SYSTEM + _caps + zone_b`；`rag_block`、`tool_block` 与 `user_text` 统一收拢至 `msgs` 末尾作为物理边界纯净的 Zone D。

2. **`backend/app/services/agent_loop.py`（`run_agent_loop` 第 213、239~240 行）**：
   - **现状**：① `LOOP_SYSTEM` 模板内嵌入了 `{goal}`，且 `messages` 末尾又传入一次 `goal`，当用户输入超长内容时，输入文本在请求中**直接翻倍**；② 第 239~240 行把本轮动态获取的 `plugin_context`（含本轮 RAG 检索片段、意图识别等）拼接在 `full_system`（`identity` + `LOOP_SYSTEM`）内部，导致 `LOOP_SYSTEM` 工具定义区和整个 `_hist`（Zone C）每轮均无法命中前缀缓存。
   - **校准**：① `LOOP_SYSTEM` 移除 `{goal}`（或仅在系统段保留任务模式说明，`goal` 统一只出现在末尾 Zone D 消息中）；② 将 `plugin_context` 中的静态/跨轮项（如 `zone_b` 短期记忆目录）留于 Zone B，而将本轮动态检索结果（`retrieved_chunks`、当轮意图上下文）移至 `messages` 尾部 Zone D 挂载区。

**物理拼接校准前后对比：**

```text
[校准前物理发送顺序（缓存击穿 + 边界散装）]
  system[0]   : Zone A (静态提示词 + 工具定义)        ──► 缓存命中
  system[1]   : Zone B (短期记忆目录)                 ──► 缓存命中
  system[2]   : [动态] rag_block / plugin_context / {goal} ──► ❌ 每轮变动，击穿后续全部缓存！
  messages[0..n]: Zone C (stm_hist / _hist 热历史)    ──► 💀 被迫每轮全量重算
  messages[n+1]: Zone D (user_text + ReAct observations)   ──► 重复携带一遍 goal

[校准后物理发送顺序（严格 A -> B -> C -> D）]
  system      : Zone A (静态提示词 + 工具定义) + Zone B (短期记忆目录)  ──► ✅ 跨轮高度稳定
  messages[0..n]: Zone C (stm_hist / _hist 热历史)                      ──► ✅ 连同 A+B 完整命中 KV Cache
  messages[n+1..]: Zone D (当轮 RAG 块 + 当轮压缩后输入 + ReAct 工具观察) ──► ✅ 唯一动态区，统一受预算门控管辖
```

---

## 二、 总体架构与全生命周期流转设计

### 2.1 三阶段生命周期架构图

Zone D 的压缩与精读严格划分为**「入区前准入网关（Ingress）」**、**「区内运行态（Runtime）」**与**「出区清场（Egress）」**三个阶段：

```mermaid
flowchart TD
    RAW["原始洪峰输入: 用户长输入 / 当轮 RAG / 工具大返回"] --> GATE{"① 动态预算门控<br/>单块超限 或 剩余额度不足?"}

    subgraph INGRESS ["阶段一：进入 Zone D 前（准入流水线 Ingress，< 5ms）"]
        GATE -- "否（未超限）" --> PASS["100% 原样直通写入 Zone D"]
        GATE -- "是（触发保护）" --> SPILL["②-A 内存旁路无损暂存<br/>原文写入 ZoneDScratchpad，分配句柄 D_USER_0 / D_TOOL_k"]
        SPILL --> SNIFF["模态嗅探器: JSON / 日志 / 长文档 / 代码"]
        SNIFF --> COMP["③ 分模态结构压缩<br/>提炼骨架视图 + 统计分布 + 行号/下标路标"]
    end

    PASS --> ZONED
    COMP -- "瘦身骨架视图入区" --> ZONED

    subgraph RUNTIME ["阶段二：进入 Zone D 后（ReAct 区内运行态 Runtime）"]
        ZONED["Zone D 活跃上下文"] --> LLM["LLM 单步推理决策"]
        LLM -- "需核对局部明细" --> READ["②-B 句柄游标切片精读<br/>read_zone_d_buffer 按行号/关键词/JSON过滤仅取局部"]
        READ --> GATE_READ["切片受 max_tokens 硬顶控制后回灌 Zone D"]
        GATE_READ --> ZONED
        LLM -- "推进至下一步 Step k+1" --> AGE["④ ReAct 步间滑动衰减<br/>旧 Step 观察原地折叠为 <=250 tk 紧凑存根"]
        AGE --> ZONED
    end

    LLM -- "生成最终回答 final" --> EGRESS["阶段三：出区清场 Egress<br/>1. 临时挂载阅后即焚（仅留轻量 tool_digest）<br/>2. finally 释放 ZoneDScratchpad 内存池<br/>3. 原始用户输入无损归档至 turns_sid.json"]
```

### 2.2 四大核心机制职责与触发时机对照

| 编号 | 机制名称 | 生命周期阶段 | 触发条件 | 性能目标 | 解决的核心问题 |
| :--- | :--- | :--- | :--- | :--- | :--- |
| **①** | **动态预算门控**（Dynamic Budget Gate） | 入区前（持续校验） | 每次向 Zone D 注入用户输入、RAG 块或工具观察前 | `< 0.5 ms` | 避免日常短输入误损精度；动态适配不同模型窗口并防止多块累加溢出 |
| **②-A / ②-B** | **内存旁路暂存 + 游标精读**（Spill & Cursor Read） | 存：入区前；读：入区后 | 仅当 ① 触发压缩时写入；模型需要核实局部明细时按需拉取 | 写 `< 2 ms`；读 `< 5 ms` | 做到 **0 精度丢失**：骨架在桌面，原件在内存，按坐标只取局部切片 |
| **③** | **分模态结构压缩**（Modality-Aware Compressor） | 入区前（仅超限时） | 被 ① 拦截且完成 ②-A 暂存后的超限文本 | `< 5 ms`（不调 LLM） | 针对 JSON/日志/长文档/代码的不同信息密度分布，保留最高信噪比骨架 |
| **④** | **ReAct 步间滑动衰减**（Intra-Turn Step Aging） | 入区后（每次 Step 推进） | ReAct 进入第 `k` 步，组装发送给 LLM 的 `messages` 前 | `< 1 ms` | 让多步循环的历史工具观察占用保持 $O(1)$ 常数级，不随步数线性膨胀 |

---

## 三、 入区前设计（上）：动态预算门控与内存旁路暂存池

### 3.1 动态剩余预算反推与“双尺”触发器

Zone D 的压缩阈值不应全量写死，而应依据当前运行模型的真实上下文窗口减去 Zone A/B/C 已占空间后动态反推：

$$\text{Budget}_D = \min\Big(\text{HardCap}_D,\ \big\lfloor 0.75 \times (\text{ContextWindow} - \text{MaxOutputReserve} - \text{Tokens}_{A+B+C} - \text{SafetyMargin}) \big\rfloor\Big)$$

- **默认值参考**：以平台当前主力模型（如 `MiniMax-M3.1-Flash` / `qwen4-max` 等大窗口模型）或小窗口插件模型为例，建议默认设 $\text{HardCap}_D = 16,000\text{ tokens}$，$\text{SafetyMargin} = 2,000\text{ tokens}$；实际输出预留 $\text{MaxOutputReserve}$ 建议取 `min(model_max_output, 16,384)`（防止 `config.py` 中全局 `llm_max_tokens=128000` 直接挤占输入估算空间）。

每次准备将一块文本 $X$（用户输入、RAG 块或单步工具返回值）放进 Zone D 前，执行**“两把尺子”准入校验**：

1. **尺子 A（单块超限线，防单次巨无霸）**：
   - 用户输入单块阈值：`user_single_max_tokens = 4,000`；
   - 工具/RAG 返回单块阈值：`tool_single_max_tokens = 3,000`。
2. **尺子 B（剩余总额度，防积少成多）**：
   - 计算当前 Zone D 已占用 Token 数 $\text{Used}_D$，得出本次允许的最大配额：
     $$\text{Allowed}_X = \min\big(\text{SingleLimit}_X,\ \max(600,\ \text{Budget}_D - \text{Used}_D)\big)$$
   - 若 $\text{Tokens}(X) \le \text{Allowed}_X$：**未超限，100% 原样直通入区**（不写入暂存池，不附加句柄提示，零干扰）。
   - 若 $\text{Tokens}(X) > \text{Allowed}_X$：**超限拦截**，将目标配额设为 $\text{Target}_X = \text{Allowed}_X$，依次执行 `②-A 原文旁路暂存` 与 `③ 分模态结构压缩`。

### 3.2 请求级内存旁路暂存池（`ZoneDScratchpad`）

沿用短期记忆“原文无损存储 + 目录按需调取”的一致设计，为单次请求（`run_agent_loop` 或 `orchestrator_service.chat_stream` 的一轮交互）建立生命周期严格绑定的内存暂存池 `ZoneDScratchpad`：

```python
@dataclass
class ScratchEntry:
    buf_id: str                  # 短句柄：D_USER_0 / D_RAG_0 / D_TOOL_1 / D_TOOL_2 ...
    source: str                  # 来源标识：user_input | rag | mcp_xxx | skill_script | recall_short_term_memory
    modality: str                # 嗅探模态：json | log | doc | code
    raw_text: str                # 100% 无损原始文本（或当落盘溢写时指向临时文件路径）
    total_chars: int             # 原始字符数
    total_tokens: int            # 估算 Token 数
    line_offsets: list[int]      # 每行起始字符偏移表，支持按 line_range 实现 O(1) 切片
    outline_index: list[dict]    # 结构纲要索引：[{title, line_start, line_end, tokens}, ...]
    json_cache: Any = None       # 若模态为 json，缓存已解析的顶层 list/dict，加速后续字段过滤
    spill_path: str = ""         # 超大块磁盘溢写路径（默认空，纯驻留内存）
    created_ts: float = 0.0
```

**生命周期与双运行时共享边界**：
1. **默认纯内存零 IO**：绝大多数超长文本（`10 KB ~ 1 MB`）直接驻留当次请求的内存对象 `ZoneDScratchpad` 中，通过线程/上下文局部绑定给工具执行层（与 `tool_registry.set_active_session_context` 同级机制），在 `try ... finally` 块内随请求结束立刻销毁释放，无任何磁盘读写开销。
2. **超大对象与跨进程兜底**：若单块文本超过 `spill_to_disk_bytes`（默认 `2 MB`）或需经 Node.js Cordis Sidecar（`plugin-runtime`）跨进程访问，可自动落盘至 `<ARTIFACTS_ROOT>/plugin-storage/<safe_scope>/zone_d_scratch/<run_id>/<buf_id>.txt`，在 `finally` 中同步删除，并辅以 15 分钟 TTL 启动/定期清理，防止异常崩溃残留。

---

## 四、 入区前设计（下）：分模态「结构感知」零延迟压缩引擎

当文本触发超限进入压缩通道时，必须在 **`< 5ms`** 内纯确定性完成压缩（严禁在此路径发起额外的远程 LLM 请求），将高信息密度的结构骨架与定位坐标留在 Zone D。

### 4.1 毫秒级模态嗅探器（Modality Sniffer）

在提取特征前，先取文本前 4,000 字符与总行数做快速特征打分，按以下优先顺序确定唯一主模态（针对“自然语言提问 + 粘贴代码/日志/JSON”的混合型用户输入，先剥离首尾自然语言指令，再对其中的大块载荷单独嗅探）：

1. **`json` 模态**：文本（或提取出的代码块载荷）首尾呈 `{...}` / `[...]` 且 `json.loads` 解析成功；或呈现规则的 Markdown 管道表格（连续 `>= 6` 行符合 `| col1 | col2 |` 格式）。
2. **`log` 模态**：总行数 `>= 25` 行，且超过 30% 行首带时间戳/日志级别前缀（`INFO|WARN|ERROR|DEBUG|\d{4}-\d{2}-\d{2}`），或包含显著报错特征（`Traceback (most recent call last)`、`Exception:`、`Caused by:`、`at .*:\d+`）。
3. **`code` 模态**：包含明确 Markdown 代码围栏（如 `python`/`sql` 代码块）或连续包含高密度代码语法关键字（`def `、`class `、`function `、`import `、`SELECT `、`CREATE TABLE `、大括号块嵌套）。
4. **`doc` 模态**：其余自然语言长文档、需求说明书、制度/合同文本、知识库拼接原文。

### 4.2 四大专用压缩通道与 D 区渲染规范

#### 通道 ①：结构化数据（JSON / MCP 列表 / 表格）
典型场景：MCP 查询返回 200 条工单/员工/财务明细、SQL 查询返回长列表。
- **确定性压缩算法**：
  1. **Schema 摘要**：解析顶层类型，若为对象列表（`list[dict]`）或分页包（`{"total": N, "items": [...]}`），提取字段名集合与类型分布，记录 `total_count`。
  2. **轻量统计聚合**：对列表中基数较小（唯一值 `<= 12`）的枚举/状态字段自动计数（如 `status: {"DONE": 182, "FAILED": 14, "PENDING": 4}`）；对核心数值字段给出 `min / max / sum`。
  3. **Query 相关性采样**：复用 `_extract_terms(user_query)` 提取用户核心词项，对每条记录命中词项数打分，优先保留 **Top-5 相关记录**（无明显 Query 命中时默认保留 **Head 3 条 + Tail 1 条**）；单条若含极长字段（`> 300 字符`）仅对该字段截断并提示。
  4. **坐标与查询提示**：附带 `buf_id` 与字段筛选调用提示。
- **D 区渲染视图示例**：
  ```markdown
  [Zone D 压缩视图 | 句柄: D_TOOL_1 | 模态: JSON列表 | 原文: 240 条记录, 约 26,400 tokens]
  - 数据结构: items[] 字段包含 id, title, owner, status, amount, created_at, detail
  - 全量分布统计: status={DONE: 218, FAILED: 14, BLOCKED: 8} | amount 总计=1,482,900
  - 匹配当前提问的高相关样本 (共展示 5/240 条):
    [idx=14] {"id": "WO-109", "title": "支付网关超时", "status": "FAILED", "amount": 52000, ...}
    [idx=88] {"id": "WO-183", "title": "结算对账差异", "status": "FAILED", "amount": 18400, ...}
    ... (其余 235 条已折叠至内存句柄 D_TOOL_1)
  - 精读路标: 如需筛选特定状态或查看某区间明细，请调用 read_zone_d_buffer(buf_id="D_TOOL_1", json_filter="status=FAILED", offset=0)
  ```

#### 通道 ②：报错栈与运行日志（Log / Stacktrace）
典型场景：用户贴入几千行 CI 构建日志、Docker 容器日志、`skill_script` 大段控制台输出。
- **确定性压缩算法**：
  1. **噪声清洗与去重折叠**：剥离 ANSI 颜色转义码；将时间戳、十六进制内存地址、随机 UUID 临时归一化为占位符以计算行指纹，将连续 `>= 3` 行的重复刷屏日志合并为 1 条代表行 + `[同类日志连续重复 N 行已折叠: L120-L508]`。
  2. **三段式锚点抽取**：强制合并以下三个保留窗口（带原始行号 `Lxxx`）：
     - **头部环境区**：`L1 ~ L20`（保留启动参数、环境版本、命令入口）；
     - **异常焦距区**：所有命中 `ERROR | FATAL | Exception | Traceback | Caused by | Panic | 失败 | 超时 | refused` 的行及其**前后各 `±5` 行**上下文（异常数过多时优先保留首例完整异常栈与最后 3 组异常栈）；
     - **尾部收尾区**：末尾最后 30 行（保留最终退出码与汇总统计）。
  3. **预算对齐**：若合集仍超出 $\text{Target}_X$，优先收紧中间重复上下文行，绝不裁切尾部与最后一组 `Traceback`。

#### 通道 ③：自然语言长文档（合同 / 方案 / 报告 / 大段材料）
典型场景：用户贴入 3 万字制度文件并在开头或结尾问：“第 4 条违约金怎么算？帮我按表格列出。”
- **确定性压缩算法**：
  1. **首尾用户指令剥离保护（Instruction Preservation）**：检查用户输入的前 400 字与后 400 字，凡识别为短提问段落或指令约束（不含大段正文引用特征），**100% 脱离正文直接原样保留**，严禁因压缩正文而把用户的真实问题或输出格式要求裁掉。
  2. **文档骨架目录树提取**：扫描 Markdown 标题（`#`~`####`）及常见中文公文/法律层级标题（`一、`/`（一）`/`第[一二三四五六七八九十0-9]+[章节条款]`/`1.1 `），构建带行号与 Token 体量的文档地图 `outline_index`。
  3. **Query 引导段落切片重排**：按双换行或标题切分文档为自然段块（`150~400 tokens/块`）；计算每个段块与用户提问的综合相关度分（`BM25/2-gram 词项重合度` + 可选本地向量余弦相似度）；按预算挑选得分最高的 Top-K 段块，**严格恢复原文出现顺序**拼回输出；未入选的连续段落合并标明折叠坐标，如 `[第 4~11 段 (L88-L295, ~4.1k tk) 已折叠，主题: 交付验收标准 → 可用 read_zone_d_buffer(buf_id="D_USER_0", line_range="88-160") 精读]`。

#### 通道 ④：超长代码与配置文件（Code / SQL / YAML）
典型场景：贴入 1,500 行源码或超长建表 DDL 排查 Bug。
- **确定性压缩算法**：
  1. **符号大纲提取**：通过轻量语言特征正则提取文件头 `import / package / from ... import`、顶层常量、以及全部 `class` / `def` / `function` / `CREATE TABLE` 声明行与紧随其后的首行 docstring/注释，记录每个代码块起止行号。
  2. **锚点函数体保留**：若用户提问中点名了函数/类名、报错行号或关键字，则完整展开命中的对应函数/类实现体（附真实行号）；其余未命中的函数体仅保留函数签名并折叠内部实现为 `# ... [函数体 L85-L190 已折叠至 D_USER_0] ...`。

---

## 五、 入区后运行态设计：句柄游标切片精读与 ReAct 步间衰减

### 5.1 局部精读工具 `read_zone_d_buffer` 规范

当模型查看 D 区骨架视图后，发现需要核对被折叠区间的精确参数、特定行号或某几条 JSON 明细时，通过平台内置工具 `read_zone_d_buffer` 从当轮内存暂存池中精准切片读取。

**工具 JSON Schema 定义**：

```json
{
  "name": "read_zone_d_buffer",
  "description": "从本轮超大输入/工具返回的内存暂存区中按坐标精确切片读取局部原文。严禁试图拉取全文，每次只定位最关心的行号区间、关键词或 JSON 条件。",
  "parameters": {
    "type": "object",
    "properties": {
      "buf_id": {
        "type": "string",
        "description": "待精读的暂存句柄编号（如 'D_USER_0'、'D_TOOL_1'）。"
      },
      "line_range": {
        "type": "string",
        "description": "可选，按行号精确区间读取（如 '120-180'）。"
      },
      "keyword": {
        "type": "string",
        "description": "可选，按关键词定位并自动返回命中位置前后 ±10 行的上下文原文。"
      },
      "json_filter": {
        "type": "string",
        "description": "可选（仅 JSON 列表有效），简易键值过滤条件或切片下标（如 'status=FAILED' 或 'items[20:30]'）。"
      },
      "offset": {
        "type": "integer",
        "description": "可选，字符级分页游标起始位置（默认 0），配合上一页提示向后翻页。"
      },
      "max_tokens": {
        "type": "integer",
        "description": "单次返回切片最大 Token 上限（默认 2000，硬顶 3500，防止二次撑爆 D 区）。"
      }
    },
    "required": ["buf_id"]
  }
}
```

**工具执行三大保护铁律**：
1. **严格切片硬顶（No Full-Dump）**：无论传入何种参数，单次返回强制受 `min(max_tokens, 3500)` 预算截断；若匹配范围仍超限，只返回前段并在末尾附带精确的下一页游标提示（如 `[已返回前 18 条匹配中的 1~6 条，继续查看请传 offset=6]`）。
2. **同参数去重短路**：沿用 `agent_loop.py`（L321~L332）已有的 `seen_recall_sigs` 防循环机制，若同一轮内用相同 `(buf_id, line_range, keyword, json_filter, offset)` 重复调用，直接短路提示“该切片内容已在上方观察结果中提供，请直接基于现有内容作答”。
3. **阅后即焚隔离**：`read_zone_d_buffer` 拉取的局部切片**仅在当前 ReAct 推理轮次内驻留 Zone D**；本轮回答完成后进入 `after_llm`，只向 `tool_digest` 写入调用参数与字符量摘要，绝不复制进入长期历史或 Zone C。

### 5.2 ReAct 步间「近清远淡」滑动衰减（Intra-Turn Step Aging）

单轮 ReAct 循环（`agent_loop.py` 最多 8 步、`orchestrator_service.py` 工具计划最多 4 步）中，如果不控制历史步骤累积，Step 1 ~ Step 7 的工具返回叠在一起照样会爆窗。

**核心洞察**：当 ReAct 推进到第 $k$ 步时，第 $1 \dots k-2$ 步产生的工具结果**已经被大模型自己阅读并消化提取进了后续每一步的 `thought`（思考推理）里**。因此，只有**紧邻当前决策的最新 1 步（Step $k-1$）**需要保留完整压缩骨架视图，更早步骤的工具原文观察可以安全衰减。

**步间动态组装规则**（在每次调用 LLM 组装 `messages` 前原地重渲染，不破坏真实轨迹日志 `steps`）：

- **活跃步（最新 1 步，即 `Step k-1`）**：保留完整配额（`<= 3,000 tk`）的分模态压缩骨架视图，供模型细粒度分析决策。
- **已消化历史步（`Step 1 .. k-2`）**：将该步原本的 `observation` 自动降级折叠为 **`<= 250 tk` 的紧凑存根（Step Stub）**，格式如下：
  ```text
  [已折叠历史步骤 Step 1 | 工具: mcp_pmo_list_tasks(project="A")]
  核心摘要: 返回 240 条任务，其中 FAILED=14, DONE=218；已提炼结论并进入前序思考（完整原文暂存于句柄 D_TOOL_1，若需二次核对可调 read_zone_d_buffer）。
  ```
- **复杂度收益**：无论单轮 ReAct 循环推进到第 3 步还是第 12 步，Zone D 中历史工具观察的总占用体积恒定收敛在 **$O(1)$ 常数级（约 3,500~4,800 tokens）**，彻底消除多步累加爆窗风险。

### 5.3 请求发送前终极熔断器（Pre-Gateway Circuit Breaker）

作为整条链路的最后一道底线保险丝，在 `agent_loop.py` 与 `orchestrator_service.py` 真正调用 `ModelGateway.complete` / `stream_llm` 之前，执行一次轻量总 Token 估算校验（`tokens_total = tokens(system) + sum(tokens(m) for m in messages)`）：

- 若 `tokens_total <= ContextWindow - MaxOutputReserve`：直接放行。
- 若极端情况下（例如配置了小窗口模型、或用户一次性塞入超大图片/多段不可分割长串）仍超限，按**代价最小优先级**逐级熔断收紧至安全线以内：
  1. **一级削减**：将最新一步工具观察也按 `50%` 预算二次重压缩（保留首尾及句柄）；
  2. **二级削减**：进一步压缩 Zone D 中用户长输入骨架的段落配额（仅保留首尾指令 + Top-2 高相关段 + 句柄）；
  3. **三级保底**：仅当 Zone D 已压到极限（`< 1,000 tk`）仍超窗时，临时从当前请求头部的 Zone C 最早热轮次逐轮让位裁剪（**只影响当次请求的临时视图，绝不修改 `turns_<sid>.json` 持久化存储**），100% 免疫下游网关报 `400 context_length_exceeded`。

---

## 六、 平台落地集成方案与配置参数表

### 6.1 与短期记忆（`memory_short_term`）的无损衔接

Zone D 压缩解决的是**“当轮防爆”**，而短期记忆插件解决的是**“跨轮无损留存”**，二者必须做好数据隔离与交接：

- **双态输入分离**：在 `PluginContext` 中区分 `raw_user_input`（原始无损输入）与 `zone_d_user_view`（压缩后送给当轮 LLM 的视图）。
- **当轮推理读瘦身视图，归档落盘存原始全文**：当用户一次贴入 3 万字文本时，`before_llm` 后送入 LLM 推理的是带 `D_USER_0` 路标的 3,000 tk 骨架视图；当本轮结束调用 `after_llm` 时，写入 `turns_<sid_slug>.json` 的依然是 `raw_user_input` 无损原文（极端超过 `200,000` 字符的巨型粘贴可选择性转存外部文本附件并在轮次内保留索引引用）。当该轮对话在后续回合滑入 Zone C 热窗口时，由短期记忆系统现有的 `_fold_long_message` 自动接管折叠展示。

### 6.2 模块职责与代码落位映射

| 模块层级 | 文件路径 | 核心改造与职责说明 |
| :--- | :--- | :--- |
| **Zone D 核心防御引擎（新增）** | `backend/app/services/zone_d_guard.py` | 封装 `ZoneDScratchpad`、`ScratchEntry`、动态预算计算器、模态嗅探器、4 类确定性压缩器、`age_react_messages()` 步间衰减器与终极熔断器。 |
| **精读工具注册** | `backend/app/services/tool_registry.py` | 注册内置工具 `read_zone_d_buffer`（经线程上下文自动绑定当前请求的 `ZoneDScratchpad`，不对 LLM 暴露会话私钥）。 |
| **Agent 循环整合** | `backend/app/services/agent_loop.py` | ① 移除 `LOOP_SYSTEM` 中的 `{goal}` 重复注入，并将本轮 `plugin_context`（RAG/动态检索）移至尾部 Zone D；<br>② 入口建 `ZoneDScratchpad` 并压制超长 `goal`；<br>③ 在 `after_tool` 后对长 `observation` 执行入区压缩（同时保留原始返回供交付文件解析），并在每次 `_decide()` 前执行步间滑动衰减；<br>④ 在 `finally` 释放暂存池，且保证 `after_llm` 记录原始 `goal`。 |
| **智能对话主控整合** | `backend/app/services/orchestrator_service.py` | ① 修复 L793 将 `rag_block`、`tool_block` 拼入 `system` 的 KV Cache 击穿问题，全部迁移至 `msgs` 尾部 Zone D；<br>② 接入 `ZoneDScratchpad`，对 `_plan_tool_step` 的多轮 `observations` 与最终 `rag_block`/`tool_block`/`user_text` 统一执行入区压缩与步间衰减。 |
| **插件生命周期协同** | `backend/app/plugins/builtin.py` / `run_service.py` | `PluginContext` 透传 `zone_d_user_view`（供推理）与原始 `user_input`（供 `after_llm` 无损归档）；保留现有 `ContextCompressorPlugin`（`compress_truncate`）专注 RAG 片段精简，与之互补协同。 |

### 6.3 推荐默认配置参数一览表

建议挂载于 `Settings`（环境变量前缀 `AWS_`）或插件运行配置，支持按模型窗口与业务场景微调：

| 配置项 | 默认值 | 含义与调优建议 |
| :--- | :--- | :--- |
| `zone_d_hard_cap_tokens` | `16000` | Zone D 总预算软硬上限（结合模型剩余窗口取最小值）。 |
| `zone_d_budget_ratio` | `0.75` | 扣除 Zone A+B+C 及输出预留后，允许分配给 Zone D 的剩余空间比例。 |
| `zone_d_user_single_max_tokens` | `4000` | 用户单次输入触发压缩的阈值；低于此值 100% 原样直通。 |
| `zone_d_tool_single_max_tokens` | `3000` | 单次工具返回或 RAG 块触发压缩的阈值；低于此值 100% 原样直通。 |
| `zone_d_react_stub_max_tokens` | `250` | ReAct 步间衰减时，已消化旧步骤 `observation` 折叠存根的最大 Token 数。 |
| `zone_d_read_default_tokens` | `2000` | `read_zone_d_buffer` 单次局部精读的默认返回预算。 |
| `zone_d_read_hard_max_tokens` | `3500` | `read_zone_d_buffer` 单次返回的绝对硬顶（防止精读工具反噬窗口）。 |
| `zone_d_spill_disk_bytes` | `2097152` (`2MB`) | 单个暂存块从内存自动溢写至临时文件的大小阈值。 |
| `zone_d_safety_margin_tokens` | `2000` | 发送请求前的 Tokenizer 估算误差安全冗余边界。 |
