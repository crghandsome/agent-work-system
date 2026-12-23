"""Agent Runtime（扩展点自动挂载版）。

核心：装了什么插件就自动获得什么能力，不依赖 workflow.steps。
插件按 extension_point 自动映射到生命周期阶段：
  IntentRecognizer   → 意图识别（LLM 前）
  ChunkingStrategy   → RAG 入库分块策略（本 Agent 运行时不影响，注册供 RAG 使用）
  ContextCompressor  → 压缩检索片段（RAG 后）
  MemoryProvider     → 会话记忆（LLM 前）
  WorkflowNode       → 流程节点（LLM 前执行，可注入上下文）
  (内置 RAG / LLM 为固定阶段)

workflow.steps 仅作为高级手动编排：存在时按它规定顺序执行，未配置时走自动计划。
"""
from __future__ import annotations

import time

from sqlalchemy.orm import Session

from ..models import Agent, AgentRun, Skill, new_id, utcnow
from ..plugins.builtin import PLUGIN_REGISTRY, PluginContext, WorkflowRunner
from . import rag_service, plugin_runner
from .audit_service import record_usage
from .model_gateway import ModelGateway


def _resolve_plugin_config(db, key: str, agent: Agent | None = None, slot: str | None = None) -> tuple[dict, bool]:
    """解析插件最终配置（Plugin.config < agent.plugin_config[key] < agent.plugin_config[slot]）与启用状态。"""
    from ..models import Plugin

    row = db.query(Plugin).filter(Plugin.key == key).first() if db is not None else None
    if row is not None and not row.enabled:
        return {}, False
    base_cfg = dict(row.config or {}) if row is not None else {}
    ag_cfg = {}
    if agent is not None and isinstance(agent.plugin_config, dict):
        by_key = agent.plugin_config.get(key)
        if isinstance(by_key, dict):
            ag_cfg.update(by_key)
        if slot and slot != key:
            by_slot = agent.plugin_config.get(slot)
            if isinstance(by_slot, dict):
                ag_cfg.update(by_slot)
    return {**base_cfg, **ag_cfg}, True


def agent_scope_of(agent: Agent | None, ctx=None) -> str:
    """提取稳定的 Agent 作用域键（用于 plugin-runtime 挂载隔离与 ctx.storage 持久化）。"""
    if ctx is not None and getattr(ctx, "session_key", ""):
        prefix = str(ctx.session_key).split(":", 1)[0].strip()
        if prefix:
            return prefix
    if agent is not None:
        return getattr(agent, "name", "") or getattr(agent, "id", "") or "default"
    return "default"


def _has_cordis_bundle(key: str) -> bool:
    """判断插件在 plugins/<key>/ 下是否具备标准 DSH Cordis Bundle 入口。"""
    try:
        from .artifact_store import plugin_dir

        d = plugin_dir(key)
        return (d / "package.json").is_file() and (
            (d / "index.js").is_file() or (d / "lib" / "index.js").is_file()
        )
    except Exception:
        return False


def resolve_agent_mounted_plugins(db, agent: Agent | None) -> list[dict]:
    """解析 Agent 挂载且已启用的插件列表 [{key, slot, config}]（兼容 list 与 dict 两种写法）。"""
    if agent is None or not getattr(agent, "plugin_keys", None):
        return []
    raw = agent.plugin_keys
    pairs = [(str(k), str(k)) for k in raw if k] if isinstance(raw, list) else list((raw or {}).items())
    out: list[dict] = []
    seen_keys: set[str] = set()
    for slot, key in pairs:
        if not key or key in seen_keys:
            continue
        seen_keys.add(key)
        cfg, enabled = _resolve_plugin_config(db, key, agent, slot=slot)
        if enabled:
            out.append({"key": key, "slot": slot, "config": cfg})
    return out


def _context_payload(ctx, agent_scope: str) -> dict:
    return {
        "user_input": getattr(ctx, "user_input", ""),
        "raw_user_input": getattr(ctx, "raw_user_input", "") or getattr(ctx, "user_input", ""),
        "zone_d_user_view": getattr(ctx, "zone_d_user_view", "") or "",
        "zone_d_rag_view": getattr(ctx, "zone_d_rag_view", "") or "",
        "zone_d_stats": dict(getattr(ctx, "zone_d_stats", None) or {}),
        "zone_d_budget": int(getattr(ctx, "zone_d_budget", 0) or 0),
        "agent_id": getattr(ctx, "agent_id", ""),
        "session_key": getattr(ctx, "session_key", "") or agent_scope,
        "intent": getattr(ctx, "intent", {}) or {},
        "memory": list(getattr(ctx, "memory", []) or []),
        "retrieved_chunks": list(getattr(ctx, "retrieved_chunks", []) or []),
        "injected_system": getattr(ctx, "injected_system", "") or "",
        "history_input": list(getattr(ctx, "history_input", []) or []),
        "hot_history": getattr(ctx, "hot_history", None),
        "tool_digest": list(getattr(ctx, "tool_digest", []) or []),
        "model": str(getattr(ctx, "active_model", "") or ""),
        "skip_rag": bool(getattr(ctx, "skip_rag", False)),
        "rag_top_k": getattr(ctx, "rag_top_k", None),
        "compressed": bool(getattr(ctx, "compressed", False)),
        "_intent_done": bool(getattr(ctx, "_intent_done", False)),
    }


def _apply_node_context_result(ctx, res: dict) -> None:
    if isinstance(res.get("intent"), dict) and res["intent"]:
        ctx.intent = res["intent"]
    if isinstance(res.get("memory"), list):
        ctx.memory = res["memory"]
    if isinstance(res.get("retrieved_chunks"), list):
        ctx.retrieved_chunks = res["retrieved_chunks"]
    if isinstance(res.get("injected_system"), str):
        ctx.injected_system = res["injected_system"]
    if isinstance(res.get("hot_history"), list):
        ctx.hot_history = res["hot_history"]
    if isinstance(res.get("skip_rag"), bool):
        ctx.skip_rag = res["skip_rag"]
    if res.get("rag_top_k"):
        ctx.rag_top_k = int(res.get("rag_top_k"))
    if isinstance(res.get("compressed"), bool):
        ctx.compressed = res["compressed"]
    if isinstance(res.get("_intent_done"), bool):
        ctx._intent_done = res["_intent_done"]
    if isinstance(res.get("raw_user_input"), str) and res["raw_user_input"]:
        ctx.raw_user_input = res["raw_user_input"]
    if isinstance(res.get("zone_d_user_view"), str) and res["zone_d_user_view"]:
        ctx.zone_d_user_view = res["zone_d_user_view"]
    if isinstance(res.get("zone_d_rag_view"), str) and res["zone_d_rag_view"]:
        ctx.zone_d_rag_view = res["zone_d_rag_view"]
    if isinstance(res.get("zone_d_stats"), dict) and res["zone_d_stats"]:
        ctx.zone_d_stats = res["zone_d_stats"]


def _apply_plugin(db, key: str, ctx, agent: Agent | None = None, *,
                  slot: str | None = None, hook: str = "before_llm",
                  hook_data: dict | None = None) -> tuple[dict, bool]:
    """执行单个插件（兼容直接测试或降级回退调用）：优先经 Node Cordis，不可用时回退 Python 执行器。"""
    cfg, enabled = _resolve_plugin_config(db, key, agent, slot=slot)
    if not enabled:
        return {"skipped": True, "reason": f"插件 {key} 已停用"}, key in PLUGIN_REGISTRY

    if hook in ("before_rag", "after_rag", "before_llm", "after_llm") and _has_cordis_bundle(key):
        try:
            from . import plugin_runtime_client

            scope = agent_scope_of(agent, ctx)
            res = plugin_runtime_client.run_hook(
                scope,
                [{"key": key, "slot": slot or key, "config": cfg}],
                hook,
                context=_context_payload(ctx, scope),
                hook_data=hook_data or {},
            )
            _apply_node_context_result(ctx, res)
            tr_res = dict((res.get("traces") or [{}])[0].get("result") or {})
            tr_res["runtime"] = "dsh-cordis-node"
            if hook == "after_llm" and isinstance(res.get("answer"), str):
                tr_res["answer"] = res["answer"]
            if res.get("block"):
                tr_res["block"] = True
                tr_res["block_message"] = str(res.get("block_message") or "请求已被安全插件拦截")
            return tr_res, (key in PLUGIN_REGISTRY)
        except Exception:
            pass

    if key in PLUGIN_REGISTRY:
        if hook == "before_llm":
            return PLUGIN_REGISTRY[key].apply(ctx, cfg), True
        if hook == "after_llm" and hasattr(PLUGIN_REGISTRY[key], "after_run"):
            if isinstance((hook_data or {}).get("tool_digest"), list):
                ctx.tool_digest = list((hook_data or {}).get("tool_digest") or [])
            return PLUGIN_REGISTRY[key].after_run(ctx, str((hook_data or {}).get("answer") or ""), cfg), True
        return {"skipped": True, "hook": hook}, True
    p = plugin_runner.resolve(db, key)
    if p:
        return plugin_runner.execute(p, ctx, cfg, hook=hook, hook_data=hook_data), False
    return {"error": f"插件 {key} 不可用"}, False


def _py_exec_fallback(db, agent: Agent, ctx, items: list[dict], *, hook: str,
                      hook_data: dict | None = None, stage_label: str | None = None) -> tuple[dict, list[dict]]:
    """无 Cordis Bundle 目录或 Sidecar 离线时的 Python 回退执行链。"""
    state = dict(hook_data or {})
    state.setdefault("block", False)
    state.setdefault("block_message", "")
    traces: list[dict] = []
    stage = stage_label or hook

    for item in items:
        key, slot, cfg = item["key"], item["slot"], item["config"]
        if hook == "before_llm":
            try:
                if key in PLUGIN_REGISTRY:
                    res = PLUGIN_REGISTRY[key].apply(ctx, cfg)
                else:
                    p = plugin_runner.resolve(db, key)
                    if not p or "before_llm" not in plugin_runner.configured_hooks(cfg):
                        continue
                    res = plugin_runner.execute(p, ctx, cfg, hook="before_llm")
                if not res.get("skipped"):
                    traces.append({"stage": stage, "plugin": key, "slot": slot, "result": res})
                if res.get("block"):
                    state["block"] = True
                    state["block_message"] = str(res.get("block_message") or "请求已被安全插件拦截")
                    break
            except Exception as exc:
                traces.append({"stage": stage, "plugin": key, "slot": slot, "error": str(exc)})
            continue

        if key in PLUGIN_REGISTRY:
            plugin_obj = PLUGIN_REGISTRY[key]
            if hook == "after_tool" and hasattr(plugin_obj, "after_tool"):
                try:
                    res = plugin_obj.after_tool(
                        ctx,
                        str(state.get("tool") or ""),
                        state.get("args") or {},
                        str(state.get("observation") or ""),
                        cfg,
                    )
                    if isinstance(res.get("observation"), str):
                        state["observation"] = res["observation"]
                    if not res.get("skipped"):
                        traces.append({"stage": stage, "plugin": key, "slot": slot, "result": res.get("plugin_trace") or res})
                except Exception as exc:
                    traces.append({"stage": stage, "plugin": key, "slot": slot, "error": str(exc)})
                continue
            if hook == "after_llm" and hasattr(plugin_obj, "after_run"):
                try:
                    if isinstance(state.get("tool_digest"), list):
                        ctx.tool_digest = list(state.get("tool_digest") or [])
                    res = plugin_obj.after_run(ctx, str(state.get("answer") or ""), cfg)
                    traces.append({"stage": stage, "plugin": key, "slot": slot, "result": res})
                except Exception as exc:
                    traces.append({"stage": stage, "plugin": key, "slot": slot, "error": str(exc)})
            continue

        if hook not in plugin_runner.configured_hooks(cfg):
            continue
        p = plugin_runner.resolve(db, key)
        if not p:
            continue
        try:
            res = plugin_runner.execute(p, ctx, cfg, hook=hook, hook_data=state)
            if res.get("skipped"):
                continue
            traces.append({"stage": stage, "plugin": key, "slot": slot, "result": res})
            if hook == "before_tool" and isinstance(res.get("args"), dict):
                state["args"] = res["args"]
            if hook == "after_tool" and isinstance(res.get("observation"), str):
                state["observation"] = res["observation"]
            if hook == "after_tool" and isinstance(res.get("zone_d_stats"), dict) and res["zone_d_stats"]:
                ctx.zone_d_stats = res["zone_d_stats"]
            if hook == "after_llm" and isinstance(res.get("answer"), str):
                state["answer"] = res["answer"]
            if res.get("block"):
                state["block"] = True
                state["block_message"] = str(res.get("block_message") or "请求已被安全插件拦截")
                break
        except Exception as exc:
            traces.append({"stage": stage, "plugin": key, "slot": slot, "error": str(exc)})

    return state, traces


def _run_cordis_stage(agent: Agent, ctx, cordis_mounted: list[dict], hook: str, stage_label: str) -> tuple[bool, list[dict]]:
    """批量在 plugin-runtime 执行一个 Cordis 前置阶段（before_rag / after_rag / before_llm）。"""
    if not cordis_mounted:
        return True, []
    from . import plugin_runtime_client

    scope = agent_scope_of(agent, ctx)
    res = plugin_runtime_client.run_hook(
        scope,
        cordis_mounted,
        hook,
        context=_context_payload(ctx, scope),
    )
    _apply_node_context_result(ctx, res)
    traces: list[dict] = []
    for tr in (res.get("traces") or []):
        tr_res = dict(tr.get("result") or {})
        tr_res["runtime"] = "dsh-cordis-node"
        traces.append({
            "stage": stage_label,
            "plugin": tr.get("plugin", ""),
            "slot": tr.get("slot", ""),
            "result": tr_res,
        })
    if res.get("block"):
        ctx._blocked = True
        ctx._block_message = str(res.get("block_message") or "请求已被安全插件拦截")
    return True, traces


def run_pre_llm_pipeline(
    db: Session,
    agent: Agent,
    ctx: PluginContext,
    *,
    use_rag: bool = True,
    force_rag: bool = True,
) -> list[dict]:
    """纯钩子驱动的前置生命周期管线：
      1. rag/before     (before_rag) — 由注册了 `rag/before` 的插件自决定执行
      2. rag                         — 向量检索（遵循 skip_rag / rag_top_k）
      3. rag/after      (after_rag)  — 若有召回片段，由注册了 `rag/after` 的插件自决定执行
      4. agent/pre-step (before_llm) — 由注册了 `agent/pre-step` 或 `systemPrompt.section` 的插件自决定执行
    """
    mounted = resolve_agent_mounted_plugins(db, agent)
    mounted.sort(key=lambda m: 1 if m.get("key") == "compress_zone_d" else 0)
    cordis_mounted = [m for m in mounted if _has_cordis_bundle(m["key"])]
    py_mounted = [m for m in mounted if not _has_cordis_bundle(m["key"])]
    traces: list[dict] = []

    def _effective_ep(k: str) -> str:
        p = PLUGIN_REGISTRY.get(k)
        if p:
            return getattr(p, "extension_point", "")
        row = plugin_runner.resolve(db, k)
        return row.extension_point if row else ""

    cordis_alive = bool(cordis_mounted)
    if cordis_alive:
        try:
            _, tr1 = _run_cordis_stage(agent, ctx, cordis_mounted, "before_rag", "rag/before")
            traces.extend(tr1)
            if getattr(ctx, "_blocked", False):
                return traces
        except Exception:
            cordis_alive = False
            py_mounted = mounted

    if not cordis_alive or py_mounted:
        py_intent = [m for m in py_mounted if _effective_ep(m["key"]) == "IntentRecognizer"]
        st1, tr1 = _py_exec_fallback(db, agent, ctx, py_intent, hook="before_llm", stage_label="rag/before")
        traces.extend(tr1)
        if st1.get("block"):
            ctx._blocked = True
            ctx._block_message = str(st1.get("block_message") or "请求已被安全插件拦截")
            return traces

    if getattr(ctx, "skip_rag", False):
        traces.append({"stage": "rag", "plugin": "",
                       "result": {"skipped": True, "reason": f"intent={ctx.intent.get('intent', '')}"}})
    elif force_rag or use_rag or (getattr(ctx, "intent", None) or {}).get("intent") in ("search_knowledge",):
        try:
            search_kw = {"query": ctx.user_input}
            if getattr(ctx, "rag_top_k", None):
                search_kw["top_k"] = ctx.rag_top_k
            r = rag_service.search(**search_kw)
            ctx.retrieved_chunks = r["hits"]
            traces.append({
                "stage": "rag", "plugin": "",
                "result": {"hits": len(r["hits"]), "reranked": r["reranked"],
                           "top_k": search_kw.get("top_k", 5)},
            })
        except Exception as exc:
            traces.append({"stage": "rag", "plugin": "", "error": str(exc)})

    if getattr(ctx, "retrieved_chunks", None):
        if cordis_alive:
            try:
                _, tr3 = _run_cordis_stage(agent, ctx, cordis_mounted, "after_rag", "rag/after")
                traces.extend(tr3)
                if getattr(ctx, "_blocked", False):
                    return traces
            except Exception:
                cordis_alive = False
                py_mounted = mounted
        if not cordis_alive or py_mounted:
            py_comp = [m for m in py_mounted if _effective_ep(m["key"]) == "ContextCompressor" and m["key"] != "compress_zone_d"]
            st3, tr3 = _py_exec_fallback(db, agent, ctx, py_comp, hook="before_llm", stage_label="rag/after")
            traces.extend(tr3)
            if st3.get("block"):
                ctx._blocked = True
                ctx._block_message = str(st3.get("block_message") or "请求已被安全插件拦截")
                return traces

    if cordis_alive:
        try:
            _, tr4 = _run_cordis_stage(agent, ctx, cordis_mounted, "before_llm", "agent/pre-step")
            traces.extend(tr4)
            if getattr(ctx, "_blocked", False):
                return traces
        except Exception:
            cordis_alive = False
            py_mounted = mounted

    if not cordis_alive or py_mounted:
        handled = {"IntentRecognizer", "ContextCompressor"}
        py_rest = [m for m in py_mounted if _effective_ep(m["key"]) not in handled or m["key"] == "compress_zone_d"]
        st4, tr4 = _py_exec_fallback(db, agent, ctx, py_rest, hook="before_llm", stage_label="agent/pre-step")
        traces.extend(tr4)
        if st4.get("block"):
            ctx._blocked = True
            ctx._block_message = str(st4.get("block_message") or "请求已被安全插件拦截")

    return traces


def run_lifecycle_hook(db, agent: Agent, ctx: PluginContext, hook: str,
                       hook_data: dict | None = None) -> tuple[dict, list[dict]]:
    """批量执行指定生命周期钩子（before_tool / after_tool / after_llm）。"""
    state = dict(hook_data or {})
    state.setdefault("block", False)
    state.setdefault("block_message", "")
    traces: list[dict] = []

    mounted = resolve_agent_mounted_plugins(db, agent)
    mounted.sort(key=lambda m: 1 if m.get("key") == "compress_zone_d" else 0)
    cordis_mounted = [m for m in mounted if _has_cordis_bundle(m["key"])]
    py_mounted = [m for m in mounted if not _has_cordis_bundle(m["key"])]

    if cordis_mounted:
        try:
            from . import plugin_runtime_client

            scope = agent_scope_of(agent, ctx)
            res = plugin_runtime_client.run_hook(
                scope,
                cordis_mounted,
                hook,
                context=_context_payload(ctx, scope),
                hook_data=state,
            )
            if hook == "before_tool" and isinstance(res.get("args"), dict):
                state["args"] = res["args"]
            if hook == "after_tool" and isinstance(res.get("observation"), str):
                state["observation"] = res["observation"]
            if hook == "after_tool" and isinstance(res.get("zone_d_stats"), dict) and res["zone_d_stats"]:
                ctx.zone_d_stats = res["zone_d_stats"]
            if hook == "after_llm" and isinstance(res.get("answer"), str):
                state["answer"] = res["answer"]
            for tr in (res.get("traces") or []):
                tr_res = dict(tr.get("result") or {})
                tr_res["runtime"] = "dsh-cordis-node"
                traces.append({
                    "stage": hook,
                    "plugin": tr.get("plugin", ""),
                    "slot": tr.get("slot", ""),
                    "result": tr_res,
                })
            if res.get("block"):
                state["block"] = True
                state["block_message"] = str(res.get("block_message") or "请求已被安全插件拦截")
                return state, traces
        except Exception:
            py_mounted = mounted

    if py_mounted:
        st_py, tr_py = _py_exec_fallback(db, agent, ctx, py_mounted, hook=hook, hook_data=state)
        state.update(st_py)
        traces.extend(tr_py)

    return state, traces


def run_after_hooks(db, agent: Agent, ctx: PluginContext, answer: str) -> list[dict]:
    """兼容旧调用：执行 after_llm 钩子并返回轨迹列表。"""
    _, traces = run_lifecycle_hook(db, agent, ctx, "after_llm", {"answer": answer})
    return traces


def _format_legacy_pre_traces(pre_traces: list[dict]) -> list[dict]:
    out = []
    for t in pre_traces:
        st = t.get("stage", "")
        if st == "rag":
            r = t.get("result") or {}
            out.append({"step": "rag", **({"skipped": True, "reason": r.get("reason", "")} if r.get("skipped") else r)})
        else:
            out.append({"step": st, "plugin": t.get("plugin", ""), "slot": t.get("slot", ""),
                        "result": t.get("result") or t.get("error"), "ms": 0})
    return out


def run_agent(
    db: Session,
    agent: Agent,
    input_text: str,
    use_rag: bool = True,
    on_event=None,
    history: list[dict] | None = None,
    model: str = "",
    session_id: str = "",
) -> AgentRun:
    t_run = time.perf_counter()
    run = AgentRun(id=new_id("run"), agent_id=agent.id, agent_version=agent.version, input_text=input_text)
    db.add(run)
    db.flush()

    # 独立智能体模式：所有 Agent 默认走 ReAct 工作循环。
    # 插件提供的基础能力（记忆/意图/检索/注入）在循环前置阶段执行，与自主工具调用叠加，不冲突。
    # 仅显式 _agent_mode=legacy 时保留旧编排驱动行为。
    _pc = agent.plugin_config or {}
    if _pc.get("_agent_mode") != "legacy":
        from . import agent_loop

        try:
            result = agent_loop.run_agent_loop(
                db, agent, input_text, on_event=on_event, history=history,
                model_override=model, session_id=session_id,
            )
            run.output_text = result["answer"]
            run.status = result["status"]
            run.steps = result["steps"]
            run.files = result.get("files", [])
            ctx_u = result.get("context_usage") or {}
            used_model = (ctx_u.get("model") if isinstance(ctx_u, dict) else "") or model or agent.model or ""
            run.token_usage = {
                "source": "playground",
                "model": used_model,
                "duration_ms": _ms(t_run),
                **({"context_usage": ctx_u} if ctx_u else {}),
            }
            if result.get("error"):
                run.error = str(result.get("error"))
            run.finished_at = utcnow()
            db.flush()
            return run
        except Exception as exc:
            run.status = "failed"
            run.error = f"{type(exc).__name__}: {exc}"
            run.token_usage = {"source": "playground", "model": model or agent.model or "", "duration_ms": _ms(t_run)}
            run.finished_at = utcnow()
            db.flush()
            raise

    steps_trace: list[dict] = []
    usage_total = {"input_tokens": 0, "output_tokens": 0}
    ctx = PluginContext(
        session_key=f"{agent.name}:{session_id or run.id}",
        user_input=input_text,
        agent_id=agent.id,
        run_id=run.id,
        history_input=list(history or []),
    )

    try:
        wf_errors = WorkflowRunner.validate(agent.workflow or {})
        if wf_errors:
            raise ValueError("; ".join(wf_errors))

        pre_traces = run_pre_llm_pipeline(db, agent, ctx, use_rag=use_rag, force_rag=False)
        steps_trace.extend(_format_legacy_pre_traces(pre_traces))

        t0 = time.perf_counter()
        if getattr(ctx, "_blocked", False):
            run.output_text = getattr(ctx, "_block_message", "请求已被安全插件拦截")
        else:
            system = _build_system(db, agent, ctx)
            gw = ModelGateway(db)
            reply, usage, used = gw.complete(
                system, [{"role": "user", "content": input_text}],
                model=(model or agent.model), budget_tokens=agent.plugin_config.get("_budget_tokens"),
            )
            usage_total["input_tokens"] += usage.get("input_tokens", 0)
            usage_total["output_tokens"] += usage.get("output_tokens", 0)
            steps_trace.append({"step": "llm", "model": used, "ms": _ms(t0)})
            al_state, al_traces = run_lifecycle_hook(db, agent, ctx, "after_llm", {"answer": reply})
            run.output_text = str(al_state.get("block_message") or "回答触发合规策略，已拦截") if al_state.get("block") else str(al_state.get("answer") or reply)
            for ah in al_traces:
                steps_trace.append({"step": ah["stage"], "plugin": ah["plugin"],
                                    "result": ah.get("result") or ah.get("error"), "ms": 0})

        run.status = "succeeded"
    except Exception as exc:
        run.status = "failed"
        run.error = f"{type(exc).__name__}: {exc}"

    run.steps = steps_trace
    run.token_usage = {
        **usage_total,
        "source": "playground",
        "model": model or agent.model or "",
        "duration_ms": _ms(t_run),
    }
    if run.status != "running":
        run.finished_at = utcnow()
    record_usage(db, f"agent:{agent.name}@{agent.version}", "run", input_tokens=usage_total["input_tokens"],
                 output_tokens=usage_total["output_tokens"])
    db.flush()
    return run


def _build_system(db: Session, agent: Agent, ctx: PluginContext) -> str:
    from .artifact_store import load_skill_bundle

    parts = [agent.system_prompt] if agent.system_prompt else []
    injected = getattr(ctx, "injected_system", "")
    if injected:
        parts.append(injected)
    skill_instructions = []
    for key in agent.skill_keys:
        skill = db.query(Skill).filter(Skill.name == key, Skill.status == "published").first()
        if not skill:
            continue
        # 制品加载：哈希校验（审核内容=运行内容），失败降级到数据库文本缓存
        bundle = load_skill_bundle(skill.name, skill.artifact_sha256) if skill.artifact_sha256 else None
        if bundle:
            body = bundle["instructions"]
            refs = ""
            for rel, text in bundle["references"].items():
                refs += f"\n\n#### references/{rel}\n{text}"
            scripts_note = f"\n（包内脚本 {bundle['scripts']} 需沙箱执行，当前版本仅列出）" if bundle["scripts"] else ""
            skill_instructions.append(
                f"## Skill: {skill.name}\n{skill.description}\n\n{body}{scripts_note}{refs}"
            )
        else:
            skill_instructions.append(f"## Skill: {skill.name}\n{skill.description}\n\n{skill.instructions}")
    if skill_instructions:
        parts.append("### 已加载 Skill\n" + "\n\n".join(skill_instructions))
    if ctx.retrieved_chunks:
        rag_block = "\n---\n".join(f"[{h['title']}] {h['text']}" for h in ctx.retrieved_chunks)
        parts.append("### 知识库检索结果（仅供参考，引用需核实）\n" + rag_block)
    if ctx.memory:
        parts.append("### 会话记忆\n" + "\n".join(ctx.memory))
    return "\n\n".join(p for p in parts if p.strip()) or "你是一个有用的助手。"


def _ms(t0: float) -> int:
    return int((time.perf_counter() - t0) * 1000)
