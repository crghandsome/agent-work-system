# AI PMO「任务与交付双闭环」整体实施方案（基于 `agent-wokplat`）

> **目标**：基于现有 `agent-wokplat` 平台（FastAPI + MySQL + Qdrant + Anthropic 标准 Skill + 四阶段插件钩子 + Agent 团队 A2A），分阶段落地完整的 **AI PMO 双闭环系统**，做到「**需求有评估、派发有契约、过程有巡检、交付有初审、超时有熔断、结项有沉淀**」。

---

## 一、总体架构（四层融合现有平台）

```
┌─────────────────────────────────────────────────────────────────────────┐
│ 1. 触发与交互层                                                          │
│  [Web 控制台对话 / Playground]  [后台 Cron 心跳调度器]  [飞书/钉钉回调]  │
└──────────────────────────────────┬──────────────────────────────────────┘
                                   │
                                   ▼
┌─────────────────────────────────────────────────────────────────────────┐
│ 2. PMO 编排与路由层（Agent 团队 + 确定性状态机脚本校验）                   │
│  [主 Agent / PMO 主理 Agent (A2A 编排)]                                  │
│    ├── 子 Agent A：立项与排期专员（Skill 1 + Skill 2）                    │
│    ├── 子 Agent B：巡检与熔断专员（Skill 3 + Skill 5）                    │
│    └── 子 Agent C：质检与归档专员（Skill 4 + Skill 6）                    │
│  + 四阶段插件钩子：memory_simple（团队习惯记忆）+ pii_guard（隐私脱敏）    │
└──────────────────────────────────┬──────────────────────────────────────┘
                                   │ skill_script / MCP
                                   ▼
┌─────────────────────────────────────────────────────────────────────────┐
│ 3. 六大 Anthropic 标准 Skill（skills/<kebab-case>/）                     │
│  ① requirement-feasibility (✅已落地)  ② execution-planning              │
│  ③ progress-tracking                  ④ deliverable-audit               │
│  ⑤ deadline-circuit-breaker           ⑥ project-closure                 │
└──────────────────────────────────┬──────────────────────────────────────┘
                                   │
                                   ▼
┌─────────────────────────────────────────────────────────────────────────┐
│ 4. 数据与能力底座（已内置于本项目 Docker 栈）                              │
│  [MySQL: pmo_projects / pmo_tasks / pmo_audit_logs / pmo_members]       │
│  [Qdrant + RAG API: 结项归档]   [MCP / Webhook: 飞书/钉钉推送与文档读取] │
└─────────────────────────────────────────────────────────────────────────┘
```

### 为什么拆成 3 个子 Agent 组成「PMO 团队」，而不是 1 个 Agent 挂 6 个 Skill？
- `agent_loop.py` 会把单个 Agent 挂载的所有 `SKILL.md` + `references/*.md` 全部拼进 System Prompt；
- 6 个 Skill 全塞给 1 个 Agent 会导致提示词过长、模型跳步串流程；
- 拆成 **3 个职责单一的专职子 Agent + 1 个 PMO 团队主理**（平台已原生支持「Agent 团队」），每个子 Agent 只挂 2 个 Skill，上下文干净、指令遵循率高，且所有状态跃迁由 Python 脚本在 MySQL 里**确定性硬校验**。

---

## 二、数据底座设计（MySQL `agent_work_system`）

| 表名 | 状态 | 核心用途 |
|---|---|---|
| `pmo_projects` | ✅ 已建表 | 项目立项主表：`project_id`、`status`（`PROPOSED → PENDING_DECISION → APPROVED → PLANNING → IN_PROGRESS → CLOSED / DROPPED`）、可行性、S/A/B/C 难度、工期、WBS 模块与风险 |
| `pmo_tasks` | ✅ 已建表 | 任务双闭环主表：`task_id`、`project_id`、`assignee_id`、`status`（9 态）、`dod_criteria`（JSON 验收契约）、`deliverable_url`、`deadline`、`remind_count`、`last_active_at` |
| `pmo_audit_logs` | ✅ 已建表 | 不可篡改的状态跃迁与绩效留痕日志（每次派发、催办、初审打回、熔断升级、验收通过全留痕） |
| `pmo_members` | 🔜 阶段 2 新增 | 团队人员能力画像表：`member_id`、`name`、`role`、`level`（Junior/Mid/Senior）、`skills_tags`、`current_load`、`on_time_rate`、`avg_rework_count`（供排期匹配与结项更新画像） |
| `scheduled_jobs` | 🔜 阶段 4 新增 | 平台级定时任务表：`job_id`、`name`、`cron_expr`、`target_agent`、`prompt`、`enabled`、`last_run_at`、`last_result` |

---

## 三、六大 Anthropic 标准 Skill 清单

每个 Skill 严格采用 `SKILL.md` + `references/` + `scripts/` + `assets/` 目录规范，脚本统一直连项目 MySQL 并做确定性状态校验：

| 序号 | Skill 目录名 | 负责阶段 | 状态跃迁 | 核心脚本与确定性校验 | 当前进度 |
|---|---|---|---|---|---|
| **1** | `requirement-feasibility` | 立项评估 | `PROPOSED → PENDING_DECISION → APPROVED / DROPPED` | `dispatch_decision_card.py`：校验 WBS/难度/工期，落库 `pmo_projects`，非法二次审批硬拦截 | ✅ **已落地并实测通过** |
| **2** | `execution-planning` | 排期派发 | `APPROVED → PLANNING → IN_PROGRESS`；子任务 `DRAFT → ASSIGNED` | `plan_and_dispatch.py`：读 `pmo_members` + 询问管理者空闲/冲突，按能力匹配难度，缺 `assignee/deadline/dod` 硬拦截拒派发 | 🔜 阶段 2 |
| **3** | `progress-tracking` | 过程巡检 | `ASSIGNED → IN_PROGRESS`；卡点识别 `→ BLOCKED` | `nudge_and_track.py`：扫描进度过半或距 DDL < 24h 任务；检查 `remind_count < 2` 防骚扰；员工报卡点自动转 `BLOCKED` 上报 | 🔜 阶段 3 |
| **4** | `deliverable-audit` | 交付初审（内环） | `IN_PROGRESS / BLOCKED → AI_AUDITING → ADMIN_REVIEW` 或打回 `IN_PROGRESS` | `audit_deliverable.py`：校验链接/文件可读性 → 逐条比对 `dod_criteria` → 任一 Fail 代码硬打回，全 Pass 生成 3 句话摘要送终审 | 🔜 阶段 3 |
| **5** | `deadline-circuit-breaker` | 超时熔断 | `IN_PROGRESS / BLOCKED`（超期且 `remind_count >= 2`）`→ ESCALATED → ASSIGNED(转派) / ABORTED` | `circuit_breaker.py`：强制止损升级、写客观绩效留痕、支持【转派 / AI V0.1 兜底 / 异常终止】三种决策 | 🔜 阶段 3 |
| **6** | `project-closure` | 归档复盘 | `ADMIN_REVIEW → CLOSED`（全任务闭环后项目 `→ CLOSED`） | `close_and_archive.py`：调本平台 `POST /rag/documents` 自动归档产物入 Qdrant 知识库，统计耗时与打回次数回写 `pmo_members` | 🔜 阶段 3 |

---

## 四、分阶段实施路线（4 个阶段，每阶段独立可验收）

### 阶段 1：底座修复 + Skill 1 立项闭环（✅ 已完成）
- [x] 修复 `tool_registry.py` 强制注入 `--out/--json` 问题，兼容通用 Skill 脚本
- [x] MySQL 新增 `pmo_projects`、`pmo_tasks`、`pmo_audit_logs` 三张状态机表
- [x] 落地 `skills/requirement-feasibility/`（含评分表、工期规则、卡片模板与 MySQL 脚本）并完成 E2E 验证

### 阶段 2：人员画像 + Skill 2 排期派发 + 组建 PMO 专员（✅ 已完成）
- [x] 在 `models.py` 新增 `pmo_members` 人员能力画像表（支持管理者在对话里随时增删改成员）
- [x] 落地 `skills/execution-planning/`：读取已 `APPROVED` 项目 → 询问管理者人员当前忙闲与请假情况 → 按 `difficulty_grade` 匹配对应层级员工 → 强制锁定每条子任务的 `dod_criteria` 与 `deadline` → 批量落库 `pmo_tasks`（含员工 `ack` 确认跃迁）
- [x] 在控制台组装 **子 Agent 1（`pmo-planner`）**（挂载 `requirement-feasibility` + `execution-planning` + `memory_simple` + `pii_guard`），完成阶段 1+2 全链路 MySQL 状态机 E2E 验证

### 阶段 3：内环质检 + 巡检熔断 + 知识库归档 + AI PMO 团队（✅ 已完成）
- [x] 落地 `skills/deliverable-audit/`（支持读取本地文件/URL/对话内联正文，按 DoD 逐条打分，任一 Fail 硬打回 `IN_PROGRESS` 并计返工，全 Pass 推进 `ADMIN_REVIEW` 输出 3 句话摘要）
- [x] 落地 `skills/progress-tracking/` 与 `skills/deadline-circuit-breaker/`（`remind_count >= 2` 防骚扰硬拦截、卡点转 `BLOCKED`、超时熔断升级 `ESCALATED` 与转派/AI兜底/终止三选一止损）
- [x] 落地 `skills/project-closure/`（终审驳回意见自动追加进 DoD；验收通过自动调用本平台 `/rag/documents` 归档至 Qdrant、释放负载更新准时率、全部子任务闭环后项目自动 `CLOSED`）
- [x] 组装 **子 Agent 2（`pmo-tracker`）**、**子 Agent 3（`pmo-auditor`）**，与 `pmo-planner` 合并为 **「`ai-pmo-team`」**，并通过 `backend/tests/e2e_pmo_full_loop.py` 六大 Skill 全链路 MySQL + RAG 实测验证

### 阶段 4：无人值守自动化（定时心跳 + 飞书/钉钉接入）（预计 1 次迭代）
- [ ] **后端定时调度器（Cron Heartbeat）**：在 FastAPI `lifespan` 启动轻量定时调度器（如 `APScheduler` 或守护线程），支持配置每 30 分钟自动执行巡检/熔断检查，并在 Web 控制台新增「定时任务」管理入口
- [ ] **IM 双向接入（按你实际用的平台：飞书 / 钉钉 / 企业微信）**：
  - 推送侧：通过环境变量 `PMO_IM_WEBHOOK_URL` 或 MCP 推送交互卡片；
  - 回调侧：在 `api_full.py` 新增 `POST /pmo/webhook/callback` 确定性路由端点（即 Gemini 方案里的 `master_router`），把卡片上的「确认接收 / 确认执行 / 验收通过 / 驳回 / 转派」按钮点击直接转入对应状态跃迁脚本，彻底实现零人工干预的全自动闭环。

---

## 五、质量与稳定性保障机制

1. **状态跃迁代码化（绝不信任大模型手改状态）**：所有状态变更只能通过 Skill 里的 Python 脚本执行，脚本严格校验 `from_status -> to_status` 白名单，非法跳态直接报错拦截。
2. **数据与 Skill 彻底隔离**：业务状态全存 MySQL（`pmo_*`），不往 `skills/` 目录写任何运行时数据；归档产物入 Qdrant 知识库。
3. **幂等防骚扰**：催办记录 `remind_count` 与 `last_active_at`，同阶段满 2 次自动转熔断，杜绝死循环刷屏。
4. **全程可审计**：所有关键动作自动写入 `pmo_audit_logs` 与平台 `audit_logs`，每阶段落地均配套容器内 E2E 自动化验证并提交 Git。
