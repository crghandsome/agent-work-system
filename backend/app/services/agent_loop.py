"""Agent 工作循环（ReAct）：让 Agent 真正"干事"。

循环：
    用户目标 → [LLM 决策：思考 + 选工具/给最终答案]
             → 若调工具：执行工具 → 观察结果 → 回到 LLM 决策
             → 若给答案：结束

LLM 通过结构化 JSON 决策：
    {"thought": "...", "action": "knowledge_search", "action_args": {...}}
    或
    {"thought": "...", "action": "final", "answer": "..."}

带步数上限、失败降级、轨迹记录。
"""
from __future__ import annotations

import json
import re

from sqlalchemy.orm import Session

from . import tool_registry
from .model_gateway import ModelGateway

LOOP_SYSTEM = """你是一个能自主使用工具的 Agent。你可以调用工具来完成用户目标。

可用工具：
{tools}

工作方式：
1. 先思考（thought）：分析用户目标，决定下一步。
2. 若需要工具，输出：
   {{"thought":"...", "action":"工具名", "action_args":{{...}}}}
3. 若已完成，输出最终答案：
   {{"thought":"...", "action":"final", "answer":"给用户的最终回答"}}

严格输出一个 JSON 对象，不要 markdown 代码块，不要其它文字。
请结合对话末尾的最新用户消息完成目标。
"""


def _load_skill_context(db, agent) -> str:
    """加载 Agent 装配的 Skill 指令（含 references）注入 ReAct 上下文。

    这是 Agent 的"作业指导书"——报告生成等 Skill 的详细步骤在这里，
    没有它 LLM 只能靠 description 猜，必然做不好。
    """
    from .artifact_store import load_skill_bundle
    from ..models import Skill

    parts = []
    for key in (agent.skill_keys or []):
        skill = db.query(Skill).filter(Skill.name == key, Skill.status == "published").first()
        if not skill:
            continue
        bundle = load_skill_bundle(skill.name, skill.artifact_sha256) if skill.artifact_sha256 else None
        if bundle and bundle.get("instructions"):
            body = bundle["instructions"]
            refs = ""
            for rel, text in bundle["references"].items():
                refs += f"\n\n#### references/{rel}\n{text}"
            scripts_note = f"\n（包内脚本 {bundle['scripts']} 可用 skill_script 工具执行）" if bundle["scripts"] else ""
            parts.append(f"## Skill: {skill.name}\n{skill.description}\n\n{body}{scripts_note}{refs}")
        else:
            # bundle 损坏/结构异常时降级用 DB 里的完整指令（真相源兜底）
            parts.append(f"## Skill: {skill.name}\n{skill.description}\n\n{skill.instructions}")
    return ("### 你装配的 Skill（必须严格按其中的步骤完成任务）\n" + "\n\n".join(parts)) if parts else ""


def _decide(db, system: str, messages: list[dict], model: str = "", emit=None) -> dict | None:
    """让 LLM 输出一步决策 JSON；同时把模型真实思考链（reasoning_content）流式输出。"""
    try:
        raw, usage, _ = ModelGateway(db).complete(system, messages, model=model)
        if "[mock-llm]" in raw:
            return None
        # 真实思考链：模型返回的 reasoning_content（MiniMax 等）
        real_reasoning = ""
        if isinstance(usage, dict):
            real_reasoning = (usage.get("reasoning_content") or "").strip()
        if real_reasoning and emit:
            emit({"type": "reasoning", "text": real_reasoning})
        start, end = raw.find("{"), raw.rfind("}")
        if start < 0 or end <= start:
            return None
        data = json.loads(raw[start:end + 1])
        if isinstance(data, dict):
            data["__reasoning__"] = real_reasoning
            return data
        return None
    except Exception:
        return None


def _prepare_plugin_context(
    db, agent, goal: str, *, session_key: str = "", history_input: list[dict] | None = None,
    active_model: str = "",
) -> tuple[str, list[dict], object]:
    """执行 Agent 挂载插件注册的前置 Cordis 生命周期钩子，产出注入 ReAct 的基础能力上下文。

    插件何时执行完全由自身注册的钩子（rag/before, rag/after, agent/pre-step, systemPrompt.section）决定。
    """
    from ..plugins.builtin import PluginContext
    from .run_service import run_pre_llm_pipeline

    ctx = PluginContext(
        session_key=session_key or f"{agent.name}:loop",
        user_input=goal,
        agent_id=agent.id,
        run_id="",
        history_input=list(history_input or []),
        active_model=str(active_model or ""),
    )
    traces = run_pre_llm_pipeline(db, agent, ctx, use_rag=True, force_rag=True)

    # 组装注入文本：意图 + 持久化记忆 + 检索（若已压缩则完整保留压缩结果）+ 插件策略指引
    parts = []
    if getattr(ctx, "intent", None):
        parts.append(f"意图识别：{ctx.intent}")
    if getattr(ctx, "memory", None) and "历史记忆（跨轮召回）" not in (getattr(ctx, "injected_system", "") or ""):
        parts.append("历史记忆（跨轮召回）：\n" + "\n".join(ctx.memory))
    if getattr(ctx, "retrieved_chunks", None):
        # 经过 compress_truncate 压缩后不再二次硬截断，未压缩时用 800 字兜底
        chunk_lim = 1200 if getattr(ctx, "compressed", False) else 800
        parts.append("知识库片段：\n" + "\n---\n".join(
            f"[{c.get('title','')}] {c.get('text','')[:chunk_lim]}" for c in ctx.retrieved_chunks[:8]))
    injected = getattr(ctx, "injected_system", "")
    if injected:
        parts.append("插件策略指引：\n" + injected)
    return ("\n\n".join(parts) if parts else ""), traces, ctx


def _load_team_member_context(db: Session, agent) -> str:
    """若当前 Agent 是某个团队的 Leader（或配置了 sub_agents），自动注入成员能力清单与派发 SOP。

    这样无论是在「智能对话」经团队入口触发，还是在「Playground」直接与主理 Agent 对话，
    Leader 都能清楚知道手下每个成员 Agent 的名称、职责与挂载 Skill，并通过 a2a_delegate 按需派发。
    """
    from ..models import Agent as AgentModel, Skill as SkillModel
    from . import agent_store

    managed_teams = [t for t in agent_store.list_teams() if t.get("leader") == agent.name]
    member_names: list[str] = []
    for t in managed_teams:
        for m in (t.get("members") or []):
            if m and m != agent.name and m not in member_names:
                member_names.append(m)
    for m in (getattr(agent, "sub_agents", None) or []):
        if m and m != agent.name and m not in member_names:
            member_names.append(m)
    if not member_names:
        return ""

    # 查询成员 Agent 的最新版本详情与 Skill 描述
    member_lines: list[str] = []
    for mname in member_names:
        row = (
            db.query(AgentModel)
            .filter(AgentModel.name == mname, AgentModel.status == "published")
            .order_by(AgentModel.version.desc())
            .first()
        )
        if not row:
            continue
        skill_notes = []
        for sk in (row.skill_keys or []):
            srow = db.query(SkillModel).filter(SkillModel.name == sk, SkillModel.status == "published").first()
            skill_notes.append(f"{sk}（{srow.description[:60]}）" if srow and srow.description else sk)
        sk_text = "；".join(skill_notes) if skill_notes else "无"
        member_lines.append(
            f"- 成员名称（a2a_delegate 的 agent_name 参数）：`{row.name}`\n"
            f"  职责：{row.description or '无'}\n"
            f"  挂载 Skill：{sk_text}"
        )
    if not member_lines:
        return ""

    team_header = "、".join(f"「{t['name']}」" for t in managed_teams) if managed_teams else "专属协作团队"
    return (
        f"### 你管理的团队（{team_header}）与可派发成员 Agent\n"
        + "\n".join(member_lines)
        + "\n\n【主理 Agent 调度规则】\n"
        "1. 收到任务后，先判断当前需求属于哪个环节，选择最匹配的 1 个或多个成员，调用工具 `a2a_delegate(agent_name=\"成员名称\", message=\"清晰具体的子任务描述与上下文\")` 实际派发。\n"
        "2. 按需派发：只调用当前阶段真正需要的成员，不要盲目调用无关成员；若任务涉及前后衔接（例如先立项再排期），可按顺序分步调用并把前一步结果传给下一步。\n"
        "3. 等成员返回真实执行结果后，由你统一汇总、提炼关键结论与交付物，清晰交付给调用方（主 Agent 或用户）。\n"
        "4. 如需了解平台其他已发布 Agent，也可随时调用 `list_agents` 工具查询。\n"
        "5. **越界快速退回**：如果传入的任务明显不属于你所管理团队的职责范围（例如查询外部业务系统如黔薪保、高德地图的实时数据或合规指标，应由主 Agent 自己调用 MCP 工具完成），严禁硬着头皮瞎派发或编造结果！请立即在第一步通过 `final` 回复，且回答必须以 `[OUT_OF_SCOPE]` 开头并简述原因，让主 Agent 立即接管处理。"
    )


def run_agent_loop(
    db: Session, agent, goal: str, *, max_steps: int = 8, on_event=None,
    history: list[dict] | None = None, model_override: str = "", session_id: str = "",
) -> dict:
    """执行 ReAct 循环，返回 {answer, steps, status}。

    steps: [{step, thought, action, action_args, observation, ms}, ...]
    插件上下文作为前置基础能力注入，不削弱自主调工具能力。
    on_event: 可选回调 on_event(dict)，实时产出 thought/tool/observation/content 事件，用于 SSE 流式展示。
    """

    def emit(ev: dict):
        if on_event:
            try:
                on_event(ev)
            except Exception:
                pass
    session_key = f"{agent.name}:{session_id or 'loop'}"
    prev_session_key = tool_registry.get_active_session_key()
    prev_emitter = tool_registry.get_active_event_emitter()
    tool_registry.set_active_session_context(session_key)
    tool_registry.set_active_event_emitter(emit)
    try:
        from . import zone_d_guard
        from .run_service import resolve_agent_mounted_plugins, run_lifecycle_hook

        tool_registry.init_builtin_tools()
        tools_desc = "\n".join(
            f"- {t['name']}: {t['description']} 参数: {json.dumps(t['parameters'], ensure_ascii=False)}"
            for t in tool_registry.list_tools_for_agent(db, agent)
        )
        system_loop = LOOP_SYSTEM.replace("{tools}", tools_desc)

        # Zone A（静态前缀）：身份强约束 + Agent system_prompt + Skill 指令 + 团队名录 + ReAct 工具定义
        role_and_prompt = (
            f"你是「{agent.name}」。职责：{agent.description or '见系统指令'}。\n"
            "只处理职责范围内的事；严禁越界处理、严禁编造外部系统数据或退化成通用助手。"
            "若收到的任务明显超出你的职责边界（例如向内部 PMO 专员查询黔薪保/高德等外部平台实时数据），"
            "请立即通过 `final` 结束并输出以 `[OUT_OF_SCOPE]` 开头的简短拒答说明，交还主 Agent 处理。"
        )
        if agent.system_prompt:
            role_and_prompt += "\n\n" + agent.system_prompt
        skill_context = _load_skill_context(db, agent)
        team_context = _load_team_member_context(db, agent)
        identity_static = "\n\n".join(p for p in (role_and_prompt, skill_context, team_context) if p)
        zone_a_text = identity_static + "\n\n---\n\n" + system_loop
        zone_a_parts = {
            "role_and_prompt": zone_d_guard.estimate_tokens(role_and_prompt),
            "skills": zone_d_guard.estimate_tokens(skill_context),
            "team": zone_d_guard.estimate_tokens(team_context),
            "tools_schema": zone_d_guard.estimate_tokens(system_loop),
        }

        effective_model = (model_override or "").strip() or (agent.model or "")
        mounted_plugins = resolve_agent_mounted_plugins(db, agent)
        zone_d_cfg = next((p["config"] for p in mounted_plugins if p["key"] == "compress_zone_d"), None)
        zone_d_active = zone_d_cfg is not None
        stm_active = any(p["key"] == "memory_short_term" for p in mounted_plugins)

        _raw_hist = [m for m in (history or []) if m.get("role") in ("user", "assistant") and m.get("content")]
        # 插件前置生命周期管线（rag/before -> rag -> rag/after -> agent/pre-step）
        _plugin_context, plugin_traces, plugin_ctx = _prepare_plugin_context(
            db, agent, goal, session_key=session_key, history_input=_raw_hist, active_model=effective_model,
        )

        # Zone B（低频只追加入区）：短期记忆主题目录与插件长期规则，严禁混入单轮 RAG/用户输入
        zone_b_parts: list[str] = []
        if getattr(plugin_ctx, "injected_system", ""):
            zone_b_parts.append(str(plugin_ctx.injected_system).strip())
        if getattr(plugin_ctx, "memory", None) and "历史记忆（跨轮召回）" not in (getattr(plugin_ctx, "injected_system", "") or ""):
            zone_b_parts.append("历史记忆（跨轮召回）：\n" + "\n".join(plugin_ctx.memory))
        zone_b_text = "\n\n".join(p for p in zone_b_parts if p).strip()
        full_system = zone_a_text + (f"\n\n### 短期记忆与插件策略指引\n{zone_b_text}" if zone_b_text else "")
        fallback_system = identity_static + (f"\n\n### 短期记忆与插件策略指引\n{zone_b_text}" if zone_b_text else "")

        wm_m = re.search(r"已归档至\s*#?(\d+)", zone_b_text)
        zone_b_meta = {
            "topics_count": len(re.findall(r"\[T_\w+\]", zone_b_text)),
            "archived_watermark_seq": int(wm_m.group(1)) if wm_m else 0,
        }

        # 每个插件作为独立的前置步骤（step=阶段名，兼容原轨迹格式；index=序号）
        steps = [{"step": t["stage"], "index": i, "thought": "", "action": t["stage"],
                  "action_args": {}, "observation": str(t.get("result") or t.get("error") or "")[:500],
                  "plugin": t.get("plugin", "")}
                 for i, t in enumerate(plugin_traces, 1)]
        # 若 before_llm 插件直接拦截请求，不调用 LLM，立刻返回安全提示
        if getattr(plugin_ctx, "_blocked", False):
            msg_block = getattr(plugin_ctx, "_block_message", "请求已被安全插件拦截")
            emit({"type": "content", "text": msg_block})
            return {"answer": msg_block, "steps": steps, "status": "succeeded", "files": [], "context_usage": {}}

        # Zone C（近期活动对话热窗口）：优先用短期记忆裁剪后的热窗口，否则按配置窗口兜底
        from ..config import get_settings
        if getattr(plugin_ctx, "hot_history", None) is not None:
            _hist = list(plugin_ctx.hot_history)
        else:
            _limit = get_settings().llm_history_limit
            _hist = _raw_hist[-_limit:] if _limit > 0 else _raw_hist

        # Zone D（尾部易变挂载区）：意图 + 当轮 RAG 检索片段/压缩视图 + 当轮用户输入/压缩视图
        rag_raw_text = ""
        if getattr(plugin_ctx, "retrieved_chunks", None):
            chunk_lim = 1200 if getattr(plugin_ctx, "compressed", False) else 800
            rag_raw_text = "知识库片段：\n" + "\n---\n".join(
                f"[{c.get('title','')}] {c.get('text','')[:chunk_lim]}" for c in plugin_ctx.retrieved_chunks[:8]
            )
        rag_view_text = str(getattr(plugin_ctx, "zone_d_rag_view", "") or "").strip() or rag_raw_text
        user_view_text = str(getattr(plugin_ctx, "zone_d_user_view", "") or "").strip() or goal
        intent_line = f"[意图识别：{plugin_ctx.intent}]\n\n" if getattr(plugin_ctx, "intent", None) else ""
        zone_d_initial_parts = [p for p in (rag_view_text, user_view_text) if p]
        zone_d_initial = intent_line + "\n\n".join(zone_d_initial_parts)

        zone_d_start_idx = len(_hist)
        messages = [*_hist, {"role": "user", "content": zone_d_initial}]

        raw_user_tokens = zone_d_guard.estimate_tokens(goal)
        raw_rag_tokens = zone_d_guard.estimate_tokens(rag_raw_text)
        raw_tool_tokens_acc = 0
        zd_initial_user_tokens = zone_d_guard.estimate_tokens(user_view_text)
        zd_initial_rag_tokens = zone_d_guard.estimate_tokens(rag_view_text) + zone_d_guard.estimate_tokens(intent_line)

        answer, status = "", "failed"
        delivered_files: list[dict] = []   # 本次运行交付的文件
        call_counts: dict[str, int] = {}   # 工具调用次数（检测循环）
        seen_recall_sigs: set[str] = set() # 本轮短期记忆召回参数去重（防同参数重复调用）
        seen_buf_sigs: set[str] = set()    # 本轮 Zone D 游标精读参数去重
        buf_reads_count = 0
        last_context_usage: dict = {}

        def _scan_delivered(obs_text: str) -> None:
            for line in str(obs_text or "").splitlines():
                if line.startswith("[交付文件]"):
                    parts = [p.strip() for p in line[len("[交付文件]"):].split("|")]
                    if len(parts) >= 2:
                        f = {"name": parts[0], "url": parts[1],
                             "size": int(parts[2]) if len(parts) > 2 and parts[2].isdigit() else 0}
                        if f not in delivered_files:
                            delivered_files.append(f)
                        emit({"type": "file", **f})

        def _build_and_emit_usage(req_msgs: list[dict], *, aged_cnt: int = 0, cb_level: int = 0) -> dict:
            pad = zone_d_guard.load_scratchpad_with_disk_fallback(session_key, agent_id=agent.id) if zone_d_active else None
            if pad is not None:
                pad.aged_steps_count = max(pad.aged_steps_count, aged_cnt)
                pad.buffer_reads_count = max(pad.buffer_reads_count, buf_reads_count)
            z_c = req_msgs[:zone_d_start_idx] if zone_d_start_idx <= len(req_msgs) else req_msgs
            z_d_tail = req_msgs[zone_d_start_idx + 1:] if zone_d_start_idx + 1 <= len(req_msgs) else []
            tool_obs_tk = sum(
                zone_d_guard.estimate_tokens(str(m.get("content") or ""))
                for m in z_d_tail if m.get("role") == "user"
            )
            react_dec_tk = sum(
                zone_d_guard.estimate_tokens(str(m.get("content") or ""))
                for m in z_d_tail if m.get("role") == "assistant"
            )
            init_d_msg = str(req_msgs[zone_d_start_idx].get("content") or "") if 0 <= zone_d_start_idx < len(req_msgs) else ""
            # 若终极熔断二/三级改写了 zone_d_initial，则按比例反映到 current_user_tokens
            eff_user_tk = min(zd_initial_user_tokens, zone_d_guard.estimate_tokens(init_d_msg)) if init_d_msg else 0
            eff_rag_tk = max(0, zone_d_guard.estimate_tokens(init_d_msg) - eff_user_tk) if rag_view_text or intent_line else 0
            snap = zone_d_guard.build_context_usage_snapshot(
                model=effective_model,
                cfg=zone_d_cfg,
                zone_a_parts=zone_a_parts,
                zone_b_tokens=zone_d_guard.estimate_tokens(zone_b_text),
                zone_b_meta=zone_b_meta,
                zone_c_messages=z_c,
                zone_d_user_tokens=eff_user_tk,
                zone_d_rag_tokens=eff_rag_tk,
                zone_d_tool_tokens=tool_obs_tk,
                zone_d_react_decision_tokens=react_dec_tk,
                raw_user_tokens=raw_user_tokens,
                raw_rag_tokens=raw_rag_tokens,
                raw_tool_tokens=raw_tool_tokens_acc,
                pad=pad,
                plugin_active=zone_d_active,
                stm_active=stm_active,
                aged_steps_count=aged_cnt,
                circuit_breaker_level=cb_level,
            )
            emit({"type": "context_usage", "usage": snap})
            return snap

        req_sys, req_msgs = full_system, messages
        for i in range(max_steps):
            step_no = len(plugin_traces) + i + 1
            if zone_d_active:
                stub_cap = int((zone_d_cfg or {}).get("zone_d_react_stub_max_tokens") or 250)
                req_msgs, aged_cnt = zone_d_guard.age_react_messages(messages, zone_d_start_idx, stub_max_tokens=stub_cap)
                req_sys, req_msgs, cb_level = zone_d_guard.enforce_pre_gateway_circuit_breaker(
                    full_system, req_msgs, zone_d_start_idx, model=effective_model, cfg=zone_d_cfg,
                )
            else:
                req_sys, req_msgs, aged_cnt, cb_level = full_system, messages, 0, 0
            last_context_usage = _build_and_emit_usage(req_msgs, aged_cnt=aged_cnt, cb_level=cb_level)

            decision = _decide(db, req_sys, req_msgs, model=effective_model, emit=emit)
            if not decision:
                # LLM 决策失败：降级用一次普通回答
                raw, _, _ = ModelGateway(db).complete(fallback_system, req_msgs, model=effective_model)
                answer = "" if "[mock-llm]" in raw else raw
                status = "succeeded" if answer else "failed"
                steps.append({"step": "fallback", "index": step_no, "thought": "",
                              "action": "fallback", "action_args": {},
                              "observation": "LLM未返回结构化决策，降级直答"})
                break

            thought = str(decision.get("thought", ""))
            action = str(decision.get("action", ""))
            step = {"step": action or "final", "index": step_no, "thought": thought,
                    "action": action, "action_args": decision.get("action_args", {})}
            # 实时输出：每一步的思考
            if thought:
                emit({"type": "thought", "index": step_no, "text": thought})

            if action == "final" or not action:
                answer = str(decision.get("answer", ""))
                if not answer:
                    # LLM 给了 decision 但没填 answer（网关异常时常见）：降级直答
                    raw, _, _ = ModelGateway(db).complete(fallback_system, req_msgs, model=effective_model)
                    answer = "" if "[mock-llm]" in raw else raw
                    step["action"] = "fallback"
                    step["observation"] = "LLM未给出答案，降级直答"
                status = "succeeded" if answer else "failed"
                steps.append(step)
                if answer:
                    emit({"type": "content", "text": answer})
                break

            args = decision.get("action_args") or {}
            # ── before_tool 钩子：工具权限拦截或参数改写 ──
            bt_state, bt_traces = run_lifecycle_hook(db, agent, plugin_ctx, "before_tool",
                                                     {"tool": action, "args": args})
            for tr in bt_traces:
                steps.append({"step": "before_tool", "index": len(steps) + 1, "thought": "",
                              "action": "before_tool", "action_args": {"tool": action},
                              "observation": str(tr.get("result") or tr.get("error") or "")[:500],
                              "plugin": tr.get("plugin", "")})
            args = bt_state.get("args", args)
            step["action_args"] = args
            # 实时输出：即将调用的工具
            emit({"type": "tool", "index": step_no, "action": action, "args": args})
            # 循环检测：同一工具调用超过 2 次，强制提示 LLM 换策略或收尾
            call_counts[action] = call_counts.get(action, 0) + 1
            if bt_state.get("block"):
                observation = f"[插件拦截] {bt_state.get('block_message') or '禁止调用该工具'}"
            else:
                dup_recall = False
                dup_buf = False
                if action == "recall_short_term_memory" and isinstance(args, dict):
                    recall_sig = json.dumps({
                        "topic_id": str(args.get("topic_id") or "").strip(),
                        "turn_range": str(args.get("turn_range") or "").strip(),
                        "query": str(args.get("query") or "").strip(),
                    }, sort_keys=True, ensure_ascii=False)
                    if recall_sig in seen_recall_sigs:
                        dup_recall = True
                    else:
                        seen_recall_sigs.add(recall_sig)
                elif action == "read_zone_d_buffer" and isinstance(args, dict):
                    buf_sig = json.dumps({
                        "buf_id": str(args.get("buf_id") or "").strip(),
                        "line_range": str(args.get("line_range") or "").strip(),
                        "keyword": str(args.get("keyword") or "").strip(),
                        "json_filter": str(args.get("json_filter") or "").strip(),
                        "offset": int(args.get("offset") or 0),
                    }, sort_keys=True, ensure_ascii=False)
                    if buf_sig in seen_buf_sigs:
                        dup_buf = True
                    else:
                        seen_buf_sigs.add(buf_sig)
                if dup_recall:
                    observation = "该区间原文已在上方工具结果中完整提供，请直接基于已有原文作答，无需重复调取。"
                elif dup_buf:
                    observation = "该暂存句柄的相同切片已在上方工具结果中提供，请直接基于已有内容继续分析或换不同区间/偏移量读取。"
                else:
                    if action == "read_zone_d_buffer":
                        buf_reads_count += 1
                    raw_observation = tool_registry.invoke(db, agent, action, args)
                    raw_obs_str = str(raw_observation)
                    raw_tool_tokens_acc += zone_d_guard.estimate_tokens(raw_obs_str)
                    _scan_delivered(raw_obs_str)
                    # P1 实时事件透传：plan_manage 进度板 + ask_user 人机挂起
                    from . import p1_tools_service
                    plan_ev = p1_tools_service.extract_plan_event(raw_obs_str)
                    if plan_ev:
                        emit({"type": "plan", **plan_ev})
                    ask_ev = p1_tools_service.extract_ask_user_event(raw_obs_str)
                    if ask_ev:
                        emit({"type": "ask_user", **ask_ev})
                        step["observation"] = raw_obs_str[:2000]
                        steps.append(step)
                        answer = p1_tools_service.format_ask_user_reply(ask_ev)
                        emit({"type": "content", "text": answer})
                        break
                    # ── after_tool 钩子：工具结果脱敏/过滤/Zone D 压缩/审计 ──
                    at_state, at_traces = run_lifecycle_hook(db, agent, plugin_ctx, "after_tool",
                                                             {"tool": action, "args": args, "observation": raw_obs_str})
                    for tr in at_traces:
                        steps.append({"step": "after_tool", "index": len(steps) + 1, "thought": "",
                                      "action": "after_tool", "action_args": {"tool": action},
                                      "observation": str(tr.get("result") or tr.get("error") or "")[:500],
                                      "plugin": tr.get("plugin", "")})
                    if at_state.get("block"):
                        observation = f"[插件拦截] {at_state.get('block_message') or '工具结果已被拦截'}"
                    elif isinstance(at_state.get("observation"), str):
                        observation = at_state["observation"]
                    else:
                        observation = raw_observation
            step["observation"] = str(observation)[:2000]
            steps.append(step)
            # 实时输出：工具执行结果
            emit({"type": "observation", "index": step_no, "action": action,
                  "text": str(observation)[:1500]})
            # 交付文件（压缩后再扫一次兼容插件改写后的交付行，已去重）
            _scan_delivered(str(observation))
            # 把观察回灌给 LLM 继续决策（recall/buffer 原文仅驻留 Zone D 本轮 messages）
            messages.append({"role": "assistant", "content": json.dumps(decision, ensure_ascii=False)})
            hint = ""
            if call_counts[action] >= 2:
                hint = (f"\n\n⚠️ 工具「{action}」已连续调用 {call_counts[action]} 次。"
                        "不要再用相同参数重复调用：要么换不同工具/参数，要么基于已有信息直接给出 final 答案。")
            messages.append({"role": "user", "content":
                             f"工具「{action}」的结果：\n{observation}\n\n继续你的决策。{hint}"})

        def _clean(a: str) -> str:
            """降级直答若又吐出 ReAct JSON，提取其中的 answer/thought 或重写，绝不把 JSON 原文给用户。"""
            a = (a or "").strip()
            if not (a.startswith("{") and a.endswith("}")):
                return a
            try:
                d = json.loads(a)
                if isinstance(d, dict):
                    return str(d.get("answer") or d.get("thought") or "").strip()
            except Exception:
                pass
            return ""

        if status == "failed" or not answer or (answer.startswith("{") and answer.endswith("}")):
            # 步数耗尽/答案仍是决策 JSON：用已收集的工具结果做一次干净总结
            observations = [s.get("observation", "") for s in steps if s.get("observation")]
            if observations:
                summary = "\n---\n".join(observations[-5:])
                file_note = ""
                if delivered_files:
                    file_note = "\n已生成文件：" + "、".join(f["name"] for f in delivered_files) + "（见下方下载卡片）"
                try:
                    raw, _, _ = ModelGateway(db).complete(
                        fallback_system,
                        [{"role": "user", "content":
                          f"用户目标：{user_view_text}\n\n已执行步骤获取的信息：\n{summary}{file_note}\n\n"
                          "请直接用自然语言向用户总结结果（不要输出任何JSON或代码块）；"
                          "若信息不足，如实说明缺什么。"}],
                        model=effective_model,
                    )
                    answer = _clean("" if "[mock-llm]" in raw else raw)
                    status = "succeeded" if answer else status
                except Exception:
                    pass
            if not answer:
                answer = _clean(answer) or "任务未在限定步数内完成，且网关未返回可用结果。请稍后重试或简化需求。"
                status = "succeeded" if answer and "网关未返回" not in answer else "failed"
        else:
            answer = _clean(answer) or answer

        # 构造轻量 tool_digest（Zone D 阅后即焚：recall 与 buffer 精读仅保留参数与字符量摘要）
        tool_digest: list[dict] = []
        for st in steps:
            act = st.get("action") or ""
            if not act or act in ("final", "fallback", "rag", "rag/before", "rag/after", "agent/pre-step", "before_tool", "after_tool"):
                continue
            if act in ("recall_short_term_memory", "read_zone_d_buffer"):
                tool_digest.append({
                    "tool": act,
                    "args": st.get("action_args") or {},
                    "chars": len(str(st.get("observation") or "")),
                })
            else:
                tool_digest.append({
                    "tool": act,
                    "args": st.get("action_args") or {},
                    "brief": str(st.get("observation") or "")[:120],
                })

        # ── after_llm 钩子：确保 user_input 为 100% 原文以便短期记忆无损归档，并触发 Zone D 暂存清理 ──
        plugin_ctx.user_input = goal
        plugin_ctx.active_model = effective_model
        al_state, al_traces = run_lifecycle_hook(
            db, agent, plugin_ctx, "after_llm", {"answer": answer, "tool_digest": tool_digest, "model": effective_model},
        )
        if al_state.get("block"):
            answer = str(al_state.get("block_message") or "回答触发合规策略，已拦截")
        elif isinstance(al_state.get("answer"), str):
            answer = al_state["answer"]
        for ah in al_traces:
            steps.append({"step": ah["stage"], "index": len(steps) + 1, "thought": "",
                          "action": ah["stage"], "action_args": {},
                          "observation": str(ah.get("result") or ah.get("error") or "")[:300],
                          "plugin": ah.get("plugin", "")})
        return {"answer": answer, "steps": steps, "status": status, "files": delivered_files, "context_usage": last_context_usage}
    finally:
        if "zone_d_active" in locals() and zone_d_active:
            try:
                zone_d_guard.clear_turn_scratch(session_key, agent.id)
            except Exception:
                pass
        tool_registry.set_active_session_context(prev_session_key)
        tool_registry.set_active_event_emitter(prev_emitter)
