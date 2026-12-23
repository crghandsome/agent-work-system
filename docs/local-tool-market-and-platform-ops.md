# 本地工具市场、MCP Server 对外暴露与平台自操控工具集架构设计

> **定位**：补齐 `agent-wokplat` 平台工具层「生产（本地工具市场）→ 消费（主 Agent / 子 Agent）→ 对外输出（标准 MCP Server）」的双向闭环，并内置 **8 大域控平台自操控工具** 与 **5 道安全防线**，让 Agent 从问答助手升级为可受控操作全平台资产的执行型管家。

---

## 一、 平台四大市场对称架构

| 市场模块 | 核心定位 | 方向 | 真相源目录 |
| :--- | :--- | :--- | :--- |
| **本地工具市场** | 原子执行工具管理、在线调试、源码与 HTTP 映射编辑 | 内部生产 + **向外暴露 (Server)** | `./tools/<name>/` |
| **MCP 市场** | 第三方外部 MCP Server 接入与工具发现 | **向内引进 (Client)** | `./mcp/<name>/` |
| **Skill 市场** | 复杂多步任务作业指导书（SOP + 脚本） | 流程编排规范 | `./skills/<name>/` |
| **插件市场** | DSH Cordis 生命周期切面（短期记忆/脱敏/模型接入） | 运行时中间件 | `./plugins/<key>/` |

---

## 二、 文件优先存储布局（`./tools/`）

```text
tools/
 ├── _mcp_server.json          ← 内置 MCP Server 网关配置（enabled / require_auth / auth_token / server_name / call_count）
 ├── _builtin_overrides.json   ← 系统内置工具与平台操控工具的开关/挂载/MCP暴露覆盖状态
 ├── _confirm_tokens.json      ← 高危删除操作的 5 分钟两步确认令牌存储
 ├── .seeded_v1                ← 首次启动内置示例工具初始化标记（尊重用户删除）
 └── <custom_tool_name>/
      ├── tool.json            ← { name, title, description, category, kind(python|http), parameters, http_config, enabled, mount_orchestrator, expose_mcp, risk_level }
      └── handler.py           ← Python 工具源码：def run(args: dict, ctx: dict) -> str | dict（kind == "python"）
```

---

## 三、 8 大平台自操控域控工具（`platform_*`）

为防止 60+ 个后端接口直接平铺撑爆大模型上下文窗口（A 区），按业务域收敛为 **8 个正交的多路复用域控工具**（通过 `action` 分发具体操作，总 Schema 体积控制在极小范围）：

1. **`platform_skill_manage`**：`list`, `detail`, `read_file`, `create`, `write_file`, `set_category`, `export_dsh`, `delete`
2. **`platform_plugin_manage`**：`list`, `detail`, `toggle`, `update`, `install_template`, `install_dsh`, `reconcile`, `health`, `export_dsh`, `uninstall`
3. **`platform_agent_manage`**：`list`, `get`, `recommend`, `create`, `update`, `fork`, `run_eval`, `list_teams`, `save_team`, `delete`, `delete_team`
4. **`platform_mcp_manage`**：`list`, `import_json`, `toggle`, `refresh`, `update`, `delete`
5. **`platform_kb_manage`**：`list_docs`, `get_doc`, `preview_chunks`, `ingest_text`, `test_search`, `delete_doc`
6. **`platform_a2a_manage`**：`list_peers`, `discover_peer`, `register_peer`, `refresh_peer`, `delete_peer`, `list_traces`, `get_trace`, `cancel_task`
7. **`platform_system_inspect`**：`list_models`, `usage_summary`, `audit_logs`, `running_tasks`, `cancel_session`
8. **`platform_local_tool_manage`**：`list`, `detail`, `create_python`, `create_http`, `update`, `toggle`, `test_run`, `mcp_server_status`, `delete`

---

## 四、 五道安全护栏

1. **高危操作两步确认码（`confirm_token`）**：所有 `delete` / `uninstall` / `delete_team` / `delete_doc` / `delete_peer` 首次不带有效 `confirm_token` 调用时**绝不执行物理删除**，先做引用影响评估并返回 `CFM_xxxx`（5 分钟有效），要求向用户确认后下一轮传入同令牌才执行。
2. **防“自杀”保护锁**：禁止通过工具停用或卸载 `memory_short_term` 等核心记忆底座；禁止 Agent 删除自身；禁止取消当前正在运行的会话。
3. **防递归死循环**：通过线程局部深度计数阻止 `run_eval` / `test_run` 内嵌再次递归调度平台修改或评测。
4. **密钥脱敏**：MCP Headers / Env 及系统查询中凡涉及 `key|token|secret|password|authorization|cookie` 的敏感字段自动掩码。
5. **全程审计 + 输出长度封顶**：所有平台变更动作记录入 `AuditLog`，单次工具返回值硬性上限 `6,000` 字符，避免污染 D 区上下文。

---

## 五、 标准 MCP Streamable HTTP 对外暴露网关（`/mcp-server/http`）

- 完整支持 JSON-RPC 2.0：`initialize`、`notifications/initialized`、`ping`、`tools/list`（仅返回 `enabled && expose_mcp` 工具）、`tools/call`。
- 当 `require_auth=True` 时校验证书头 `Authorization: Bearer <auth_token>` 或查询参数 `?token=`，失败返回 HTTP `401`。
- 前端控制台「本地工具市场」支持实时拓扑图过滤、一键切换主 Agent 挂载 / MCP 暴露、在线拆分调试工作台（Workbench）、Python/HTTP 双模编辑器、实时握手自检与客户端 JSON 生成器。
