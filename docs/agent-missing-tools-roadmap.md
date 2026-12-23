# `agent-wokplat` Agent 工具能力盘点与待补工具清单

> **文档说明**：基于当前仓库实现（`backend/app/services/tool_registry.py`、`local_tool_service.py`、`platform_tools_service.py`、`plugins/builtin.py`）盘点 Agent 现有工具底座，梳理仍缺失的 **10 项核心工具**，按优先级（P0 / P1 / P2）给出能力定位、平台对接点与分批落地建议。

---

## 一、 当前平台已有工具盘点

| 分类 | 已具备工具 | 说明 |
| :--- | :--- | :--- |
| **核心运行时内置工具** | `knowledge_search`、`skill_script`、`code_execute`（已补齐）、`get_current_time`（已补齐）、`file_list` / `file_read` / `file_write`（已补齐）、`web_fetch` / `web_search`（已补齐）、`plan_manage`（已补齐）、`ask_user`（已补齐）、`a2a_delegate` / `a2a_delegate_parallel` / `a2a_delegate_peer`（已补齐）、`schedule_task` / `send_notification` / `sql_query` / `browser_action` / `vision_ocr`（已补齐）、`list_agents`、`plugin_action` | 全套 P0 + P1 + P2 通用与企业级 Agent 工具底座已全部补齐 |
| **记忆与上下文防爆工具** | `recall_short_term_memory`、`recall_ontology_memory`、`remember_memory`、`forget_memory`、`read_zone_d_buffer` | 覆盖短期无损召回、Neo4j 本体长期记忆、Zone D 超长输出暂存与切片精读 |
| **平台自操控域控工具（8 大）** | `platform_skill_manage`、`platform_plugin_manage`、`platform_agent_manage`、`platform_mcp_manage`、`platform_kb_manage`、`platform_a2a_manage`、`platform_system_inspect`、`platform_local_tool_manage` | 支持受控管理全平台资产，带两步 `confirm_token` 确认与防自杀保护 |
| **扩展通道** | 本地工具市场（Python/HTTP 自定义工具 + 对外 MCP Server）、外部 MCP Client 市场、DSH 插件动态工具 | 支持双向 MCP 生态与插件按生命周期自动挂载 |

---

## 二、 待补工具全景清单（共 10 项）

### P0：高频基础底座（✅ 已全部落地）

#### 1. `get_current_time`（精确时间与工作日历）
- **解决痛点**：平台已有日报/周报/月报与 PMO 排期场景，模型在无时间工具时极易出现日期、星期、上个工作日/节假日幻觉，导致 `--date` 参数或里程碑排期算错。
- **核心能力**：返回当前本地/UTC 时间、星期、本周/本月起止日期，支持按偏移天数或工作日推算目标日期。
- **平台对接**：直接注册到 `tool_registry.py` 并纳入 `_CORE_BUILTIN_META`（`risk_level: read_only`）。
- **开发复杂度**：极低（~30 行，零外部依赖）。

#### 2. `file_read` / `file_list` / `file_write`（会话级文件读写与解析）
- **解决痛点**：当前文档读取偏向全局知识库入库（`platform_kb_manage`），产出依赖 `skill_script` 或 `code_execute` 写脚本。面对用户临时上传或本轮生成的 Word / Excel / PDF / CSV / Markdown，缺少直接读写与解析入口。
- **核心能力**：
  - `file_list`：列出当前会话/运行目录下可读附件与已生成文件；
  - `file_read`：自动解析 `.docx / .xlsx / .pdf / .csv / .txt / .json / .md` 文本或表格预览（超长自动走 **Zone D 缓冲**）；
  - `file_write`：直接写出 Markdown / JSON / CSV / TXT 到 `outputs/<run_key>/` 并触发 `[交付文件]` 下载卡片。
- **安全护栏**：严格限制在当前会话授权目录与 `outputs/<run_key>/` 内，禁止 `..` 路径穿越与越权访问其他会话文件。
- **开发复杂度**：低~中。

#### 3. `web_fetch`（网页正文抓取）+ 内置 `web_search`（联网搜索）
- **解决痛点**：当前 `web_search` 依赖外部 DSH 插件（默认未内置），且仅有搜索摘要；面对深度调研、核查政策法规或抓取指定网页原文时缺少正文提取能力。
- **核心能力**：
  - `web_fetch(url)`：抓取指定 URL，清洗 HTML 噪声并转为干净 Markdown 正文；
  - 内置可配置 `web_search`：支持对接常见搜索 API（如 Tavily / SearXNG / Bing / DuckDuckGo），不强绑定外部插件。
- **安全护栏**：SSRF 防护（禁止解析或访问 `127.0.0.1`、`10.0.0.0/8`、`172.16.0.0/12`、`192.168.0.0/16`、`localhost` 及内部容器网段）、响应大小与超时硬限、长正文自动接入 **Zone D 缓冲**。
- **开发复杂度**：中。

---

### P1：复杂长任务与多 Agent 团队协作（✅ 已全部落地）

#### 4. `plan_manage` / `todo_write`（任务规划与进度板）
- **解决痛点**：当前 `agent_loop.py` 为单步 ReAct 循环，10+ 步复杂任务（如多文档综合审计、长流程 PMO 汇报）容易在中间遗忘子目标或重复调用工具。
- **核心能力**：允许 Agent 显式创建与更新结构化子任务列表（`pending / in_progress / done / failed`），并在每轮决策前注入当前计划摘要。
- **平台对接**：经 SSE 事件流推送至前端控制台，实时渲染清晰的任务进度条。
- **开发复杂度**：低~中。

#### 5. `ask_user` / `request_approval`（通用人机追问与审批挂起）
- **解决痛点**：目前仅 `platform_*` 删除动作有 `confirm_token` 两步确认；当业务参数缺失、需求存在歧义或需执行高风险外部动作时，Agent 无法优雅挂起等待结构化输入/审批。
- **核心能力**：支持 Agent 在 ReAct 中途主动挂起，向前端抛出单选/多选/表单或审批卡片，用户确认后在同一会话上下文中无缝恢复执行。
- **平台对接**：复用 `chat_queue` 后台任务状态机与 SSE 通道，增加 `waiting_input` 会话状态。
- **开发复杂度**：中~高（需前后端协同）。

#### 6. `a2a_delegate_parallel` + `a2a_delegate_peer`（并行扇出委托 & 外部 Peer 调用）
- **解决痛点**：当前 `tool_registry.py` 中的 `a2a_delegate` 为**单次同步阻塞**且写死 `direction="internal"`。团队（如 `ai-pmo-team`）多成员串行耗时高，且平台已具备外部 A2A Peer 发现与管理能力，但 ReAct 循环尚无直接调用外部 Peer 的工具入口。
- **核心能力**：
  - `a2a_delegate_parallel`：一次派发多个独立子任务并行执行（继承统一 `trace_id`），全部完成后汇聚结果与交付文件；
  - `a2a_delegate_peer`：按白名单调用已注册的外部 A2A Peer Agent 并追踪调用链。
- **开发复杂度**：中。

---

### P2：主动式运行与业务闭环（✅ 已全部落地）

#### 7. `schedule_task`（定时与周期触发任务）
- **解决痛点**：目前所有 Agent 均为被动问答模式，无法主动定时巡检或按周期汇报。
- **核心能力**：支持创建、查询、启停、删除 cron 周期任务与一次性延迟任务（如“每周五 17:00 自动生成周报”、“每天 09:00 巡检 PMO 风险项”），到期自动触发指定 Agent 后台运行并落库留痕。
- **安全护栏**：单主体最大任务数上限、最小触发间隔限制、防任务重入与审计留痕。
- **开发复杂度**：中。

#### 8. `send_notification`（外部消息触达）
- **解决痛点**：当前交付止步于 Web 控制台对话框与下载卡片，无法主动触达外部办公渠道。
- **核心能力**：统一封装邮件（SMTP）、企微、钉钉、飞书与自定义 Webhook 推送，支持附带报告摘要与下载链接。
- **安全护栏**：仅允许向管理员预先配置的白名单渠道/收件人发送，敏感内容先经 `pii_guard` 脱敏。
- **开发复杂度**：低~中。

#### 9. `sql_query`（受控只读结构化数据查询）
- **解决痛点**：当前已有非结构化 RAG 与图谱记忆，但企业台账、统计明细大量存储在关系型数据库中，目前只能为每个查询单独编写 `skill_script`。
- **核心能力**：支持数据源列表、表结构 Schema 自省与受控 SQL 执行，结果自动格式化为 Markdown 表格或导出 CSV 交由 `code_execute` 进一步画图。
- **安全护栏**：强制只读账号连接、SQL AST/关键字校验仅放行 `SELECT`、强制 `LIMIT` 行数封顶与查询超时、严禁连接平台元数据核心库。
- **开发复杂度**：中。

#### 10. `browser_action` / `vision_ocr`（无头浏览器与多模态识图）
- **解决痛点**：面对需要 JS 动态渲染或登录态交互的内部系统（OA/ERP），以及用户上传的截图、扫描件 PDF、施工现场照片，纯文本工具无能为力。
- **核心能力**：
  - `browser_action`：隔离容器内运行无头浏览器（Playwright），支持打开页面、截图、提取 DOM 文本与受控表单操作；
  - `vision_ocr`：调用多模态模型或本地 OCR 服务解析图片与扫描件文字、表格。
- **安全护栏**：浏览器独立容器隔离、域名白名单、禁止下载执行未知二进制。
- **开发复杂度**：高。

---

## 三、 推荐分批实施路线图

| 阶段 | 包含工具 | 达成效果 |
| :--- | :--- | :--- |
| **第一批（通用办公底座）** | `1. get_current_time` + `2. file_read/list/write` + `3. web_fetch` | 与已落地的 `code_execute` 形成完整组合拳：**查网页 / 读附件 → 沙箱算数据画图 → 输出下载卡片** |
| **第二批（复杂协作升级）** | `4. plan_manage` + `6. a2a_delegate_parallel / peer` + `5. ask_user` | 解决长链路任务防丢步、多 Agent 团队并行提速，并补齐通用人机协同挂起交互 |
| **第三批（主动业务闭环）** | `7. schedule_task` + `8. send_notification` + `9. sql_query` + `10. browser_action / vision_ocr` | 从“被动对话助手”升级为“可定时巡检、查业务库、主动推送报告”的企业级执行型 Agent 平台 |
