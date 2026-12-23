"""主 Agent 编排服务（对话式多 Agent 协作）。

流程：用户消息 → 主 Agent 意图判断（路由决策）→ 命中专业 Agent 则经 A2A 内部任务分发
→ 收集子 Agent 结果 → 主 Agent 综合处理 → 回复用户（带委托轨迹）。

- 路由决策：优先 LLM 结构化输出；不可用时回退到关键词规则路由
- 分发统一走 a2a_service.run_internal_task（幂等/trace/委托链复用 A2A 基础设施）
- 子 Agent 失败不阻断：结果里标记失败原因，主 Agent 综合时如实说明
"""
from __future__ import annotations

import json
import re

from sqlalchemy.orm import Session

from ..config import get_settings
from ..models import A2ATask, Agent, OrchestratorSession, new_id
from . import a2a_service, rag_service
from .audit_service import audit
from .model_gateway import ModelGateway
from .model_gateway import MODEL_CATALOG as _CATALOG

ROUTE_SYSTEM = """你是多 Agent 系统的通用型调度主 Agent。你自己能回答任何问题；只有当用户消息与某个专业 Agent 的职责明确相关、且该 Agent 能做得更好时，才把任务分发给它。
当前可用的专业 Agent 及职责：
{agents}

严格输出 JSON（不要 markdown）：{{"agent": "<名称或null>", "reason": "一句话理由"}}
- 与某 Agent 职责强相关（如产品 FAQ、专项检索）→ 填其名称
- 普通问答、闲聊、创作、数学、通用知识 → agent 填 null，由你自己直接回答"""
SUMMARY_SYSTEM = """你是主 Agent，负责把专业 Agent 的处理结果综合成给用户的最终回复。
要求：1) 直接回答用户问题；2) 标明哪些结论来自哪个专业 Agent；3) 专业 Agent 失败的部分如实说明；4) 简洁。"""


def _published_agents(db: Session) -> list[Agent]:
    # 每个 name 取最新版本
    rows = (db.query(Agent).filter(Agent.status == "published")
            .order_by(Agent.name, Agent.version.desc()).all())
    latest: dict[str, Agent] = {}
    for a in rows:
        latest.setdefault(a.name, a)
    return list(latest.values())


def _resolve_orchestrator(db: Session, agent_id: str | None) -> tuple[Agent | None, list[Agent]]:
    """解析对话主 Agent 与其子 Agent 名单。

    - 指定 agent_id：必须是 published 且 is_orchestrator；子名单用其 sub_agents
    - 未指定：回退用全部 published 专业 Agent（兼容旧流程）
    """
    if agent_id:
        orch = (
            db.query(Agent)
            .filter(Agent.id == agent_id, Agent.status == "published", Agent.is_orchestrator.is_(True))
            .order_by(Agent.version.desc())
            .first()
        )
        if orch is None:
            return None, []
        subs = [a for a in _published_agents(db)
                if a.name in set(orch.sub_agents or []) and not a.is_orchestrator]
        return orch, subs
    return None, [a for a in _published_agents(db) if not a.is_orchestrator]


def _llm_route(db: Session, text: str, agents: list[Agent], persona: str = "") -> dict | None:
    names = "\n".join(f"- {a.name}: {a.description or a.system_prompt[:60]}" for a in agents)
    system = (persona + "\n\n" if persona else "") + ROUTE_SYSTEM.replace("{agents}", names)
    try:
        raw, _, _u = ModelGateway(db).complete(
            system,
            [{"role": "user", "content": f"用户消息: {text}"}],
        )
        if "[mock-llm]" in raw:
            return None
        start, end = raw.find("{"), raw.rfind("}")
        if start < 0 or end <= start:
            return None
        data = json.loads(raw[start : end + 1])
        return data if isinstance(data, dict) else None
    except Exception:
        return None


def _rule_route(text: str, agents: list[Agent]) -> dict:
    """关键词规则路由（LLM 不可用时的回退）：只按用户文本命中情况路由。"""
    text_l = text.lower()
    # 关键词 → 路由目标名片段
    ROUTE_KW = [
        (["试用期", "定价", "价格", "多少钱", "产品", "客服", "支持", "faq", "常见问题"], ["faq", "product", "customer"]),
        (["查", "找", "检索", "搜索", "知识", "文档", "资料"], ["search", "kb", "knowledge", "faq", "rag"]),
    ]
    for keywords, name_hints in ROUTE_KW:
        if not any(kw in text_l for kw in keywords):
            continue
        # 在命中该话题组的 Agent 中优先选名字/描述匹配的
        for a in agents:
            a_l = (a.name + " " + (a.description or "")).lower()
            if any(h in a_l for h in name_hints):
                return {"agent": a.name, "reason": f"用户文本命中关键词，路由到 {a.name}", "need_more": None}
    return {"agent": None, "reason": "无匹配专业 Agent，由主 Agent 直接回答", "need_more": None}


GENERAL_SYSTEM = ("你是一个通用型智能助手：任何问题都直接、专业地回答。"
                  "日常问答时无需主动提及内部分发机制；但当用户询问你的能力、能调用哪些智能体/团队、"
                  "有哪些专业助手或 MCP 工具可用时，必须如实列出下方「可协作的专业 Agent」与「已接入的 MCP 服务与工具」清单，不要否认。"
                  "输出要求：使用简洁的自然语言和中文标点，不要使用 Markdown 语法（如 **、#、- 列表符号）；"
                  "不要在回答中使用 emoji 或特殊 decorative 符号。用简短的中文句子和常规标点表达。"
                  "若下方提供了工具执行结果或知识库检索结果，优先依据其真实结果回答并注明来源；没有则凭自身知识回答，不要编造。")


def _delivered_files(text: str) -> list[dict]:
    """从工具输出里解析 [交付文件] 标记，生成 file 事件载荷。"""
    out = []
    for line in (text or "").splitlines():
        if line.startswith("[交付文件]"):
            parts = [p.strip() for p in line[len("[交付文件]"):].split("|")]
            if len(parts) >= 2:
                out.append({"name": parts[0], "url": parts[1],
                            "size": int(parts[2]) if len(parts) > 2 and parts[2].isdigit() else 0})
    return out


def _hist(history: list[dict]) -> list[dict]:
    """按配置的上下文窗口保留对话历史（0=不截断）。"""
    from ..config import get_settings
    limit = get_settings().llm_history_limit
    return history if limit <= 0 else history[-limit:]


def _orch_stm_pre(db: Session, session: OrchestratorSession, user_text: str) -> tuple[str, list[dict], dict | None]:
    """智能对话前置短期记忆加载：注入 Zone B 主题目录并裁剪 Zone C 热历史。"""
    from ..models import Plugin
    from ..plugins.builtin import PluginContext, ShortTermMemoryPlugin
    from . import plugin_runtime_client
    from .run_service import _apply_node_context_result, _context_payload, _has_cordis_bundle

    row = db.query(Plugin).filter(Plugin.key == "memory_short_term", Plugin.enabled.is_(True)).first()
    if row is None:
        return "", _hist(session.history), None

    cfg = dict(row.config or {})
    sk = f"orchestrator:{session.id}"
    hist_in = [m for m in (session.history or []) if m.get("role") in ("user", "assistant") and m.get("content")]
    ctx = PluginContext(session_key=sk, user_input=user_text, agent_id="orchestrator", history_input=hist_in)

    used_node = False
    if _has_cordis_bundle("memory_short_term"):
        try:
            res = plugin_runtime_client.run_hook(
                "orchestrator",
                [{"key": "memory_short_term", "slot": "memory", "config": cfg}],
                "before_llm",
                context=_context_payload(ctx, "orchestrator"),
            )
            _apply_node_context_result(ctx, res)
            used_node = True
        except Exception:
            used_node = False
    if not used_node:
        ShortTermMemoryPlugin().apply(ctx, cfg)

    active_hist = list(ctx.hot_history) if ctx.hot_history is not None else _hist(session.history)
    zone_b_parts = []
    # 同步加载跨会话长期记忆（Neo4j 本体图谱 Zone B 红线与轻量导航目录）
    ltm_row = db.query(Plugin).filter(Plugin.key == "memory_long_term", Plugin.enabled.is_(True)).first()
    if ltm_row is not None:
        try:
            from ..plugins.builtin import LongTermMemoryPlugin
            ltm_ctx = PluginContext(session_key=sk, user_input=user_text, agent_id="orchestrator")
            LongTermMemoryPlugin().apply(ltm_ctx, dict(ltm_row.config or {}))
            if ltm_ctx.injected_system:
                zone_b_parts.append(str(ltm_ctx.injected_system).strip())
        except Exception:
            pass
    if ctx.injected_system:
        zone_b_parts.append(str(ctx.injected_system).strip())
    zone_b = "\n\n".join(p for p in zone_b_parts if p).strip()
    return zone_b, active_hist, {"cfg": cfg, "ctx": ctx}


def _orch_stm_post(stm_state: dict | None, user_text: str, reply: str, tool_digest: list[dict] | None = None, model: str = "") -> None:
    """智能对话后置短期记忆落盘：无损追加轮次、否定词实时轻钩子、达高水位触发主题压缩。"""
    if not stm_state:
        return
    from ..plugins.builtin import ShortTermMemoryPlugin
    from . import plugin_runtime_client
    from .run_service import _context_payload, _has_cordis_bundle

    cfg = stm_state["cfg"]
    ctx = stm_state["ctx"]
    ctx.user_input = user_text
    ctx.tool_digest = list(tool_digest or [])
    ctx.active_model = str(model or "")

    if _has_cordis_bundle("memory_short_term"):
        try:
            plugin_runtime_client.run_hook(
                "orchestrator",
                [{"key": "memory_short_term", "slot": "memory", "config": cfg}],
                "after_llm",
                context=_context_payload(ctx, "orchestrator"),
                hook_data={"answer": reply, "tool_digest": ctx.tool_digest, "model": str(model or "")},
            )
            return
        except Exception:
            pass
    try:
        ShortTermMemoryPlugin().after_run(ctx, reply, cfg)
    except Exception:
        pass


def _compact_tool_digest(tool_observations: list[dict]) -> list[dict]:
    digest: list[dict] = []
    for o in tool_observations or []:
        act = str(o.get("action") or "")
        if not act:
            continue
        if act in ("recall_short_term_memory", "recall_ontology_memory", "read_zone_d_buffer"):
            digest.append({"tool": act, "args": o.get("args") or {}, "chars": len(str(o.get("result") or ""))})
        else:
            digest.append({"tool": act, "args": o.get("args") or {}, "brief": str(o.get("result") or "")[:120]})
    return digest


def _extract_zone_b_meta(zone_b: str) -> dict:
    wm_m = re.search(r"已归档至\s*#?(\d+)", zone_b or "")
    return {
        "topics_count": len(re.findall(r"\[T_\w+\]", zone_b or "")),
        "archived_watermark_seq": int(wm_m.group(1)) if wm_m else 0,
    }


def _orch_zone_d_config(db: Session) -> dict | None:
    from ..models import Plugin

    row = db.query(Plugin).filter(Plugin.key == "compress_zone_d", Plugin.enabled.is_(True)).first()
    if row is None:
        return None
    return dict(row.config or {})


def _orch_zone_d_pre(
    db: Session,
    session: OrchestratorSession,
    user_text: str,
    *,
    zone_a_tokens: int,
    zone_b_text: str,
    stm_hist: list[dict],
    rag_hits: list[dict],
    model: str = "",
) -> tuple[str, str, str, dict | None]:
    """智能对话前置 Zone D 防爆 gate：未超限直通；超限先存原件再提取骨架入 Zone D。"""
    from ..plugins.builtin import PluginContext, ZoneDCompressorPlugin
    from . import plugin_runtime_client, zone_d_guard
    from .run_service import _apply_node_context_result, _context_payload, _has_cordis_bundle

    raw_rag_block = ""
    if rag_hits:
        raw_rag_block = "知识库检索结果：\n" + "\n---\n".join(f"[{h['title']}] {h['text']}" for h in rag_hits)

    cfg = _orch_zone_d_config(db)
    if cfg is None:
        return user_text, raw_rag_block, zone_b_text, None

    sk = f"orchestrator:{session.id}"
    tokens_b = zone_d_guard.estimate_tokens(zone_b_text)
    tokens_c = sum(zone_d_guard.estimate_tokens(str(m.get("content") or "")) for m in (stm_hist or []))
    budget_info = zone_d_guard.compute_zone_d_budget(zone_a_tokens, tokens_b, tokens_c, cfg, model=model)
    ctx = PluginContext(
        session_key=sk,
        user_input=user_text,
        raw_user_input=user_text,
        agent_id="orchestrator",
        injected_system="",
        hot_history=list(stm_hist or []),
        retrieved_chunks=list(rag_hits or []),
        active_model=str(model or ""),
        zone_d_budget=int(budget_info["budget_d"]),
    )

    used_node = False
    if _has_cordis_bundle("compress_zone_d"):
        try:
            res = plugin_runtime_client.run_hook(
                "orchestrator",
                [{"key": "compress_zone_d", "slot": "compress", "config": cfg}],
                "before_llm",
                context=_context_payload(ctx, "orchestrator"),
            )
            _apply_node_context_result(ctx, res)
            used_node = True
        except Exception:
            used_node = False
    if not used_node:
        ZoneDCompressorPlugin().apply(ctx, cfg)
        zd_hint = (
            "Zone D 防爆压缩已启用：若某次用户输入、知识库片段或工具返回显示为 `[Zone D 压缩视图 | 句柄: D_xxx]`，"
            "说明完整原文已无损暂存于内存；需要核对折叠区明细时请调用 `read_zone_d_buffer` 切片精读，严禁凭摘要猜测。"
        )
        ctx.injected_system = zd_hint

    zd_zone_b = str(getattr(ctx, "injected_system", "") or "").strip()
    merged_zone_b = zone_b_text
    if zd_zone_b and zd_zone_b not in merged_zone_b:
        merged_zone_b = (merged_zone_b + "\n\n" + zd_zone_b).strip() if merged_zone_b else zd_zone_b

    user_view = str(getattr(ctx, "zone_d_user_view", "") or "").strip() or user_text
    rag_view = str(getattr(ctx, "zone_d_rag_view", "") or "").strip() or raw_rag_block
    return user_view, rag_view, merged_zone_b, {
        "cfg": cfg,
        "ctx": ctx,
        "raw_rag_block": raw_rag_block,
        "session_key": sk,
    }


def _orch_zone_d_after_tool(zd_state: dict | None, action: str, args: dict, obs: str) -> str:
    if not zd_state or action in ("read_zone_d_buffer", "recall_short_term_memory"):
        return str(obs or "")
    from ..plugins.builtin import ZoneDCompressorPlugin
    from . import plugin_runtime_client
    from .run_service import _context_payload, _has_cordis_bundle

    cfg = zd_state["cfg"]
    ctx = zd_state["ctx"]
    if _has_cordis_bundle("compress_zone_d"):
        try:
            res = plugin_runtime_client.run_hook(
                "orchestrator",
                [{"key": "compress_zone_d", "slot": "compress", "config": cfg}],
                "after_tool",
                context=_context_payload(ctx, "orchestrator"),
                hook_data={"tool": action, "args": args or {}, "observation": str(obs or "")},
            )
            if isinstance(res.get("zone_d_stats"), dict) and res["zone_d_stats"]:
                ctx.zone_d_stats = res["zone_d_stats"]
            if isinstance(res.get("observation"), str):
                return res["observation"]
        except Exception:
            pass
    try:
        out = ZoneDCompressorPlugin().after_tool(ctx, action, args or {}, str(obs or ""), cfg)
        if isinstance(out.get("observation"), str):
            return out["observation"]
    except Exception:
        pass
    return str(obs or "")


def _orch_zone_d_post(zd_state: dict | None, reply: str = "", model: str = "") -> None:
    if not zd_state:
        return
    from ..plugins.builtin import ZoneDCompressorPlugin
    from . import plugin_runtime_client, zone_d_guard
    from .run_service import _context_payload, _has_cordis_bundle

    cfg = zd_state["cfg"]
    ctx = zd_state["ctx"]
    sk = zd_state["session_key"]
    ctx.active_model = str(model or "")
    if _has_cordis_bundle("compress_zone_d"):
        try:
            plugin_runtime_client.run_hook(
                "orchestrator",
                [{"key": "compress_zone_d", "slot": "compress", "config": cfg}],
                "after_llm",
                context=_context_payload(ctx, "orchestrator"),
                hook_data={"answer": reply, "model": str(model or "")},
            )
        except Exception:
            pass
    try:
        ZoneDCompressorPlugin().after_run(ctx, reply, cfg)
    except Exception:
        pass
    try:
        zone_d_guard.clear_turn_scratch(sk, "orchestrator")
    except Exception:
        pass


def _build_orch_zone_d_turn_and_snapshot(
    session: OrchestratorSession,
    *,
    zone_a_text: str,
    zone_a_parts: dict[str, int],
    zone_b_full: str,
    stm_hist: list[dict],
    stm_active: bool,
    user_text: str,
    user_view: str,
    rag_hits: list[dict],
    rag_view_block: str,
    zd_state: dict | None,
    tool_observations: list[dict],
    raw_tool_tokens: int,
    buf_reads_count: int,
    model: str = "",
) -> tuple[str, list[dict], dict]:
    """按严格四区物理布局（Zone A -> Zone B -> Zone C -> Zone D）组装最终 LLM 请求并生成上下文计量快照。"""
    from . import zone_d_guard

    zd_active = zd_state is not None
    zd_cfg = zd_state["cfg"] if zd_state else None
    raw_rag_block = (
        ("知识库检索结果：\n" + "\n---\n".join(f"[{h['title']}] {h['text']}" for h in rag_hits))
        if rag_hits else ""
    )

    aged_steps_cnt = 0
    tool_block = ""
    if tool_observations:
        last_idx = len(tool_observations) - 1
        formatted_obs: list[str] = []
        for i, o in enumerate(tool_observations):
            res_s = str(o.get("result") or "")
            if zd_active and i < last_idx and zone_d_guard.estimate_tokens(res_s) > 260:
                res_s = zone_d_guard._make_step_stub(res_s, stub_max_tokens=250)
                aged_steps_cnt += 1
            formatted_obs.append(
                f"[{o['action']}] 参数={json.dumps(o['args'], ensure_ascii=False)}\n返回={res_s}"
            )
        tool_block = "\n\nMCP/工具调用结果（请据此真实结果回答用户）：\n" + "\n---\n".join(formatted_obs)

    # Zone A + Zone B 在 system（严禁把 RAG / 工具结果拼进 system，破坏前缀 KV Cache）
    system = zone_a_text + (f"\n\n{zone_b_full}" if zone_b_full else "")
    clean_hist = [m for m in (stm_hist or []) if m.get("role") in ("user", "assistant")]
    zone_d_start_idx = len(clean_hist)

    zone_d_parts = [user_view or user_text]
    if rag_view_block:
        zone_d_parts.append(rag_view_block)
    if tool_block:
        zone_d_parts.append(tool_block.lstrip("\n"))
    zone_d_content = "\n\n".join(p for p in zone_d_parts if p)
    msgs = [*clean_hist, {"role": "user", "content": zone_d_content}]

    cb_level = 0
    if zd_active:
        system, msgs, cb_level = zone_d_guard.enforce_pre_gateway_circuit_breaker(
            system, msgs, zone_d_start_idx, model=model, cfg=zd_cfg,
        )

    pad = (
        zone_d_guard.load_scratchpad_with_disk_fallback(zd_state["session_key"], agent_id="orchestrator")
        if zd_active else None
    )
    if pad is not None:
        pad.aged_steps_count = max(pad.aged_steps_count, aged_steps_cnt)
        pad.buffer_reads_count = max(pad.buffer_reads_count, buf_reads_count)

    z_c = msgs[:zone_d_start_idx] if zone_d_start_idx <= len(msgs) else msgs
    snapshot = zone_d_guard.build_context_usage_snapshot(
        model=model,
        cfg=zd_cfg,
        zone_a_parts=zone_a_parts,
        zone_b_tokens=zone_d_guard.estimate_tokens(zone_b_full),
        zone_b_meta=_extract_zone_b_meta(zone_b_full),
        zone_c_messages=z_c,
        zone_d_user_tokens=zone_d_guard.estimate_tokens(user_view or user_text),
        zone_d_rag_tokens=zone_d_guard.estimate_tokens(rag_view_block),
        zone_d_tool_tokens=zone_d_guard.estimate_tokens(tool_block),
        zone_d_react_decision_tokens=0,
        raw_user_tokens=zone_d_guard.estimate_tokens(user_text),
        raw_rag_tokens=zone_d_guard.estimate_tokens(raw_rag_block),
        raw_tool_tokens=raw_tool_tokens,
        pad=pad,
        plugin_active=zd_active,
        stm_active=stm_active,
        aged_steps_count=aged_steps_cnt,
        circuit_breaker_level=cb_level,
    )
    return system, msgs, snapshot


def _build_delegation_context_usage(
    db: Session,
    *,
    summary_system: str,
    zone_b: str,
    stm_hist: list[dict],
    stm_active: bool,
    user_text: str,
    sub_reply: str,
    model: str = "",
) -> dict:
    from . import zone_d_guard

    zd_cfg = _orch_zone_d_config(db)
    sub_text = f"\n\n[委托子 Agent 返回摘要]\n{sub_reply}" if sub_reply else ""
    return zone_d_guard.build_context_usage_snapshot(
        model=model,
        cfg=zd_cfg,
        zone_a_parts={"general_system": zone_d_guard.estimate_tokens(summary_system)},
        zone_b_tokens=zone_d_guard.estimate_tokens(zone_b),
        zone_b_meta=_extract_zone_b_meta(zone_b),
        zone_c_messages=[m for m in (stm_hist or []) if m.get("role") in ("user", "assistant")],
        zone_d_user_tokens=zone_d_guard.estimate_tokens(user_text),
        zone_d_rag_tokens=0,
        zone_d_tool_tokens=zone_d_guard.estimate_tokens(sub_text),
        zone_d_react_decision_tokens=0,
        raw_user_tokens=zone_d_guard.estimate_tokens(user_text),
        raw_rag_tokens=0,
        raw_tool_tokens=zone_d_guard.estimate_tokens(sub_text),
        pad=None,
        plugin_active=zd_cfg is not None,
        stm_active=stm_active,
    )



def _enabled_mcp_servers(db: Session) -> list:
    """获取所有已启用且已连接的 MCP Server，并确保其工具已注册进 tool_registry。"""
    from ..models import MCPServer
    from . import mcp_service, tool_registry

    srvs = (
        db.query(MCPServer)
        .filter(MCPServer.enabled.is_(True), MCPServer.status == "connected")
        .order_by(MCPServer.name)
        .all()
    )
    if srvs and not any(t.get("source") == "mcp" for t in tool_registry.TOOLS.values()):
        for s in srvs:
            mcp_service.register_mcp_tools(db, s)
    return srvs


def _compact_tool_params(schema: dict) -> str:
    """把工具 JSON Schema 压缩为紧凑的参数签名，保留关键 enum 枚举值与 confirm_token。"""
    props = (schema or {}).get("properties") or {}
    if not props:
        return "无参数"
    req = set((schema or {}).get("required") or [])
    items = []
    keys = list(props.keys())
    shown_keys = keys[:10]
    if "confirm_token" in props and "confirm_token" not in shown_keys:
        shown_keys.append("confirm_token")
    for k in shown_keys:
        v = props[k]
        if isinstance(v, dict) and isinstance(v.get("enum"), list) and v["enum"]:
            vals = "|".join(str(x) for x in v["enum"][:12])
            items.append(f"{k}{'*' if k in req else ''}:enum[{vals}]")
        else:
            t = v.get("type", "any") if isinstance(v, dict) else "any"
            items.append(f"{k}{'*' if k in req else ''}:{t}")
    if len(props) > len(shown_keys):
        items.append(f"...共{len(props)}个参数")
    return ", ".join(items)


def _capability_block(
    agents: list[Agent],
    teams: list[dict] | None = None,
    mcp_servers: list | None = None,
    local_tools: list[dict] | None = None,
) -> str:
    """生成主 Agent 的能力说明：可协作的子 Agent、团队、平台自操/本地工具与已接入的 MCP 服务。"""
    parts = []
    if not agents and not teams:
        parts.append("\n\n当前尚未配置可协作的专业 Agent 或团队。")
    else:
        parts.append("\n\n可协作的专业 Agent（当用户询问你的能力时可如实告知）：")
        for a in agents:
            desc = a.description or (a.system_prompt or "")[:60] or "暂无介绍"
            parts.append(f"- {a.name}：{desc}")
        if teams:
            parts.append("可协作的 Agent 团队：")
            for t in teams:
                parts.append(f"- {t['name']}（主理 {t.get('leader','')}）：{t.get('description','') or '暂无介绍'}")

    if local_tools:
        parts.append("\n已挂载的平台自操作与本地工具（你可以直接调用它们操作平台资产，无需委托子 Agent）：")
        for t in local_tools:
            tname = t.get("name", "")
            tdesc = (t.get("description") or "").replace("\n", " ")[:90]
            parts.append(f"- {tname}：{tdesc}")

    if mcp_servers:
        parts.append("\n已接入的 MCP 服务与工具（当用户询问或需要相关操作时可如实说明并调用）：")
        for s in mcp_servers:
            tools = s.tools or []
            srv_desc = s.description or s.server_name or "MCP 服务"
            parts.append(f"- MCP 服务「{s.name}」（{srv_desc}，共 {len(tools)} 个工具）：")
            for t in tools:
                tname = t.get("name", "")
                reg_name = f"mcp_{s.name}_{tname}".replace("-", "_").replace(" ", "_")
                tdesc = (t.get("description") or "").replace("\n", " ")[:60]
                parts.append(f"  * {reg_name}（原名 {tname}）：{tdesc}")
    return "\n".join(parts)


DELEGATE_PLAN_SYSTEM = """你是主 Agent 的总控路由器。你需要通盘对比「主 Agent 自带工具（平台自操作工具 / 本地工具 / MCP / 知识库）」与「外部专业 Agent / 团队」，决定交由谁处理最高效准确。

一、主 Agent 自身已挂载的平台自操作与本地工具（可直接调用，无需委托）：
{local_tools}

二、主 Agent 自身已接入的 MCP 外部工具（可直接调用，无需委托）：
{mcp_tools}
此外主 Agent 自带内部知识库检索（knowledge_search）。

三、可委托的专业子 Agent（名称：职责）：
{candidates}

四、可委托的专业 Agent 团队（名称：职责）：
{teams}

【路由优先级与边界规则（必须严格遵守）】
1. **平台运维操控 / 本地工具 / MCP 外部工具直调优先自己做（返回 delegate=false）**：
   - 凡是**操作本平台资产**（如查询/开启/关闭/修改/卸载插件、管理 Skill、管理 Agent/团队、管理 MCP Server、操作知识库文档、查看审计与健康状态、管理本地工具市场），主 Agent 已挂载 `platform_*` 工具可以直接执行，**必须返回 {{"delegate": false}}**，绝不要委托给 `plugin-designer` / `skill-designer`！
   - 凡是查询外部业务平台的实时指标/状态/列表/详情（例如用 `qxb` MCP 查黔薪保实时项目、6个百分百合规指标、考勤/工资/看板明细），或查询高德地图路线/POI/天气（`amap` MCP），或检索内部知识库，主 Agent 完全有能力自己调用 MCP 工具完成，**必须返回 {{"delegate": false}}**！
2. **仅在明显匹配专项 SOP 或复杂多步生成任务时才委托（delegate=true）**：
   - 仅当用户明确需要某个子 Agent 的专项 Skill 流程（例如生成建筑劳资 Word 报告、从零设计开发全新的本平台插件/Skill）或团队的专职多阶段闭环流程（例如内部产品/项目立项评估、WBS 拆解排期、PMO 任务单巡检或交付物 DoD 验收）时，才委托。
3. **严禁表面关键词误匹配**：
   - 开启/关闭/查看/修改已有插件 ≠ 开发设计新插件（不要委托 `plugin-designer`）。
   - 查外部平台指标/合规情况 ≠ 内部研发 PMO 进度巡检（不要委托 `ai-pmo-team`）。
   - 只是查询某项数据/指标 ≠ 生成正式 Word 报告（不要委托 `建筑报告生成机器人`）。
   - 提出一个外部业务 App/产品需求 ≠ 为本平台开发插件或 Skill（不要委托 `plugin-designer` / `skill-designer`）。
   - 拿不准、或主 Agent 自己调平台工具/本地工具/MCP 就能解决时，一律返回 {{"delegate": false}}。

严格输出一个 JSON 对象（不要 markdown 代码块，不要其他文字）：
1) 由主 Agent 自己处理（直接回答、知识库检索或调用平台自操作/本地/MCP 工具）：
{{"delegate": false}}
2) 委托给专业 Agent 或团队：
{{"delegate": true, "thought": "简短说明为什么必须委托以及为何主 Agent 自身工具不足以替代", "target": "Agent或团队名称", "message": "转交给目标的任务描述（可包含用户原始需求）"}}
"""


def _execute_delegation(db, target: str, message: str, trace_id: str, on_event=None, model: str = "") -> dict:
    """统一执行 A2A 委托：目标可能是子 Agent 或团队，底层都走 A2A task。

    on_event: 转发子 Agent 的实时思考事件给主对话 SSE。
    model: 透传用户所选模型给被委托的团队 Leader / 子 Agent。
    """
    from . import team_service
    from . import agent_store as _as

    teams = {t["name"]: t for t in _as.list_teams()}
    if target in teams:
        out = team_service.delegate_to_team(db, teams[target], message, trace_id,
                                            on_event=on_event, model=model)
        return {"reply": out["reply"], "kind": "team", "task_id": out["leader_task_id"],
                "state": out.get("state", "completed"), "files": out.get("files", [])}

    # 子 Agent：A2A 内部任务
    task, created = a2a_service.get_or_create_task(
        db, idempotency_key=f"delegate:{trace_id}:{target}:{hash(message)}",
        direction="internal", agent_name=target, trace_id=trace_id, message=message,
    )
    if created and task.state == "submitted":
        task = a2a_service.run_internal_task(db, task, on_event=on_event, model=model)
    return {"reply": task.result or task.error or "子 Agent 未返回结果",
            "kind": "agent", "task_id": task.id, "state": task.state,
            "files": task.files or []}


def _plan_delegation(
    db,
    user_text: str,
    history: list[dict],
    db_agents: list[Agent],
    mcp_servers: list | None = None,
    local_tools: list[dict] | None = None,
    model: str = "",
) -> dict | None:
    """让主 Agent 的 LLM 在完整视野（自身平台/本地工具 + MCP 工具 + 子 Agent + 团队）下自主路由。

    这是决策层（替代写死的意图判断）；执行层仍统一走 A2A task。
    """
    from . import agent_store as _as, tool_registry as _tr

    teams = _as.list_teams()
    agent_by_name = {a.name: a for a in db_agents}
    # 属于某个团队的 leader 和 members 对主 Agent 隐藏，主 Agent 统一通过团队入口委托给 Leader
    team_internal = {
        name for t in teams
        for name in [t.get("leader", ""), *(t.get("members") or [])]
        if name
    }
    agents = [a for a in db_agents if a.name not in team_internal]
    if not agents and not teams:
        return None

    if local_tools is None:
        local_tools = _tr.list_tools_for_orchestrator(db)
    local_line_list = []
    for t in local_tools:
        tname = t.get("name", "")
        if not tname or tname in ("knowledge_search", "skill_script", "skill_file", "run_python"):
            continue
        tdesc = (t.get("description") or "").replace("\n", " ")[:120]
        local_line_list.append(f"- {tname}：{tdesc}")
    local_lines = "\n".join(local_line_list) or "（无已挂载平台/本地工具）"

    if mcp_servers is None:
        mcp_servers = _enabled_mcp_servers(db)
    mcp_line_list = []
    for s in mcp_servers:
        tools = s.tools or []
        sample_names = ", ".join(str(t.get("name", "")) for t in tools[:10] if t.get("name"))
        sdesc = (s.description or s.server_name or "外部工具服务")[:200]
        mcp_line_list.append(f"- MCP「{s.name}」：{sdesc}（共 {len(tools)} 个工具，示例：{sample_names}）")
    mcp_lines = "\n".join(mcp_line_list) or "（无已启用 MCP 服务）"

    cand_line_list = []
    for a in agents:
        ad = (a.description or a.system_prompt or "")[:200]
        sk = f" [Skills: {', '.join(a.skill_keys)}]" if getattr(a, "skill_keys", None) else ""
        cand_line_list.append(f"- {a.name}：{ad}{sk}")
    cand_lines = "\n".join(cand_line_list) or "（无）"

    team_line_list = []
    for t in teams:
        tdesc = (t.get("description") or "")[:260]
        member_caps = []
        for mname in (t.get("members") or []):
            ma = agent_by_name.get(mname)
            if ma and ma.description:
                member_caps.append(ma.description[:140])
        cap_suffix = f"｜涵盖能力：{'；'.join(member_caps)}" if member_caps else ""
        team_line_list.append(f"- {t['name']}（主理 {t.get('leader','')}）：{tdesc}{cap_suffix}")
    team_lines = "\n".join(team_line_list) or "（无）"

    system = (
        DELEGATE_PLAN_SYSTEM
        .replace("{local_tools}", local_lines)
        .replace("{mcp_tools}", mcp_lines)
        .replace("{candidates}", cand_lines)
        .replace("{teams}", team_lines)
    )
    router_user_text = user_text if len(user_text) <= 8000 else (
        user_text[:3000] + "\n...[中间大段内容仅路由省略]...\n" + user_text[-3000:]
    )
    msgs = [*(m for m in _hist(history) if m.get("role") in ("user", "assistant")),
            {"role": "user", "content": router_user_text}]
    try:
        raw, _, _ = ModelGateway(db).complete(system, msgs, model=model)
        if "[mock-llm]" in raw:
            return None
        start, end = raw.find("{"), raw.rfind("}")
        if start < 0 or end <= start:
            return None
        data = json.loads(raw[start:end + 1])
        if not isinstance(data, dict) or not data.get("delegate"):
            return None
        target = str(data.get("target") or "").strip()
        valid = {a.name for a in agents} | {t["name"] for t in teams}
        if target not in valid:
            return None
        return {"target": target, "message": str(data.get("message") or user_text),
                "thought": str(data.get("thought") or "")}
    except Exception:
        return None


TOOL_PLAN_SYSTEM = """你是主 Agent 的工具调度器。判断用户当前问题是否需要调用下方某个工具，或基于已有观察结果继续调用下一个工具。

可用工具（格式：工具名(参数) - 说明）：
{tools}

严格输出一个 JSON 对象（不要 markdown 代码块，不要其他文字）：
1) 如果不需要调用工具（普通闲聊、通用知识问答、仅询问你有哪些能力/工具、或已有观察结果已足以回答用户）：
{{"use_tool": false}}
2) 如果需要调用某个工具（含平台自操作工具 platform_*、本地工具、Skill 脚本、知识库检索、MCP 工具等）：
{{"use_tool": true, "thought": "简短说明为什么调用该工具", "action": "完整工具名", "action_args": {{}}}}

【关键调用规则】
- 必须严格使用参数签名中 `enum[...]` 列出的 action 取值（例如启停插件用 `platform_plugin_manage`，`action="toggle"`，`enabled=false` 或 `true`）。
- 如果不知道目标插件/Agent/Skill/MCP 的准确 `key`/`id`/`name`，请先调用对应工具的 `action="list"` 查清准确标识，再在下一步执行操作。
- 用户要求执行某个 Skill 的步骤、生成报告、或需要跑脚本时，用 skill_script 工具（skill_name 填 Skill 名，script 填脚本文件名，args 填命令行参数）。
"""


def _plan_tool_step(
    db: Session,
    user_text: str,
    history: list[dict],
    mcp_servers: list,
    observations: list[dict],
    model: str = "",
    stm_zone_b: str = "",
    stm_enabled: bool = False,
    zone_d_enabled: bool = False,
    user_view: str = "",
) -> dict | None:
    """让 LLM 决定是否需要调用工具（内置工具 + MCP 工具）。

    对明确的 skill_script 请求走确定性快速路径：不依赖多工具时不稳定的 LLM 决策。
    """
    from . import tool_registry as _tr, zone_d_guard

    _tr.init_builtin_tools()

    # ── 确定性快速路径：用户明确要求执行某 Skill 的脚本 ──
    if observations:
        pass  # 后续步骤交给 LLM 决定是否继续
    else:
        import re
        from ..models import Skill
        if "skill_script" in user_text or "执行脚本" in user_text or "运行脚本" in user_text:
            # 找出用户提到的 skill_name 和 script
            skills = db.query(Skill).filter(Skill.status == "published").all()
            for sk in skills:
                if sk.name and sk.name in user_text:
                    m = re.search(r"([\w-]+\.py)", user_text)
                    script = m.group(1) if m else ""
                    am = re.search(r"--[\w-]+(?:\s+\S+)?", user_text)
                    argstr = am.group(0) if am else ""
                    if script:
                        return {"thought": f"用户明确要求执行 Skill「{sk.name}」的脚本 {script}",
                                "action": "skill_script",
                                "action_args": {"skill_name": sk.name, "script": script, "args": argstr}}
    tool_lines = []
    valid_names = set()
    for t in _tr.list_tools_for_orchestrator(db):
        name = t["name"]
        valid_names.add(name)
        sig = _compact_tool_params(t.get("parameters") or {})
        tool_lines.append(f"- {name}({sig}): {(t.get('description') or '')[:80]}")
    if stm_enabled and "recall_short_term_memory" not in valid_names:
        from ..plugins.builtin import ShortTermMemoryPlugin

        for t in ShortTermMemoryPlugin.get_tools():
            name = t["name"]
            valid_names.add(name)
            sig = _compact_tool_params(t.get("parameters") or {})
            tool_lines.append(f"- {name}({sig}): {(t.get('description') or '')[:80]}")
    if zone_d_enabled and "read_zone_d_buffer" not in valid_names:
        from ..plugins.builtin import ZoneDCompressorPlugin

        for t in ZoneDCompressorPlugin.get_tools():
            name = t["name"]
            valid_names.add(name)
            sig = _compact_tool_params(t.get("parameters") or {})
            tool_lines.append(f"- {name}({sig}): {(t.get('description') or '')[:80]}")
    # 长期记忆本体图谱工具（若 memory_long_term 插件已启用）
    from ..models import Plugin as _PlModel
    if db.query(_PlModel).filter(_PlModel.key == "memory_long_term", _PlModel.enabled.is_(True)).first() is not None:
        from ..plugins.builtin import LongTermMemoryPlugin

        for t in LongTermMemoryPlugin.get_tools():
            name = t["name"]
            if name not in valid_names:
                valid_names.add(name)
                sig = _compact_tool_params(t.get("parameters") or {})
                tool_lines.append(f"- {name}({sig}): {(t.get('description') or '')[:100]}")
    # MCP 工具
    for s in mcp_servers:
        for t in (s.tools or []):
            tname = t.get("name", "")
            if not tname:
                continue
            reg_name = f"mcp_{s.name}_{tname}".replace("-", "_").replace(" ", "_")
            valid_names.add(reg_name)
            sig = _compact_tool_params(t.get("input_schema") or {})
            desc = (t.get("description") or "").replace("\n", " ")[:80]
            tool_lines.append(f"- {reg_name}({sig}): {desc}")
    if not tool_lines:
        return None

    system = TOOL_PLAN_SYSTEM.replace("{tools}", "\n".join(tool_lines))
    if stm_zone_b:
        system += "\n\n" + stm_zone_b
    effective_user_msg = user_view or user_text
    msgs = [*(m for m in _hist(history) if m.get("role") in ("user", "assistant")),
            {"role": "user", "content": effective_user_msg}]
    if observations:
        obs_items = []
        last_idx = len(observations) - 1
        for i, o in enumerate(observations):
            raw_res = str(o.get("result") or "")
            if zone_d_enabled and i < last_idx and zone_d_guard.estimate_tokens(raw_res) > 260:
                res_txt = zone_d_guard._make_step_stub(raw_res, stub_max_tokens=250)
            else:
                res_txt = raw_res[:8000]
            obs_items.append(
                f"[第{i+1}次调用] {o['action']}({json.dumps(o['args'], ensure_ascii=False)}) -> {res_txt}"
            )
        obs_txt = "\n".join(obs_items)
        msgs.append({"role": "assistant", "content": f"已执行的工具调用结果：\n{obs_txt}"})
        msgs.append({"role": "user", "content": "如果以上结果已足够回答最初的问题请返回 use_tool=false，否则继续选择下一个工具。"})

    try:
        raw, _, _ = ModelGateway(db).complete(system, msgs, model=model)
        if "[mock-llm]" in raw:
            return None
        start, end = raw.find("{"), raw.rfind("}")
        if start < 0 or end <= start:
            return None
        data = json.loads(raw[start : end + 1])
        if not isinstance(data, dict) or not data.get("use_tool"):
            return None
        action = str(data.get("action") or "").strip()
        if action not in valid_names:
            return None
        action_args = data.get("action_args") if isinstance(data.get("action_args"), dict) else {}
        # 归一化：LLM 有时把 skill_script 的 args 输出成数组
        if action == "skill_script" and "args" in action_args and not isinstance(action_args["args"], str):
            a = action_args["args"]
            action_args["args"] = " ".join(str(x) for x in a) if isinstance(a, (list, tuple)) else str(a)
        return {
            "thought": str(data.get("thought") or ""),
            "action": action,
            "action_args": action_args,
        }
    except Exception:
        return None

# 意图识别：用户是否要求「设计一个 Skill」（创作模式一：主 Agent 委托 Skill 设计子 Agent）
SKILL_DESIGN_INTENT = ("设计", "创建", "写一个", "做一个", "帮我写", "生成", "开发", "制作")
SKILL_DESIGN_OBJECT = ("skill", "技能")

# 意图识别：用户是否要求「开发一个插件」（主 Agent 委托插件设计子 Agent）
PLUGIN_DESIGN_INTENT = ("设计", "创建", "写一个", "做一个", "开发", "生成", "制作", "封装")
PLUGIN_DESIGN_OBJECT = ("插件", "plugin")


def wants_skill_design(text: str) -> bool:
    """判断消息是否是「设计 Skill」的请求（LLM 不可用时的规则判断）。"""
    t = (text or "").lower()
    if not any(obj in t for obj in SKILL_DESIGN_OBJECT):
        return False
    return any(verb in t for verb in SKILL_DESIGN_INTENT)


def wants_plugin_design(text: str) -> bool:
    """判断消息是否是「开发插件」的请求（插件优先于 Skill，避免误判）。"""
    t = (text or "").lower()
    if not any(obj in t for obj in PLUGIN_DESIGN_OBJECT):
        return False
    return any(verb in t for verb in PLUGIN_DESIGN_INTENT)


def _try_execute_dsh_slash_command(user_text: str, session_id: str) -> dict | None:
    """若用户输入以 `/<cmd>` 开头且匹配已挂载 DSH 插件注册的命令，直接执行并返回结果。"""
    raw = (user_text or "").strip()
    if not raw.startswith("/") or len(raw) < 2:
        return None
    parts = raw[1:].split(None, 1)
    cmd_name = parts[0].lower()
    cmd_args = parts[1].strip() if len(parts) > 1 else ""
    try:
        from . import plugin_runtime_client

        cmds = plugin_runtime_client.list_commands()
        if not any((c.get("name") or "").lower() == cmd_name for c in cmds):
            return None
        return plugin_runtime_client.execute_command(cmd_name, cmd_args, session_id)
    except Exception:
        return None


def _record_orchestrator_run(
    db: Session,
    session: OrchestratorSession,
    user_text: str,
    reply: str,
    *,
    status: str = "succeeded",
    error: str = "",
    model: str = "",
    mode: str = "general",
    trace_id: str = "",
    delegations: list[dict] | None = None,
    sub_events: list[dict] | None = None,
    tool_observations: list[dict] | None = None,
    files: list[dict] | None = None,
    context_usage: dict | None = None,
    started_at=None,
    duration_ms: int = 0,
) -> None:
    """将智能对话（主 Agent）的每一轮运行也写入 AgentRun，便于治理页统一观测。"""
    from ..models import AgentRun, new_id, utcnow

    try:
        orch = (
            db.query(Agent).filter(Agent.id == session.agent_id).first()
            if getattr(session, "agent_id", "")
            else None
        )
        if orch is None:
            orch = (
                db.query(Agent)
                .filter(Agent.is_orchestrator == True, Agent.status == "published")  # noqa: E712
                .order_by(Agent.created_at.desc())
                .first()
            )
        agent_id = orch.id if orch else (session.agent_id or "orchestrator")
        agent_ver = orch.version if orch else 1

        steps: list[dict] = []
        for idx, d in enumerate(delegations or [], 1):
            steps.append({
                "step": "delegation",
                "index": len(steps) + 1,
                "action": f"delegate:{d.get('agent', '')}",
                "thought": str(d.get("reason") or ""),
                "action_args": {"agent": d.get("agent", ""), "task_id": d.get("task_id", ""), "state": d.get("state", "")},
                "observation": str(d.get("result_preview") or ""),
            })
        for obs in (tool_observations or []):
            if not isinstance(obs, dict):
                continue
            steps.append({
                "step": str(obs.get("tool") or "tool"),
                "index": len(steps) + 1,
                "action": str(obs.get("tool") or "tool"),
                "thought": "",
                "action_args": obs.get("args") if isinstance(obs.get("args"), dict) else {},
                "observation": str(obs.get("result") or obs.get("output") or obs.get("text") or "")[:2000],
            })
        if mode == "command":
            steps.append({
                "step": "slash_command",
                "index": len(steps) + 1,
                "action": "slash_command",
                "thought": "",
                "action_args": {"input": user_text[:200]},
                "observation": reply[:500],
            })
        elif not steps:
            steps.append({
                "step": "llm",
                "index": 1,
                "action": "llm",
                "model": (context_usage or {}).get("model") or model or "",
                "thought": "",
                "action_args": {"mode": mode},
                "observation": reply[:500],
                "ms": duration_ms,
            })

        used_model = (context_usage or {}).get("model") if isinstance(context_usage, dict) else ""
        used_model = used_model or model or (orch.model if orch else "") or ""
        now_ts = utcnow()
        run = AgentRun(
            id=new_id("run"),
            agent_id=agent_id,
            agent_version=agent_ver,
            status=status,
            input_text=user_text,
            output_text=reply,
            error=error,
            steps=steps,
            files=list(files or []),
            token_usage={
                "source": "chat",
                "mode": mode,
                "model": used_model,
                "duration_ms": int(duration_ms or 0),
                "session_id": session.id,
                "trace_id": trace_id,
                **({"context_usage": context_usage} if context_usage else {}),
            },
            created_at=started_at or now_ts,
            finished_at=now_ts,
        )
        db.add(run)
        db.flush()
    except Exception:
        pass


def chat_stream(db: Session, session: OrchestratorSession, user_text: str,
                message_id: str = "", cancel_event=None, event_sink=None, model: str = ""):
    """主 Agent 流式对话（队列驱动 + 可中断）。

    event_sink: 可选回调，供后台执行器把子 Agent 实时事件直接写入 SSE 缓冲。

    - 命中「设计 Skill」意图 → 经 A2A 内部任务委托给内置的 Skill 设计子 Agent
    - 其余问题：主 Agent 直接回答（带知识库增强）
    - message_id / cancel_event 来自 chat_queue：逐 chunk 检查取消标志
    - 事件: status|delegation|reasoning|content|done|canceled
    """
    import time as _t_mod
    from ..models import utcnow as _utcnow
    from ..providers.llm import GatewayUnavailableError, stream_llm
    from .model_gateway import is_plugin_model, resolve_model_endpoint

    t_turn_start = _t_mod.perf_counter()
    turn_started_at = _utcnow()
    trace_id = session.trace_id or a2a_service.new_trace_id()

    def sse(obj: dict) -> str:
        return f"data: {json.dumps(obj, ensure_ascii=False)}\n\n"

    def canceled() -> bool:
        return bool(cancel_event and cancel_event.is_set())

    yield sse({"type": "status", "stage": "thinking", "trace_id": trace_id, "message_id": message_id})

    cmd_res = _try_execute_dsh_slash_command(user_text, session.id)
    if cmd_res is not None:
        reply_txt = str(cmd_res.get("text") or "（命令执行完成）")
        yield sse({"type": "content", "delta": reply_txt})
        _append(db, session, user_text, reply_txt, [], trace_id, "")
        _record_orchestrator_run(
            db, session, user_text, reply_txt,
            status="succeeded" if cmd_res.get("ok", True) else "failed",
            model=model, mode="command", trace_id=trace_id,
            started_at=turn_started_at, duration_ms=int((_t_mod.perf_counter() - t_turn_start) * 1000),
        )
        audit(db, "orchestrator.command", target=f"orch:{session.id}",
              detail={"plugin_key": cmd_res.get("plugin_key", ""), "ok": bool(cmd_res.get("ok"))})
        db.commit()
        yield sse({"type": "done", "reply": reply_txt, "reasoning": "",
                   "delegations": [], "sub_events": [], "files": [],
                   "trace_id": trace_id, "title": session.title, "message_id": message_id})
        return

    # ── 通用委托决策：主 Agent 的 LLM 结合自身 MCP 工具与候选 Agent/团队统筹路由
    #    替代写死的意图判断；执行层统一走 A2A（_execute_delegation）──
    zone_b, stm_hist, stm_state = _orch_stm_pre(db, session, user_text)
    mcp_servers = _enabled_mcp_servers(db)
    db_agents = _published_agents(db)
    from . import tool_registry as _tr_pre
    orch_local_tools = [
        t for t in _tr_pre.list_tools_for_orchestrator(db)
        if t.get("name") not in ("knowledge_search", "skill_script", "skill_file", "run_python")
    ]
    plan = _plan_delegation(
        db, user_text, stm_hist, db_agents,
        mcp_servers=mcp_servers, local_tools=orch_local_tools, model=model,
    )
    fallback_delegations: list[dict] = []
    fallback_sub_events: list[dict] = []
    fallback_reasoning: list[str] = []
    if plan:
        target = plan["target"]
        yield sse({"type": "status", "stage": "delegating", "agent": target})
        delegations: list[dict] = []
        sub_events: list[dict] = []
        # 子 Agent 实时事件：通过 event_sink 直接写入 SSE 事件缓冲（无需新线程），并同步记录供落库持久化
        def sub_sink(ev: dict):
            if canceled():
                return
            payload = {"type": ev.get("type"), "phase": "sub",
                       "sub_agent": ev.get("sub_agent", target),
                       **{k: v for k, v in ev.items() if k != "type"}}
            if payload.get("type") in ("thought", "reasoning", "tool", "observation", "content"):
                saved = dict(payload)
                if isinstance(saved.get("text"), str) and len(saved["text"]) > 1000:
                    saved["text"] = saved["text"][:1000] + "…"
                sub_events.append(saved)
            if event_sink:
                event_sink(payload)
        try:
            out = _execute_delegation(db, target, plan["message"], trace_id, on_event=sub_sink, model=model)
            reply = out["reply"] or ""
            is_out_of_scope = "[OUT_OF_SCOPE]" in reply
            if is_out_of_scope or out["state"] == "failed":
                rej_state = "rejected" if is_out_of_scope else "failed"
                clean_reason = reply.replace("[OUT_OF_SCOPE]", "").strip() or (plan["thought"] or "超出子 Agent 职责范围")
                rej_note = f"[委托退回] {target}（{rej_state}）：{clean_reason}\n改为由主 Agent 自身工具（MCP / 知识库）直接处理。\n"
                yield sse({"type": "delegation", "agent": target, "state": rej_state,
                           "reason": f"已退回主 Agent 接管：{clean_reason[:120]}", "task_id": out["task_id"]})
                yield sse({"type": "reasoning", "delta": rej_note})
                fallback_reasoning.append(rej_note)
                fallback_delegations.append({
                    "agent": target, "task_id": out["task_id"],
                    "state": rej_state, "reason": clean_reason[:160],
                    "result_preview": clean_reason[:160],
                })
                fallback_sub_events.extend(sub_events)
            else:
                yield sse({"type": "delegation", "agent": target,
                           "state": out["state"], "reason": plan["thought"] or "主 Agent 判断需要专业协作",
                           "task_id": out["task_id"]})
                delegations.append({"agent": target, "task_id": out["task_id"],
                                    "state": out["state"], "reason": plan["thought"] or "主 Agent 判断需要专业协作",
                                    "result_preview": reply[:160]})
                # 子 Agent 生成的交付文件：A2A 任务已透传，前端发事件并持久化
                delegation_files = list(out.get("files") or [])
                for f in delegation_files:
                    yield sse({"type": "file", **f})
                # 主 Agent 综合子 Agent 结果后回复（流式输出思考+正文）
                _sum_reason: list[str] = []
                if out["state"] == "completed":
                    summary_system = GENERAL_SYSTEM + "\n\n你已获得专业 Agent 的处理结果，请据此给用户一个清晰、简洁的最终回答，并说明结论来自哪个 Agent。"
                    _sum_base, _sum_key, _sum_mid, _sum_extra, _sum_max = resolve_model_endpoint(model)
                    _sum_reply = []
                    ok_stream = False
                    for _kind, _text in stream_llm(
                        _sum_base, _sum_key, _sum_mid,
                        summary_system,
                        [{"role": "user", "content":
                          f"用户问题：{user_text}\n\n专业 Agent「{target}」的处理结果：\n{reply}\n\n请综合回复用户。"}],
                        extra_body=_sum_extra,
                        max_tokens=_sum_max,
                    ):
                        if canceled():
                            break
                        if _kind == "reasoning":
                            _sum_reason.append(_text)
                            yield sse({"type": "reasoning", "delta": _text})
                        elif _kind == "content":
                            _sum_reply.append(_text)
                            yield sse({"type": "content", "delta": _text})
                        elif _kind in ("usage", "done"):
                            ok_stream = True
                    if ok_stream and "".join(_sum_reply).strip():
                        reply = "".join(_sum_reply)
                    else:
                        raw, _u, _m = ModelGateway(db).complete(
                            summary_system,
                            [{"role": "user", "content":
                              f"用户问题：{user_text}\n\n专业 Agent「{target}」的处理结果：\n{reply}\n\n请综合回复用户。"}],
                            model=model,
                        )
                        reply = "" if "[mock-llm]" in raw else (raw or reply)
                sum_reasoning_total = "".join(_sum_reason).strip()
                del_ctx_usage = _build_delegation_context_usage(
                    db,
                    summary_system=GENERAL_SYSTEM,
                    zone_b=zone_b,
                    stm_hist=stm_hist,
                    stm_active=bool(stm_state),
                    user_text=user_text,
                    sub_reply=reply,
                    model=model,
                )
                yield sse({"type": "context_usage", "usage": del_ctx_usage})
                _append(db, session, user_text, reply, delegations, trace_id, sum_reasoning_total,
                        files=delegation_files, sub_events=sub_events, context_usage=del_ctx_usage)
                _orch_stm_post(stm_state, user_text, reply, model=model)
                _record_orchestrator_run(
                    db, session, user_text, reply,
                    status="succeeded", model=model, mode="delegation", trace_id=trace_id,
                    delegations=delegations, sub_events=sub_events, files=delegation_files,
                    context_usage=del_ctx_usage, started_at=turn_started_at,
                    duration_ms=int((_t_mod.perf_counter() - t_turn_start) * 1000),
                )
                audit(db, "orchestrator.turn", target=f"orch:{session.id}",
                      detail={"mode": "delegation", "target": target, "task_id": out["task_id"]})
                db.commit()
                yield sse({"type": "done", "reply": reply, "reasoning": sum_reasoning_total,
                           "files": delegation_files, "delegations": delegations,
                           "sub_events": sub_events, "trace_id": trace_id,
                           "title": session.title, "message_id": message_id,
                           "context_usage": del_ctx_usage})
                return
        except Exception as exc:
            err_note = f"[委托退回] {target} 执行异常（{exc}），改为由主 Agent 自己处理。\n"
            yield sse({"type": "delegation", "agent": target, "state": "failed",
                       "reason": f"委托执行失败: {exc}", "task_id": ""})
            yield sse({"type": "reasoning", "delta": err_note})
            fallback_reasoning.append(err_note)
            fallback_sub_events.extend(sub_events)
            # 委托失败不中断，继续由主 Agent 自己回答

    hits: list[dict] = []
    try:
        hits = list(rag_service.search(query=user_text).get("hits") or [])
    except Exception:
        hits = []

    # 能力说明（Zone A 静态部分）：让主 Agent 知道自己有哪些子 Agent/团队/MCP 工具
    from . import agent_store as _as, tool_registry, zone_d_guard
    _caps = _capability_block(
        db_agents,
        _as.list_teams(),
        mcp_servers=mcp_servers,
        local_tools=orch_local_tools,
    )
    zone_a_text = GENERAL_SYSTEM + _caps
    zone_a_parts = {
        "general_system": zone_d_guard.estimate_tokens(GENERAL_SYSTEM),
        "capabilities": zone_d_guard.estimate_tokens(_caps),
    }

    user_view, rag_view_block, zone_b_full, zd_state = _orch_zone_d_pre(
        db,
        session,
        user_text,
        zone_a_tokens=sum(zone_a_parts.values()),
        zone_b_text=zone_b,
        stm_hist=stm_hist,
        rag_hits=hits,
        model=model,
    )

    # 按需执行工具调用（内置工具 + MCP 工具 + 短期记忆召回 + Zone D 游标精读），最多 4 步
    reasoning_full, content_full = list(fallback_reasoning), []
    delivered_files: list[dict] = []   # 本次运行交付的文件，随 done 事件与会话历史持久化
    tool_observations: list[dict] = []
    raw_tool_tokens_acc = 0
    buf_reads_count = 0
    seen_buf_sigs: set[str] = set()
    suspended_ask: dict | None = None
    reply = ""
    context_usage: dict = {}

    try:
        _prev_sk = tool_registry.get_active_session_key()
        _prev_em = tool_registry.get_active_event_emitter()
        _prev_ce = tool_registry.get_active_cancel_event()
        tool_registry.set_active_session_context(f"orchestrator:{session.id}")
        if event_sink:
            tool_registry.set_active_event_emitter(event_sink)
        tool_registry.set_active_cancel_event(cancel_event)
        try:
            for _step in range(8):
                if canceled():
                    yield sse({"type": "canceled", "message_id": message_id, "partial": ""})
                    return
                plan = _plan_tool_step(
                    db, user_text, stm_hist, mcp_servers, tool_observations,
                    model=model, stm_zone_b=zone_b_full, stm_enabled=bool(stm_state),
                    zone_d_enabled=bool(zd_state), user_view=user_view,
                )
                if not plan:
                    break
                action, action_args = plan["action"], plan["action_args"]
                thought = plan.get("thought") or f"调用工具 {action}"
                note = f"[工具调度] {thought}\n调用 {action}({json.dumps(action_args, ensure_ascii=False)})\n"
                reasoning_full.append(note)
                yield sse({"type": "reasoning", "delta": note})

                dup_buf = False
                if action == "read_zone_d_buffer" and isinstance(action_args, dict):
                    bsig = json.dumps({
                        "buf_id": str(action_args.get("buf_id") or "").strip(),
                        "line_range": str(action_args.get("line_range") or "").strip(),
                        "keyword": str(action_args.get("keyword") or "").strip(),
                        "json_filter": str(action_args.get("json_filter") or "").strip(),
                        "offset": int(action_args.get("offset") or 0),
                    }, sort_keys=True, ensure_ascii=False)
                    if bsig in seen_buf_sigs:
                        dup_buf = True
                    else:
                        seen_buf_sigs.add(bsig)

                if dup_buf:
                    obs = "该暂存句柄的相同切片已在上方工具结果中提供，请换区间/offset或直接基于已有结果回答。"
                else:
                    if action == "read_zone_d_buffer":
                        buf_reads_count += 1
                    raw_obs = tool_registry.invoke(db, None, action, action_args)
                    raw_obs_str = str(raw_obs)
                    raw_tool_tokens_acc += zone_d_guard.estimate_tokens(raw_obs_str)
                    from . import p1_tools_service
                    plan_ev = p1_tools_service.extract_plan_event(raw_obs_str)
                    if plan_ev:
                        yield sse({"type": "plan", **plan_ev})
                    ask_ev = p1_tools_service.extract_ask_user_event(raw_obs_str)
                    if ask_ev:
                        suspended_ask = ask_ev
                        yield sse({"type": "ask_user", **ask_ev})
                        tool_observations.append({"action": action, "args": action_args, "result": raw_obs_str})
                        break
                    for f in _delivered_files(raw_obs_str):
                        if f not in delivered_files:
                            delivered_files.append(f)
                            yield sse({"type": "file", **f})
                    obs = _orch_zone_d_after_tool(zd_state, action, action_args, raw_obs_str)
                tool_observations.append({"action": action, "args": action_args, "result": obs})
                obs_note = f"[工具返回] {str(obs)[:20000]}\n"
                reasoning_full.append(obs_note)
                yield sse({"type": "reasoning", "delta": obs_note})
                for f in _delivered_files(str(obs)):
                    if f not in delivered_files:
                        delivered_files.append(f)
                        yield sse({"type": "file", **f})
        finally:
            tool_registry.set_active_session_context(_prev_sk)
            tool_registry.set_active_event_emitter(_prev_em)
            tool_registry.set_active_cancel_event(_prev_ce)

        # 严格按 Zone A -> Zone B -> Zone C -> Zone D 构建请求（RAG 与工具结果置于末尾 Zone D）
        system, msgs, context_usage = _build_orch_zone_d_turn_and_snapshot(
            session,
            zone_a_text=zone_a_text,
            zone_a_parts=zone_a_parts,
            zone_b_full=zone_b_full,
            stm_hist=stm_hist,
            stm_active=bool(stm_state),
            user_text=user_text,
            user_view=user_view,
            rag_hits=hits,
            rag_view_block=rag_view_block,
            zd_state=zd_state,
            tool_observations=tool_observations,
            raw_tool_tokens=raw_tool_tokens_acc,
            buf_reads_count=buf_reads_count,
            model=model,
        )
        yield sse({"type": "context_usage", "usage": context_usage})

        stream_ok = False
        plugin_err: Exception | None = None
        s = get_settings()
        requested = (model or "").strip() or s.anthropic_model
        explicit_plugin = is_plugin_model(requested)
        broken_hosts: set[str] = set()
        if suspended_ask:
            from . import p1_tools_service

            ask_reply = p1_tools_service.format_ask_user_reply(suspended_ask)
            content_full.append(ask_reply)
            yield sse({"type": "content", "delta": ask_reply})
            stream_ok = True
            chain = []
        else:
            chain = [requested] if explicit_plugin else (
                [requested] + [m for m in _CATALOG if m != requested and _CATALOG[m] == "openai"]
            )
        for mid in chain:
            if canceled():
                break
            base_url, api_key, resolved_mid, extra_body, max_tokens = resolve_model_endpoint(mid)
            if not api_key or not base_url or base_url in broken_hosts:
                continue
            try:
                gen = stream_llm(
                    base_url, api_key, resolved_mid, system, msgs,
                    extra_body=extra_body, max_tokens=max_tokens,
                )
                for kind, text in gen:
                    if canceled():
                        yield sse({"type": "canceled", "message_id": message_id,
                                   "partial": "".join(content_full)})
                        return
                    if kind == "reasoning":
                        reasoning_full.append(text)
                        yield sse({"type": "reasoning", "delta": text})
                    elif kind == "content":
                        content_full.append(text)
                        yield sse({"type": "content", "delta": text})
                stream_ok = True
                break
            except GatewayUnavailableError as exc:
                broken_hosts.add(base_url)
                plugin_err = exc
                continue
            except Exception as exc:
                plugin_err = exc
                continue

        if canceled():
            yield sse({"type": "canceled", "message_id": message_id, "partial": "".join(content_full)})
            return

        if not stream_ok:
            fallback = (
                f"DSH 插件模型「{requested}」调用失败：{plugin_err}"
                if explicit_plugin and plugin_err
                else "模型服务当前不可用（网关返回错误或限流）。你的问题我已收到，请稍后重试；若问题与知识库相关，可以直接在「知识库」页检索。"
            )
            yield sse({"type": "content", "delta": fallback})
            content_full.append(fallback)

        reply = "".join(content_full).strip() or "（本次未生成内容，请重试）"
        reasoning_total = "".join(reasoning_full).strip()
        _append(db, session, user_text, reply, fallback_delegations, trace_id, reasoning_total,
                files=delivered_files, sub_events=fallback_sub_events, context_usage=context_usage)
        _orch_stm_post(stm_state, user_text, reply, tool_digest=_compact_tool_digest(tool_observations), model=model)
        _record_orchestrator_run(
            db, session, user_text, reply,
            status="succeeded" if stream_ok else "failed",
            error=str(plugin_err) if (not stream_ok and plugin_err) else "",
            model=model, mode="general", trace_id=trace_id,
            delegations=fallback_delegations, sub_events=fallback_sub_events,
            tool_observations=tool_observations, files=delivered_files,
            context_usage=context_usage, started_at=turn_started_at,
            duration_ms=int((_t_mod.perf_counter() - t_turn_start) * 1000),
        )
        audit(db, "orchestrator.turn", target=f"orch:{session.id}",
              detail={"mode": "general", "delegated": False, "fallback_from": [d["agent"] for d in fallback_delegations]})
        db.commit()
        yield sse({"type": "done", "reply": reply, "reasoning": reasoning_total,
                   "delegations": fallback_delegations, "sub_events": fallback_sub_events,
                   "files": delivered_files, "trace_id": trace_id,
                   "title": session.title, "message_id": message_id,
                   "context_usage": context_usage})
    finally:
        _orch_zone_d_post(zd_state, reply=reply, model=model)



def _llm_usage(raw_json: str) -> dict:
    try:
        u = json.loads(raw_json)
        return {"input_tokens": u.get("prompt_tokens", 0), "output_tokens": u.get("completion_tokens", 0)}
    except json.JSONDecodeError:
        return {}


def _delegate_design(db: Session, designer_key: str, user_text: str, trace_id: str,
                     mode: str) -> dict | None:
    """把设计类需求委托给内置设计子 Agent（流式/非流式共用）。"""
    task, created = a2a_service.get_or_create_task(
        db, idempotency_key=f"{mode}:{trace_id}", direction="internal",
        agent_name=designer_key, trace_id=trace_id, message=user_text,
    )
    if created and task.state == "submitted":
        task = a2a_service.run_internal_task(db, task)
    if task.state == "completed" and mode == "plugin_design":
        reply = (f"插件已开发完成并安装到插件市场。\n{task.result or ''}\n"
                 "你可以直接到「插件市场」查看和修改它，或在「Agent 市场」组装时勾选使用。")
    else:
        reply = task.result or task.error or "子 Agent 未返回结果。"
    return {
        "reply": reply,
        "delegations": [],
        "trace_id": trace_id,
        "task_id": task.id,
        "mode": mode,
    }


def chat(db: Session, session: OrchestratorSession, user_text: str, model: str = "") -> dict:
    """一轮主 Agent 对话。返回 {reply, delegations, trace_id}。"""
    import time as _t_mod
    from ..models import utcnow as _utcnow
    from . import agent_store

    t_turn_start = _t_mod.perf_counter()
    turn_started_at = _utcnow()
    trace_id = session.trace_id or a2a_service.new_trace_id()
    session.trace_id = trace_id

    cmd_res = _try_execute_dsh_slash_command(user_text, session.id)
    if cmd_res is not None:
        reply_txt = str(cmd_res.get("text") or "（命令执行完成）")
        _append(db, session, user_text, reply_txt, [], trace_id, "")
        _record_orchestrator_run(
            db, session, user_text, reply_txt,
            status="succeeded" if cmd_res.get("ok", True) else "failed",
            model=model, mode="command", trace_id=trace_id,
            started_at=turn_started_at, duration_ms=int((_t_mod.perf_counter() - t_turn_start) * 1000),
        )
        audit(db, "orchestrator.command", target=f"orch:{session.id}",
              detail={"plugin_key": cmd_res.get("plugin_key", ""), "ok": bool(cmd_res.get("ok"))})
        return {"reply": reply_txt, "delegations": [], "trace_id": trace_id, "reasoning": "", "files": []}

    # 通用委托决策：主 Agent 的 LLM 结合自身 MCP 工具与候选 Agent/团队统筹路由（统一走 A2A）
    zone_b, stm_hist, stm_state = _orch_stm_pre(db, session, user_text)
    mcp_servers = _enabled_mcp_servers(db)
    db_agents = _published_agents(db)
    from . import tool_registry as _tr_pre
    orch_local_tools = [
        t for t in _tr_pre.list_tools_for_orchestrator(db)
        if t.get("name") not in ("knowledge_search", "skill_script", "skill_file", "run_python")
    ]
    plan = _plan_delegation(
        db, user_text, stm_hist, db_agents,
        mcp_servers=mcp_servers, local_tools=orch_local_tools, model=model,
    )
    fallback_delegations: list[dict] = []
    if plan:
        try:
            out = _execute_delegation(db, plan["target"], plan["message"], trace_id, model=model)
            reply = out["reply"] or ""
            is_out_of_scope = "[OUT_OF_SCOPE]" in reply
            if is_out_of_scope or out["state"] == "failed":
                rej_state = "rejected" if is_out_of_scope else "failed"
                clean_reason = reply.replace("[OUT_OF_SCOPE]", "").strip() or (plan["thought"] or "超出子 Agent 职责范围")
                fallback_delegations.append({
                    "agent": plan["target"], "task_id": out["task_id"],
                    "state": rej_state, "reason": clean_reason[:160],
                    "result_preview": clean_reason[:160],
                })
            else:
                delegations = [{"agent": plan["target"], "task_id": out["task_id"],
                                "state": out["state"], "reason": plan["thought"],
                                "result_preview": reply[:160]}]
                # 主 Agent 综合子 Agent 结果
                if out["state"] == "completed":
                    raw, _u, _m = ModelGateway(db).complete(
                        GENERAL_SYSTEM + "\n\n请综合专业 Agent 的结果，给用户简洁清晰的最终回答，并说明来源。",
                        [{"role": "user", "content":
                          f"用户问题：{user_text}\n\n专业 Agent「{plan['target']}」结果：\n{reply}"}],
                        model=model,
                    )
                    reply = "" if "[mock-llm]" in raw else (raw or reply)
                del_ctx_usage = _build_delegation_context_usage(
                    db,
                    summary_system=GENERAL_SYSTEM,
                    zone_b=zone_b,
                    stm_hist=stm_hist,
                    stm_active=bool(stm_state),
                    user_text=user_text,
                    sub_reply=reply,
                    model=model,
                )
                _append(db, session, user_text, reply, delegations, trace_id, context_usage=del_ctx_usage)
                _orch_stm_post(stm_state, user_text, reply, model=model)
                _record_orchestrator_run(
                    db, session, user_text, reply,
                    status="succeeded", model=model, mode="delegation", trace_id=trace_id,
                    delegations=delegations, context_usage=del_ctx_usage,
                    started_at=turn_started_at, duration_ms=int((_t_mod.perf_counter() - t_turn_start) * 1000),
                )
                audit(db, "orchestrator.turn", target=f"orch:{session.id}",
                      detail={"mode": "delegation", "target": plan["target"]})
                db.commit()
                return {"reply": reply, "delegations": delegations, "trace_id": trace_id, "context_usage": del_ctx_usage}
        except Exception:
            pass  # 委托失败则主 Agent 自己回答

    orch, agents = _resolve_orchestrator(db, session.agent_id)

    delegations: list[dict] = list(fallback_delegations)

    # 1. 路由决策（主 Agent 定义了 system_prompt 时拼进路由系统指令）
    decision = _llm_route(db, user_text, agents, orch.system_prompt if orch else "") if agents else None
    if decision is None:
        decision = _rule_route(user_text, agents)
    if decision.get("need_more"):
        reply = decision["need_more"]
        _append(db, session, user_text, reply, delegations, trace_id)
        return {"reply": reply, "delegations": delegations, "trace_id": trace_id}
    decision.pop("need_more", None)  # 兼容旧输出形态

    target = decision.get("agent")
    if target and target not in {a.name for a in agents}:
        target = None

    # 2. 经 A2A 分发给子 Agent
    sub_results: list[dict] = []
    if target:
        idem = f"orch:{trace_id}:{len(session.history)}"
        task, created = a2a_service.get_or_create_task(
            db, idempotency_key=idem, direction="internal", agent_name=target,
            trace_id=trace_id, message=user_text,
        )
        if created and task.state in ("submitted",):
            task = a2a_service.run_internal_task(db, task)
        sub_results.append({
            "agent": target,
            "task_id": task.id,
            "state": task.state,
            "result": task.result if task.state == "completed" else "",
            "error": task.error if task.state == "failed" else "",
            "reason": decision.get("reason", ""),
        })
        delegations.append({
            "agent": target, "task_id": task.id, "state": task.state,
            "reason": decision.get("reason", ""),
            "result_preview": (task.result or task.error or "")[:160],
        })

    # 3. 综合处理（通用型主 Agent：自答一切；有子结果时综合整理）
    reasoning_total = ""
    context_usage: dict = {}
    tool_observations: list[dict] = []
    chat_files: list[dict] = []
    if sub_results:
        context = "\n".join(
            f"[{s['agent']} · {s['state']}] {s['result'] or s['error']}" for s in sub_results
        )
        sum_sys = (orch.system_prompt + "\n\n" if orch and orch.system_prompt else "") + SUMMARY_SYSTEM
        raw, usage, _used = ModelGateway(db).complete(
            sum_sys,
            [{"role": "user", "content": f"用户问题: {user_text}\n\n专业 Agent 处理结果:\n{context}\n\n请综合回复用户。"}],
        )
        reasoning_total = usage.get("reasoning_content", "")
        reply = "" if "[mock-llm]" in raw else raw
        if not reply:
            ok = [s for s in sub_results if s["state"] == "completed"]
            if ok:
                reply = f"根据 {ok[0]['agent']} 的处理结果：\n\n{ok[0]['result']}"
            else:
                reply = f"子 Agent 处理失败：{sub_results[0]['error']}"
        context_usage = _build_delegation_context_usage(
            db,
            summary_system=sum_sys,
            zone_b=zone_b,
            stm_hist=stm_hist,
            stm_active=bool(stm_state),
            user_text=user_text,
            sub_reply=context,
            model=model,
        )
    else:
        # 通用直答：严格按 Zone A -> Zone B -> Zone C -> Zone D + 工具调用（内置 + MCP + 短期记忆 + Zone D 游标精读）
        from . import tool_registry, zone_d_guard
        hits: list[dict] = []
        try:
            hits = list(rag_service.search(query=user_text).get("hits") or [])
        except Exception:
            hits = []

        _caps = _capability_block(agents, agent_store.list_teams(), mcp_servers=mcp_servers)
        zone_a_text = (
            (orch.system_prompt if orch and orch.system_prompt else "")
            + "\n\n你是一个通用型智能助手：任何问题都直接、专业地回答。"
            "日常问答无需主动提及内部分发机制；但用户询问你能调用哪些智能体/团队/MCP 工具时，如实列出下方能力清单。"
            + _caps
            + "\n若下方提供了工具执行结果或知识库检索结果，优先依据其真实结果回答并注明来源；没有则凭自身知识回答。"
        )
        zone_a_parts = {
            "general_system": zone_d_guard.estimate_tokens(zone_a_text) - zone_d_guard.estimate_tokens(_caps),
            "capabilities": zone_d_guard.estimate_tokens(_caps),
        }
        user_view, rag_view_block, zone_b_full, zd_state = _orch_zone_d_pre(
            db,
            session,
            user_text,
            zone_a_tokens=zone_d_guard.estimate_tokens(zone_a_text),
            zone_b_text=zone_b,
            stm_hist=stm_hist,
            rag_hits=hits,
            model=model,
        )
        raw_tool_tokens_acc = 0
        buf_reads_count = 0
        seen_buf_sigs: set[str] = set()
        reply = ""
        try:
            _prev_sk = tool_registry.get_active_session_key()
            tool_registry.set_active_session_context(f"orchestrator:{session.id}")
            try:
                for _step in range(4):
                    plan = _plan_tool_step(
                        db, user_text, stm_hist, mcp_servers, tool_observations,
                        model=model, stm_zone_b=zone_b_full, stm_enabled=bool(stm_state),
                        zone_d_enabled=bool(zd_state), user_view=user_view,
                    )
                    if not plan:
                        break
                    act, aargs = plan["action"], plan["action_args"]
                    dup_buf = False
                    if act == "read_zone_d_buffer" and isinstance(aargs, dict):
                        bsig = json.dumps({
                            "buf_id": str(aargs.get("buf_id") or "").strip(),
                            "line_range": str(aargs.get("line_range") or "").strip(),
                            "keyword": str(aargs.get("keyword") or "").strip(),
                            "json_filter": str(aargs.get("json_filter") or "").strip(),
                            "offset": int(aargs.get("offset") or 0),
                        }, sort_keys=True, ensure_ascii=False)
                        if bsig in seen_buf_sigs:
                            dup_buf = True
                        else:
                            seen_buf_sigs.add(bsig)
                    if dup_buf:
                        obs = "该暂存句柄的相同切片已在上方工具结果中提供，请换区间/offset或直接基于已有结果回答。"
                    else:
                        if act == "read_zone_d_buffer":
                            buf_reads_count += 1
                        raw_obs = tool_registry.invoke(db, None, act, aargs)
                        raw_obs_str = str(raw_obs)
                        raw_tool_tokens_acc += zone_d_guard.estimate_tokens(raw_obs_str)
                        for f in _delivered_files(raw_obs_str):
                            if f not in chat_files:
                                chat_files.append(f)
                        obs = _orch_zone_d_after_tool(zd_state, act, aargs, raw_obs_str)
                    tool_observations.append({"action": act, "args": aargs, "result": obs})
                    for f in _delivered_files(str(obs)):
                        if f not in chat_files:
                            chat_files.append(f)
            finally:
                tool_registry.set_active_session_context(_prev_sk)

            direct_system, msgs, context_usage = _build_orch_zone_d_turn_and_snapshot(
                session,
                zone_a_text=zone_a_text,
                zone_a_parts=zone_a_parts,
                zone_b_full=zone_b_full,
                stm_hist=stm_hist,
                stm_active=bool(stm_state),
                user_text=user_text,
                user_view=user_view,
                rag_hits=hits,
                rag_view_block=rag_view_block,
                zd_state=zd_state,
                tool_observations=tool_observations,
                raw_tool_tokens=raw_tool_tokens_acc,
                buf_reads_count=buf_reads_count,
                model=model,
            )
            raw, usage, _used = ModelGateway(db).complete(direct_system, msgs, model=model)
            reasoning_total = usage.get("reasoning_content", "")
            reply = "" if "[mock-llm]" in raw else raw
            if not reply:
                # 网关不可用：诚实说明，不要拿无关知识库内容糊弄通用问题
                reply = "模型服务当前不可用（网关返回错误或限流）。你的问题我已收到，请稍后重试；若问题与知识库相关，可以直接在「知识库」页检索。"
        finally:
            _orch_zone_d_post(zd_state, reply=reply, model=model)

    _append(db, session, user_text, reply, delegations, trace_id, reasoning_total,
            files=chat_files if not sub_results else [], context_usage=context_usage)
    _orch_stm_post(
        stm_state, user_text, reply,
        tool_digest=_compact_tool_digest(tool_observations) if not sub_results else [],
        model=model,
    )
    _record_orchestrator_run(
        db, session, user_text, reply,
        status="succeeded", model=model, mode="delegation" if sub_results else "general",
        trace_id=trace_id, delegations=delegations,
        tool_observations=tool_observations if not sub_results else [],
        files=chat_files if not sub_results else [],
        context_usage=context_usage, started_at=turn_started_at,
        duration_ms=int((_t_mod.perf_counter() - t_turn_start) * 1000),
    )
    audit(db, "orchestrator.turn", target=f"orch:{session.id}",
          detail={"delegated": bool(sub_results), "agents": [d["agent"] for d in delegations]})
    return {"reply": reply, "delegations": delegations, "trace_id": trace_id,
            "reasoning": reasoning_total, "files": chat_files if not sub_results else [],
            "context_usage": context_usage}


def _append(db: Session, session: OrchestratorSession, user_text: str, reply: str,
            delegations: list[dict], trace_id: str, reasoning: str = "", files: list[dict] | None = None,
            sub_events: list[dict] | None = None, context_usage: dict | None = None) -> None:
    session.history = [*session.history, {
        "role": "user", "content": user_text,
    }, {
        "role": "assistant", "content": reply, "delegations": delegations,
        "reasoning": reasoning,       # 思考链单独存档，不混入正文
        "files": files or [],         # 交付文件，随历史持久化供重连/切页恢复
        "sub_events": sub_events or [],  # 子 Agent 执行过程，随历史持久化
        "context_usage": context_usage or {},  # 本轮四区上下文用量快照
    }]
    if session.title == "新对话" and session.history:
        session.title = user_text[:24]


def start_session(db: Session, agent_id: str = "") -> OrchestratorSession:
    s = OrchestratorSession(id=new_id("orch"), agent_id=agent_id, trace_id=a2a_service.new_trace_id())
    db.add(s)
    db.flush()
    return s


def list_orchestrators_for_ui(db: Session) -> list[dict]:
    """可对话的主 Agent（编排型）。"""
    rows = (db.query(Agent).filter(Agent.status == "published", Agent.is_orchestrator.is_(True))
            .order_by(Agent.name, Agent.version.desc()).all())
    latest: dict[str, Agent] = {}
    for a in rows:
        latest.setdefault(a.name, a)
    return [{"id": a.id, "name": a.name, "version": a.version,
             "description": a.description, "sub_agents": a.sub_agents or []}
            for a in latest.values()]


def list_agents_for_ui(db: Session) -> list[dict]:
    return [{"name": a.name, "version": a.version, "description": a.description} for a in _published_agents(db)]
