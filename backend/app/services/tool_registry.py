"""Agent 工具注册表：把平台能力标准化为 LLM 可自主调用的工具。

内置工具（4 类）：
- knowledge_search：检索知识库（RAG + 重排）
- skill_script：执行 Skill 包内脚本（受限：仅 Python，超时，cwd 锁在 skill 目录）
- a2a_delegate：委托其他 Agent / 团队（经 A2A）
- plugin_action：调用已安装插件的行为

扩展点（预留）：
- MCP 工具：register_tool() 可动态注册外部 MCP 工具
- 自定义工具：用户也可通过 register_tool() 注册

每个工具定义：{name, description, parameters(JSON Schema), handler}
handler 签名：(db, agent, **kwargs) -> str
"""
from __future__ import annotations

import os
import subprocess
from pathlib import Path
from typing import Callable

from sqlalchemy.orm import Session

TOOLS: dict[str, dict] = {}

# 最近一次 skill_script 使用的 run_key（线程局部，供 SSE 层发 file 事件）
import threading
_ctx = threading.local()


def _set_last_run_key(key: str) -> None:
    _ctx.last_run_key = key


def get_last_run_key() -> str:
    return getattr(_ctx, "last_run_key", "")


def set_active_session_context(session_key: str) -> None:
    _ctx.session_key = str(session_key or "")


def get_active_session_key() -> str:
    return str(getattr(_ctx, "session_key", "") or "")


def set_active_event_emitter(emitter) -> None:
    _ctx.event_emitter = emitter


def get_active_event_emitter():
    return getattr(_ctx, "event_emitter", None)


def set_active_cancel_event(cancel_event) -> None:
    _ctx.cancel_event = cancel_event


def get_active_cancel_event():
    return getattr(_ctx, "cancel_event", None)


def register_tool(name: str, description: str, parameters: dict,
                  handler: Callable, source: str = "builtin") -> None:
    """注册工具（MCP / 自定义工具也走这个入口）。"""
    TOOLS[name] = {"name": name, "description": description,
                   "parameters": parameters, "handler": handler, "source": source}


def _global_dsh_tools() -> list[dict]:
    """收集全局活跃 DSH 插件暴露的能力工具（如 ctx.web.registerSearchProvider 与全局 ctx.tools）。"""
    out: list[dict] = []
    try:
        from . import plugin_runtime_client

        caps = plugin_runtime_client.get_global_capabilities()
        search_provs = caps.get("web_search_providers") or []
        if any(s.get("available") for s in search_provs) or search_provs:
            out.append({
                "name": "web_search",
                "description": "通过 DSH 联网搜索插件（ctx.web）搜索最新互联网信息并获取引用来源",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "query": {"type": "string", "description": "搜索关键词或问题"},
                        "max_results": {"type": "integer", "description": "最多返回结果条数（默认 8）"},
                    },
                    "required": ["query"],
                },
                "source": "dsh-web",
            })
        for gt in caps.get("global_tools") or []:
            if not gt.get("name"):
                continue
            out.append({
                "name": gt["name"],
                "description": gt.get("description") or "",
                "parameters": gt.get("parameters") or {"type": "object", "properties": {}},
                "source": f"plugin:{gt.get('plugin_key', 'global')}",
            })
    except Exception:
        pass
    return out


def list_tools() -> list[dict]:
    base = [{"name": t["name"], "description": t["description"],
             "parameters": t["parameters"], "source": t["source"]}
            for t in TOOLS.values()]
    seen = {t["name"] for t in base}
    for gt in _global_dsh_tools():
        if gt["name"] not in seen:
            seen.add(gt["name"])
            base.append(gt)
    return base


def resolve_agent_plugin_capabilities(db: Session | None, agent) -> dict:
    """解析 Agent 所挂载 DSH Host 插件对外暴露的动态工具与禁用工具规则。"""
    empty = {"tools": [], "restricted_tools": [], "mounted": []}
    if agent is None or not getattr(agent, "plugin_keys", None):
        return empty
    mounted: list[dict] = []
    try:
        from . import plugin_runtime_client
        from .run_service import _has_cordis_bundle, agent_scope_of, resolve_agent_mounted_plugins

        all_mounted = resolve_agent_mounted_plugins(db, agent)
        mounted = [m for m in all_mounted if _has_cordis_bundle(m["key"])]
        if not mounted:
            mounted = all_mounted
            raise RuntimeError("no cordis bundle")
        scope = get_active_session_key().split(":", 1)[0] if ":" in get_active_session_key() else agent_scope_of(agent)
        resolved = plugin_runtime_client.resolve_agent(scope, mounted)
        return {
            "tools": resolved.get("tools") or [],
            "restricted_tools": resolved.get("restricted_tools") or [],
            "mounted": mounted,
        }
    except Exception:
        # Sidecar 离线兜底：从内置 Python PLUGIN_REGISTRY 读取插件声明的工具
        from ..plugins.builtin import PLUGIN_REGISTRY
        from .run_service import resolve_agent_mounted_plugins

        if not mounted and db is not None:
            mounted = resolve_agent_mounted_plugins(db, agent)
        py_tools: list[dict] = []
        for m in mounted:
            plug = PLUGIN_REGISTRY.get(m["key"])
            if plug and hasattr(plug, "get_tools"):
                for t in plug.get_tools():
                    py_tools.append({
                        "name": t["name"],
                        "description": t.get("description", ""),
                        "parameters": t.get("parameters") or {"type": "object", "properties": {}},
                        "plugin_key": m["key"],
                    })
        return {"tools": py_tools, "restricted_tools": [], "mounted": mounted}


def list_tools_for_orchestrator(db: Session | None = None) -> list[dict]:
    """返回主 Agent（智能对话）可用工具：启用的核心内置 + 主Agent挂载的平台/本地工具 + 全局DSH工具。"""
    from . import local_tool_service

    init_builtin_tools()
    all_lt = {t["name"]: t for t in local_tool_service.list_all_local_tools(db)}
    out: list[dict] = []
    seen: set[str] = set()

    for name, t in TOOLS.items():
        if t.get("source") == "builtin":
            meta = all_lt.get(name)
            if meta and (not meta["enabled"] or not meta["mount_orchestrator"]):
                continue
        seen.add(name)
        out.append({"name": t["name"], "description": t["description"],
                    "parameters": t["parameters"], "source": t["source"]})

    for lt in all_lt.values():
        if lt["source"] in ("builtin-platform", "local") and lt["enabled"] and lt["mount_orchestrator"]:
            if lt["name"] not in seen:
                seen.add(lt["name"])
                out.append({
                    "name": lt["name"],
                    "description": f"[{lt['title']}] {lt['description']}",
                    "parameters": lt["parameters"],
                    "source": lt["source"],
                })

    for gt in _global_dsh_tools():
        if gt["name"] not in seen:
            seen.add(gt["name"])
            out.append(gt)
    return out


def list_tools_for_agent(db: Session | None = None, agent=None) -> list[dict]:
    """返回指定 Agent 可见的工具列表（过滤 ctx.tools.restrict 并追加显式挂载的本地工具与插件工具）。"""
    from . import local_tool_service

    all_lt = {t["name"]: t for t in local_tool_service.list_all_local_tools(db)}
    base = [
        t for t in list_tools()
        if not (t.get("source") == "builtin" and all_lt.get(t["name"]) and not all_lt[t["name"]]["enabled"])
    ]
    if agent is None:
        return base
    explicit_tools = set(getattr(agent, "tool_keys", None) or [])
    seen_base = {t["name"] for t in base}
    for tname in explicit_tools:
        lt = all_lt.get(tname)
        if lt and lt["enabled"] and lt["source"] in ("builtin-platform", "local") and tname not in seen_base:
            seen_base.add(tname)
            base.append({
                "name": lt["name"],
                "description": f"[{lt['title']}] {lt['description']}",
                "parameters": lt["parameters"],
                "source": lt["source"],
            })

    caps = resolve_agent_plugin_capabilities(db, agent)
    restricted = set(caps.get("restricted_tools") or [])
    visible = [t for t in base if t["name"] not in restricted]
    seen_idx = {t["name"]: i for i, t in enumerate(visible)}
    for pt in caps.get("tools") or []:
        tname = pt.get("name")
        if not tname or tname in restricted:
            continue
        item = {
            "name": tname,
            "description": pt.get("description", ""),
            "parameters": pt.get("parameters") or {"type": "object", "properties": {}},
            "source": f"plugin:{pt.get('plugin_key', '')}",
        }
        if tname in seen_idx:
            visible[seen_idx[tname]] = item
        else:
            seen_idx[tname] = len(visible)
            visible.append(item)
    return visible


def get_tool(name: str) -> dict | None:
    return TOOLS.get(name)


def invoke(db: Session, agent, name: str, args: dict) -> str:
    """调用工具（内置/MCP/插件动态注册工具），返回字符串结果（供 LLM 观察）。"""
    if agent is not None and getattr(agent, "plugin_keys", None):
        caps = resolve_agent_plugin_capabilities(db, agent)
        if name in set(caps.get("restricted_tools") or []):
            return f"[插件限制] 工具 {name} 已被当前 Agent 插件策略隐藏或禁用"
        matched_pt = next((pt for pt in (caps.get("tools") or []) if pt.get("name") == name), None)
        if matched_pt:
            sk = get_active_session_key() or f"{getattr(agent, 'name', 'default')}:loop"
            try:
                from . import plugin_runtime_client
                from .run_service import _has_cordis_bundle, agent_scope_of

                if _has_cordis_bundle(matched_pt.get("plugin_key", "")):
                    scope = sk.split(":", 1)[0] if ":" in sk else agent_scope_of(agent)
                    res = plugin_runtime_client.execute_tool(
                        scope,
                        caps["mounted"],
                        name,
                        args=args or {},
                        context={
                            "agent_id": getattr(agent, "id", ""),
                            "agent_name": getattr(agent, "name", ""),
                            "session_key": sk,
                        },
                    )
                    if res.get("ok"):
                        out_txt = str(res.get("result", ""))
                        if name == "read_zone_d_buffer" and "未找到暂存句柄" in out_txt:
                            from ..plugins.builtin import ZoneDCompressorPlugin

                            m_cfg = next((m.get("config") for m in caps["mounted"] if m["key"] == "compress_zone_d"), {})
                            return ZoneDCompressorPlugin().execute_tool(name, args or {}, session_key=sk, config=m_cfg)
                        return out_txt
                    return f"插件工具 {name} 执行失败: {res.get('error', 'unknown error')}"
            except Exception as exc:
                from ..plugins.builtin import PLUGIN_REGISTRY

                pk = matched_pt.get("plugin_key", "")
                plug = PLUGIN_REGISTRY.get(pk)
                if plug and hasattr(plug, "execute_tool"):
                    m_cfg = next((m.get("config") for m in caps["mounted"] if m["key"] == pk), {})
                    return plug.execute_tool(name, args or {}, session_key=sk, config=m_cfg)
                return f"插件工具 {name} 执行失败: {type(exc).__name__}: {exc}"
            from ..plugins.builtin import PLUGIN_REGISTRY

            pk = matched_pt.get("plugin_key", "")
            plug = PLUGIN_REGISTRY.get(pk)
            if plug and hasattr(plug, "execute_tool"):
                m_cfg = next((m.get("config") for m in caps["mounted"] if m["key"] == pk), {})
                return plug.execute_tool(name, args or {}, session_key=sk, config=m_cfg)

    if name == "recall_short_term_memory":
        from ..models import Plugin
        from ..plugins.builtin import ShortTermMemoryPlugin

        sk = get_active_session_key() or "orchestrator:default"
        scope = sk.split(":", 1)[0] if ":" in sk else "orchestrator"
        row = db.query(Plugin).filter(Plugin.key == "memory_short_term", Plugin.enabled.is_(True)).first() if db is not None else None
        cfg = dict(row.config or {}) if row is not None else {}
        try:
            from . import plugin_runtime_client
            from .run_service import _has_cordis_bundle

            if _has_cordis_bundle("memory_short_term"):
                res = plugin_runtime_client.execute_tool(
                    scope,
                    [{"key": "memory_short_term", "slot": "memory", "config": cfg}],
                    name,
                    args=args or {},
                    context={"session_key": sk, "agent_id": scope},
                )
                if res.get("ok"):
                    return str(res.get("result", ""))
        except Exception:
            pass
        return ShortTermMemoryPlugin().execute_tool(name, args or {}, session_key=sk, config=cfg)

    if name in ("recall_ontology_memory", "remember_memory", "forget_memory"):
        from ..models import Plugin
        from ..plugins.builtin import LongTermMemoryPlugin

        sk = get_active_session_key() or "orchestrator:default"
        row = db.query(Plugin).filter(Plugin.key == "memory_long_term", Plugin.enabled.is_(True)).first() if db is not None else None
        cfg = dict(row.config or {}) if row is not None else {}
        return LongTermMemoryPlugin().execute_tool(name, args or {}, session_key=sk, config=cfg)

    if name == "read_zone_d_buffer":
        from ..models import Plugin
        from ..plugins.builtin import ZoneDCompressorPlugin
        from . import zone_d_guard

        sk = get_active_session_key() or "orchestrator:default"
        scope = sk.split(":", 1)[0] if ":" in sk else "orchestrator"
        row = db.query(Plugin).filter(Plugin.key == "compress_zone_d", Plugin.enabled.is_(True)).first() if db is not None else None
        cfg = dict(row.config or {}) if row is not None else {}
        pad = zone_d_guard.get_or_create_scratchpad(sk, scope)
        if pad.entries:
            return ZoneDCompressorPlugin().execute_tool(name, args or {}, session_key=sk, config=cfg)
        try:
            from . import plugin_runtime_client
            from .run_service import _has_cordis_bundle

            if _has_cordis_bundle("compress_zone_d"):
                res = plugin_runtime_client.execute_tool(
                    scope,
                    [{"key": "compress_zone_d", "slot": "compress_zone_d", "config": cfg}],
                    name,
                    args=args or {},
                    context={"session_key": sk, "agent_id": scope},
                )
                if res.get("ok"):
                    return str(res.get("result", ""))
        except Exception:
            pass
        return ZoneDCompressorPlugin().execute_tool(name, args or {}, session_key=sk, config=cfg)

    if name == "web_search" and name not in TOOLS:
        try:
            from . import plugin_runtime_client

            r = plugin_runtime_client.web_search(
                query=str((args or {}).get("query") or ""),
                max_results=int((args or {}).get("max_results") or 8),
            )
            lines = []
            if r.get("content"):
                lines.append(str(r["content"]))
            for idx, src in enumerate(r.get("sources") or [], 1):
                lines.append(f"[{idx}] {src.get('title', '')} ({src.get('url', '')})\n{src.get('snippet', '')}")
            return "\n\n".join(lines) if lines else "未搜索到相关内容。"
        except Exception as exc:
            return f"web_search 执行失败: {type(exc).__name__}: {exc}"

    from . import local_tool_service

    all_lt = {t["name"]: t for t in local_tool_service.list_all_local_tools(db)}
    if name in all_lt:
        lt_item = all_lt[name]
        if not lt_item["enabled"]:
            return f"工具「{name}」已在本地工具市场禁用"
        if lt_item["source"] in ("builtin-platform", "local"):
            return local_tool_service.invoke_tool(db, agent, name, args or {})

    t = TOOLS.get(name)
    if not t:
        # 兜底尝试全局 DSH 插件注册的工具（ctx.tools.register）
        try:
            from . import plugin_runtime_client

            res = plugin_runtime_client.execute_tool(
                "__global__", [], name, args=args or {}, context={}
            )
            if res.get("ok"):
                return str(res.get("result", ""))
        except Exception:
            pass
        return f"工具不存在: {name}。可用工具: {list(TOOLS)}"
    try:
        return t["handler"](db, agent, **(args or {}))
    except Exception as exc:
        return f"工具 {name} 执行失败: {type(exc).__name__}: {exc}"


# ── 内置工具实现 ──

def _knowledge_search(db, agent, query: str, top_k: int = 5) -> str:
    from . import rag_service

    r = rag_service.search(query=query, top_k=top_k)
    if not r["hits"]:
        return "知识库无相关结果。"
    return "\n---\n".join(f"[{h['title']}] {h['text'][:600]}" for h in r["hits"])


def _skill_script(db, agent, skill_name: str, script: str, args: str = "", run_key: str = "") -> str:
    """执行 Skill 包内脚本，产物落 outputs/<run_key>/，返回文本含 [交付文件] 标记。

    兼容多层目录；参数用 shlex 正确拆分；若脚本支持 --out/--json 且用户未指定，
    自动指向运行目录，确保生成文件可被交付。
    """
    import shlex
    import time
    from .artifact_store import skill_dir
    from .artifact_files import run_output_dir, list_run_files

    # 未指定 run_key 时自动生成隔离目录（每次调用独立，避免覆盖）
    if not run_key:
        run_key = f"run-{int(time.time()*1000)}"
        # 让调用方（SSE）能拿到本次 key：写进线程局部变量
        _set_last_run_key(run_key)

    d = skill_dir(skill_name)
    if not d.exists():
        return f"Skill '{skill_name}' 不存在"
    # 脚本名容错：LLM 常传 "scripts/build_daily_report.py" 或 "./scripts/x.py"
    bare = script.replace("\\", "/").split("/")[-1]
    scripts_dirs = [d / "scripts"] + [p / "scripts" for p in d.iterdir() if p.is_dir()]
    scripts_root = next((s for s in scripts_dirs if s.is_dir() and (s / bare).is_file()), None)
    if not scripts_root:
        return f"脚本不存在: {script}（已查 {[str(s) for s in scripts_dirs]}）"
    target = (scripts_root / bare).resolve()
    if not str(target).startswith(str(scripts_root.resolve())):
        return f"脚本路径非法: {script}"
    if target.suffix != ".py":
        return "仅支持执行 .py 脚本"

    out_dir = run_output_dir(run_key)
    try:
        tokens = shlex.split(args or "")
    except ValueError:
        tokens = (args or "").split()
    # 强制把 --out/--json 指向隔离目录：LLM 常自带绝对路径（如 /srv/data/artifacts/日报.docx），
    # 那样文件落在 outputs/ 之外，交付标记就检测不到。这里一律覆盖为用户可下载目录。
    def _force(flag, default_name):
        val = str(out_dir / default_name)
        if flag in tokens:
            i = tokens.index(flag)
            if i + 1 < len(tokens):
                tokens[i + 1] = val
            else:
                tokens.insert(i + 1, val)
        else:
            tokens.extend([flag, val])
    # 仅在目标脚本实际声明了 --out / --json 参数时才自动重定向到隔离交付目录，
    # 避免对不接受这两个参数的通用 Skill 脚本（如 PMO 状态机脚本）造成 argparse 报错。
    script_src = target.read_text(encoding="utf-8", errors="ignore")
    if '"--out"' in script_src or "'--out'" in script_src:
        _force("--out", f"{skill_name}_result.docx")
    if '"--json"' in script_src or "'--json'" in script_src:
        _force("--json", f"{skill_name}_data.json")

    env = {**os.environ}
    env.setdefault("QXB_CACHE_BACKEND", "mysql")
    for k in ("DSH_HOME", "AWS_MCP_CONFIG", "ANTHROPIC_BASE_URL"):
        if k in env:
            env[k] = env[k]
    try:
        proc = subprocess.run(
            ["python", str(target), *tokens], cwd=str(target.parent),
            capture_output=True, text=True, timeout=600, env=env,
        )
        out = (proc.stdout or "").strip()
        err = (proc.stderr or "").strip()
        text = (out or "(无输出)") + (f"\n[stderr] {err[:1500]}" if err else "")
    except subprocess.TimeoutExpired:
        return "脚本执行超时（600秒）"

    # 交付文件标记：SSE 层解析后发 file 事件，前端显示下载卡片
    files = list_run_files(run_key)
    delivered = [f for f in files if not f["name"].startswith(".")]
    if delivered:
        text += "\n" + "\n".join(
            f"[交付文件] {f['name']}|{f['download_url']}|{f['size']}" for f in delivered
        )
    return text


def _a2a_delegate(db, agent, agent_name: str, message: str) -> str:
    """委托其他 Agent（A2A 内部任务），自动继承当前 trace_id / parent_task_id / 实时事件流并透传交付文件。"""
    import uuid
    from . import a2a_service

    ctx = a2a_service.get_active_a2a_context()
    trace_id = ctx.get("trace_id") or a2a_service.new_trace_id()
    parent_task_id = ctx.get("parent_task_id") or ""
    on_event = ctx.get("on_event")
    model = ctx.get("model") or ""

    # 避免自委托死循环
    if agent and agent.name == agent_name:
        return f"[failed] 不能将任务委托给自己（{agent_name}），请直接处理或委托给其他成员 Agent。"

    task, created = a2a_service.get_or_create_task(
        db,
        idempotency_key=f"tool:{agent.id if agent else 'x'}:{agent_name}:{uuid.uuid4().hex[:10]}",
        direction="internal",
        agent_name=agent_name,
        trace_id=trace_id,
        parent_task_id=parent_task_id,
        message=message,
    )
    if created and task.state == "submitted":
        task = a2a_service.run_internal_task(db, task, on_event=on_event, model=model)
    out = f"[{task.state}] {task.result or task.error or ''}"
    if task.files:
        out += "\n" + "\n".join(
            f"[交付文件] {f['name']}|{f['download_url']}|{f.get('size', 0)}"
            for f in task.files
        )
    return out


def _list_agents(db, agent) -> str:
    """列出当前平台已发布的 Agent 与团队配置（供协调/主理 Agent 动态查询成员能力）。"""
    from ..models import Agent
    from . import agent_store

    rows = (
        db.query(Agent)
        .filter(Agent.status == "published")
        .order_by(Agent.name.asc(), Agent.version.desc())
        .all()
    )
    seen: set[str] = set()
    lines = ["【已发布 Agent 列表】"]
    for a in rows:
        if a.name in seen:
            continue
        seen.add(a.name)
        skills = ", ".join(a.skill_keys or []) or "无"
        lines.append(f"- {a.name}: {a.description or '无描述'}（Skills: {skills}）")
    teams = agent_store.list_teams()
    if teams:
        lines.append("\n【已组建团队】")
        for t in teams:
            members = ", ".join(t.get("members") or []) or "无"
            lines.append(f"- {t['name']}（主理: {t.get('leader', '')}，成员: {members}）: {t.get('description', '')}")
    return "\n".join(lines)


def _code_execute(
    db,
    agent,
    code: str,
    input_files: list[str] | None = None,
    timeout: int | None = None,
    run_key: str = "",
) -> str:
    """在独立隔离沙箱（code-sandbox）中实时执行 Python 代码，产物自动落 outputs/<run_key>/ 并生成下载卡片。"""
    import base64
    import secrets
    import time
    from . import sandbox_client
    from .artifact_files import list_run_files, outputs_root, run_output_dir
    from .audit_service import audit

    if not (code or "").strip():
        return "代码内容不能为空。"

    prev_run_key = get_last_run_key()
    if not run_key:
        run_key = f"sandbox-{int(time.time() * 1000)}-{secrets.token_hex(2)}"
    _set_last_run_key(run_key)

    # 安全解析 input_files：仅允许读取 outputs/ 下的合法产物文件（禁止目录穿越）
    staged_inputs: list[dict[str, str]] = []
    root_out = outputs_root().resolve()
    missing_inputs: list[str] = []
    for ref in (input_files or []):
        clean_ref = str(ref or "").strip().replace("\\", "/")
        if not clean_ref or ".." in clean_ref.split("/"):
            missing_inputs.append(f"{clean_ref}（非法路径）")
            continue
        candidate: Path | None = None
        if "/" in clean_ref:
            # 支持 "run_key/filename" 形式
            parts = [p for p in clean_ref.split("/") if p]
            if len(parts) == 2:
                p = (root_out / parts[0] / parts[1]).resolve()
                if str(p).startswith(str(root_out) + os.sep) and p.is_file():
                    candidate = p
        else:
            # 单文件名：优先从上一次 run_key 目录找，其次从当前 run_key 目录找
            for rk in (prev_run_key, run_key):
                if not rk:
                    continue
                p = (run_output_dir(rk) / clean_ref).resolve()
                if str(p).startswith(str(root_out) + os.sep) and p.is_file():
                    candidate = p
                    break
        if candidate is None:
            missing_inputs.append(clean_ref)
            continue
        raw = candidate.read_bytes()
        if len(raw) > 15 * 1024 * 1024:
            missing_inputs.append(f"{clean_ref}（超过 15MB 上限）")
            continue
        staged_inputs.append({
            "name": candidate.name,
            "content_b64": base64.b64encode(raw).decode("ascii"),
        })

    if missing_inputs:
        return f"输入文件准备失败，以下文件不存在或不可读：{', '.join(missing_inputs)}"

    res = sandbox_client.execute_python(
        code=code,
        input_files=staged_inputs,
        timeout=timeout,
    )

    # 产物拷出至隔离交付目录 outputs/<run_key>/
    out_dir = run_output_dir(run_key)
    saved_names: list[str] = []
    for item in (res.get("output_files") or []):
        fname = os.path.basename(str(item.get("name") or "")).strip()
        if not fname or fname.startswith(".") or fname in (".", ".."):
            continue
        try:
            raw = base64.b64decode(item.get("content_b64") or "", validate=True)
        except Exception:
            continue
        target = (out_dir / fname).resolve()
        if not str(target).startswith(str(out_dir.resolve()) + os.sep):
            continue
        target.write_bytes(raw)
        saved_names.append(fname)

    if db is not None:
        try:
            actor = getattr(agent, "name", None) or "orchestrator"
            audit(
                db,
                actor=str(actor),
                action="code_execute",
                resource=run_key,
                detail={
                    "ok": bool(res.get("ok")),
                    "exit_code": res.get("exit_code"),
                    "timed_out": bool(res.get("timed_out")),
                    "duration_ms": res.get("duration_ms"),
                    "input_count": len(staged_inputs),
                    "output_files": saved_names,
                },
            )
            db.commit()
        except Exception:
            pass

    exit_code = res.get("exit_code", -1)
    dur_ms = res.get("duration_ms", 0)
    stdout_txt = (res.get("stdout") or "").strip()
    stderr_txt = (res.get("stderr") or "").strip()

    lines = [f"[code_execute] exit_code={exit_code} duration={dur_ms}ms"]
    if stdout_txt:
        lines.append(stdout_txt)
    elif not stderr_txt:
        lines.append("(无标准输出)")
    if stderr_txt:
        lines.append(f"[stderr]\n{stderr_txt}")

    delivered = [f for f in list_run_files(run_key) if not f["name"].startswith(".")]
    if delivered:
        lines.append(
            "\n".join(
                f"[交付文件] {f['name']}|{f['download_url']}|{f['size']}"
                for f in delivered
            )
        )
    return "\n".join(lines)


def _get_current_time(db, agent, timezone: str = "Asia/Shanghai", offset_days: int = 0, offset_workdays: int = 0) -> str:
    from . import p0_tools_service
    return p0_tools_service.get_current_time(
        tz_name=timezone,
        offset_days=offset_days,
        offset_workdays=offset_workdays,
    )


def _file_list(db, agent, run_key: str = "", limit: int = 30) -> str:
    from . import p0_tools_service
    return p0_tools_service.file_list(run_key=run_key, limit=limit, last_run_key=get_last_run_key())


def _file_read(db, agent, path: str, offset: int = 0, max_chars: int = 12000) -> str:
    from . import p0_tools_service
    return p0_tools_service.file_read(
        path=path,
        offset=offset,
        max_chars=max_chars,
        last_run_key=get_last_run_key(),
    )


def _file_write(db, agent, filename: str, content: str, run_key: str = "", append: bool = False) -> str:
    from . import p0_tools_service
    return p0_tools_service.file_write(
        db,
        agent,
        filename=filename,
        content=content,
        run_key=run_key,
        append=append,
        set_last_run_key_cb=_set_last_run_key,
    )


def _web_fetch(db, agent, url: str, max_chars: int = 12000, timeout: int = 15) -> str:
    from . import p0_tools_service
    return p0_tools_service.web_fetch(url=url, max_chars=max_chars, timeout=timeout)


def _web_search(db, agent, query: str, max_results: int = 8) -> str:
    from . import p0_tools_service
    return p0_tools_service.web_search(query=query, max_results=max_results)


def _plan_manage(
    db,
    agent,
    action: str = "get",
    title: str = "",
    steps: list | None = None,
    step_id: str = "",
    status: str = "",
    note: str = "",
) -> str:
    from . import p1_tools_service
    sk = get_active_session_key() or (f"{getattr(agent, 'name', 'orchestrator')}:default" if agent else "orchestrator:default")
    return p1_tools_service.plan_manage(
        action=action,
        title=title,
        steps=steps,
        step_id=step_id,
        status=status,
        note=note,
        session_key=sk,
    )


def _ask_user(
    db,
    agent,
    question: str,
    options: list[str] | None = None,
    kind: str = "clarify",
    context: str = "",
    allow_custom: bool = True,
) -> str:
    from . import p1_tools_service
    return p1_tools_service.ask_user(
        question=question,
        options=options,
        kind=kind,
        context=context,
        allow_custom=allow_custom,
    )


def _a2a_delegate_parallel(db, agent, tasks: list[dict], max_workers: int = 4) -> str:
    from . import p1_tools_service
    return p1_tools_service.a2a_delegate_parallel(db, agent, tasks=tasks, max_workers=max_workers)


def _a2a_delegate_peer(db, agent, peer_name: str, message: str = "") -> str:
    from . import p1_tools_service
    return p1_tools_service.a2a_delegate_peer(db, agent, peer_name=peer_name, message=message)


def _schedule_task(
    db,
    agent,
    action: str = "list",
    name: str = "",
    prompt: str = "",
    cron: str = "",
    delay_seconds: int = 0,
    run_at: str = "",
    agent_name: str = "orchestrator",
    notify_channel: str = "",
    task_id: str = "",
    enabled: bool | None = None,
) -> str:
    from . import p2_tools_service
    return p2_tools_service.schedule_task(
        db,
        agent,
        action=action,
        name=name,
        prompt=prompt,
        cron=cron,
        delay_seconds=delay_seconds,
        run_at=run_at,
        agent_name=agent_name,
        notify_channel=notify_channel,
        task_id=task_id,
        enabled=enabled,
    )


def _send_notification(
    db,
    agent,
    action: str = "send",
    channel: str = "in_app",
    title: str = "",
    content: str = "",
    recipient: str = "",
) -> str:
    from . import p2_tools_service
    return p2_tools_service.send_notification(
        db,
        agent,
        action=action,
        channel=channel,
        title=title,
        content=content,
        recipient=recipient,
    )


def _sql_query(
    db,
    agent,
    action: str = "query",
    source: str = "demo_projects",
    sql: str = "",
    limit: int = 100,
    export_csv: str = "",
) -> str:
    from . import p2_tools_service
    return p2_tools_service.sql_query(
        db,
        agent,
        action=action,
        source=source,
        sql=sql,
        limit=limit,
        export_csv=export_csv,
        set_last_run_key_cb=_set_last_run_key,
    )


def _browser_action(db, agent, action: str = "inspect", url: str = "", max_items: int = 30, timeout: int = 15) -> str:
    from . import p2_tools_service
    return p2_tools_service.browser_action(action=action, url=url, max_items=max_items, timeout=timeout)


def _vision_ocr(
    db,
    agent,
    path: str,
    prompt: str = "请详细识别并提取这张图片中的所有文字、表格数据与关键视觉信息。",
) -> str:
    from . import p2_tools_service
    return p2_tools_service.vision_ocr(db, agent, path=path, prompt=prompt, last_run_key=get_last_run_key())


def _plugin_action(db, agent, plugin_key: str, action: str = "info") -> str:
    """查询插件能力/配置（行为驱动由 Runtime 自动执行，这里供 LLM 了解已装插件）。"""
    from ..models import Plugin

    row = db.query(Plugin).filter(Plugin.key == plugin_key).first()
    if not row:
        return f"插件不存在: {plugin_key}"
    if action == "info":
        return f"{row.name}: {row.description} · 扩展点 {row.extension_point} · 行为 {row.config or {}}"
    return f"未知操作: {action}"


_BUILTINS_REGISTERED = False


def init_builtin_tools() -> None:
    """注册内置工具（幂等）。

    注意：不能用 `if TOOLS: return` 判断——启动时 MCP 工具已注册进 TOOLS，
    那样会导致内置工具（skill_script 等）永远注册不上。用独立标志位。
    """
    global _BUILTINS_REGISTERED
    if _BUILTINS_REGISTERED:
        return
    _BUILTINS_REGISTERED = True
    register_tool(
        "knowledge_search", "检索知识库，返回与查询相关的文档片段",
        {"type": "object", "properties": {
            "query": {"type": "string", "description": "检索查询"},
            "top_k": {"type": "integer", "description": "返回条数", "default": 5}},
         "required": ["query"]},
        _knowledge_search,
    )
    register_tool(
        "skill_script",
        "执行某个 Skill 包 scripts/ 目录下的 Python 脚本，可生成docx/xlsx/pdf等文件并交付给用户下载。"
        "用户要求生成报告/文档/表格时必须用此工具执行对应 Skill 的脚本；"
        "脚本会自动把产物保存到隔离目录，返回值含[交付文件]标记，前端会显示可点击下载卡片。",
        {"type": "object", "properties": {
            "skill_name": {"type": "string", "description": "Skill 名称"},
            "script": {"type": "string", "description": "脚本文件名（含 .py）"},
            "args": {"type": "string", "description": "命令行参数字符串，如 --date 20261104；输出路径会自动指定，无需手写"}},
         "required": ["skill_name", "script"]},
        _skill_script,
    )
    register_tool(
        "a2a_delegate", "把子任务委托给另一个 Agent 并拿回结果",
        {"type": "object", "properties": {
            "agent_name": {"type": "string", "description": "目标 Agent 名称"},
            "message": {"type": "string", "description": "任务内容"}},
         "required": ["agent_name", "message"]},
        _a2a_delegate,
    )
    register_tool(
        "list_agents", "查询当前平台所有已发布的 Agent 及团队成员能力清单（只读）",
        {"type": "object", "properties": {}},
        _list_agents,
    )
    register_tool(
        "code_execute",
        "在完全隔离的 Python 沙箱中实时执行一段脚本，用于精确数学计算、数据分析、Excel/Word/PDF 处理或绘制图表。"
        "输入文件位于环境变量 SANDBOX_IN_DIR 目录；需交付给用户下载的文件直接保存到当前工作目录（如 '报告.docx'）"
        "或 SANDBOX_OUT_DIR 目录即可（不要写 /etc 等系统目录），执行完成后会自动返回 [交付文件] 标记并在前端显示可点击下载卡片。",
        {"type": "object", "properties": {
            "code": {"type": "string", "description": "完整可运行的 Python 3 代码（已预装 numpy/pandas/openpyxl/python-docx/pypdf/matplotlib/pillow/tabulate/scipy）"},
            "input_files": {
                "type": "array",
                "items": {"type": "string"},
                "description": "可选：需拷入沙箱 SANDBOX_IN_DIR 的已有产物文件名列表（支持单文件名或 run_key/filename）",
            },
            "timeout": {"type": "integer", "description": "可选：超时秒数（默认 30，最大 120）", "default": 30}},
         "required": ["code"]},
        _code_execute,
    )
    register_tool(
        "get_current_time",
        "获取当前精确日期、时间、星期、本周/本月起止范围及工作日推算（做日报/周报/月报或排期前先调用此工具确认日期）",
        {"type": "object", "properties": {
            "timezone": {"type": "string", "description": "时区名称，默认 Asia/Shanghai", "default": "Asia/Shanghai"},
            "offset_days": {"type": "integer", "description": "可选：自然日偏移（如 -1 表示昨天，+7 表示 7 天后）", "default": 0},
            "offset_workdays": {"type": "integer", "description": "可选：工作日偏移（跳过周六日，如 -1 表示上个工作日）", "default": 0}},
         },
        _get_current_time,
    )
    register_tool(
        "file_list",
        "列出当前会话或 outputs/ 目录下可访问的产物文件列表（只读）",
        {"type": "object", "properties": {
            "run_key": {"type": "string", "description": "可选：指定某个 run_key 目录；留空则按时间倒序列出最近文件"},
            "limit": {"type": "integer", "description": "最多返回条数，默认 30", "default": 30}},
         },
        _file_list,
    )
    register_tool(
        "file_read",
        "读取并解析 outputs/ 下的产物文件（支持 docx/xlsx/pdf/csv/json/md/txt），支持 offset 分页精读",
        {"type": "object", "properties": {
            "path": {"type": "string", "description": "文件路径（如 run_key/filename 或单文件名）"},
            "offset": {"type": "integer", "description": "可选：字符起始偏移，默认 0", "default": 0},
            "max_chars": {"type": "integer", "description": "可选：单次最大读取字符数，默认 12000", "default": 12000}},
         "required": ["path"]},
        _file_read,
    )
    register_tool(
        "file_write",
        "直接写出文本或结构化文件（md/txt/json/csv/html/yaml/sql/py）到交付目录并自动生成可点击下载卡片；如需生成 docx/xlsx/pdf/png 请使用 code_execute",
        {"type": "object", "properties": {
            "filename": {"type": "string", "description": "单段文件名，如 汇报总结.md 或 data.csv"},
            "content": {"type": "string", "description": "完整文本内容（UTF-8）"},
            "run_key": {"type": "string", "description": "可选：指定写入的 run_key 目录，留空自动新建隔离目录"},
            "append": {"type": "boolean", "description": "可选：是否追加写入，默认 false", "default": False}},
         "required": ["filename", "content"]},
        _file_write,
    )
    register_tool(
        "web_fetch",
        "抓取指定公网 HTTP/HTTPS 网页或接口并清洗为干净文本/Markdown（内置严格 SSRF 防护，禁止访问内网地址）",
        {"type": "object", "properties": {
            "url": {"type": "string", "description": "公网 http:// 或 https:// 链接"},
            "max_chars": {"type": "integer", "description": "最大返回字符数，默认 12000", "default": 12000},
            "timeout": {"type": "integer", "description": "超时秒数，默认 15", "default": 15}},
         "required": ["url"]},
        _web_fetch,
    )
    register_tool(
        "web_search",
        "联网搜索最新互联网信息并返回标题、链接与摘要（优先使用 DSH 联网插件，无插件时自动走内置兜底搜索）",
        {"type": "object", "properties": {
            "query": {"type": "string", "description": "搜索关键词或问题"},
            "max_results": {"type": "integer", "description": "最多返回结果条数（默认 8）", "default": 8}},
         "required": ["query"]},
        _web_search,
    )
    register_tool(
        "plan_manage",
        "维护当前会话的结构化任务规划与进度板（适合 3 步以上复杂长任务，防止丢步并在前端实时展示进度条）",
        {"type": "object", "properties": {
            "action": {"type": "string", "enum": ["set", "update", "get", "clear"], "description": "操作类型：set 创建/重置完整计划，update 更新单步状态，get 查看进度，clear 清空", "default": "get"},
            "title": {"type": "string", "description": "可选：计划标题"},
            "steps": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {
                        "id": {"type": "string"},
                        "title": {"type": "string"},
                        "status": {"type": "string", "enum": ["pending", "in_progress", "done", "failed", "skipped"]},
                        "note": {"type": "string"},
                    },
                    "required": ["title"],
                },
                "description": "action='set' 时的有序步骤列表",
            },
            "step_id": {"type": "string", "description": "action='update' 时要更新的步骤 id 或标题"},
            "status": {"type": "string", "enum": ["pending", "in_progress", "done", "failed", "skipped"], "description": "action='update' 时的新状态"},
            "note": {"type": "string", "description": "可选：步骤备注或产出摘要"}},
         "required": ["action"]},
        _plan_manage,
    )
    register_tool(
        "ask_user",
        "当关键参数缺失、需求存在歧义或即将执行高风险业务动作需要人工审批时调用。调用后会在前端输入框上方弹出交互卡片并静默等待用户选择，用户确认后会把选择结果直接作为本工具的返回值交给你，供你在同一轮内继续执行后续工具与任务。",
        {"type": "object", "properties": {
            "question": {"type": "string", "description": "需要向用户追问或请用户审批的问题"},
            "options": {"type": "array", "items": {"type": "string"}, "description": "可选：提供给用户一键点击的候选选项（最多 8 个）"},
            "kind": {"type": "string", "enum": ["clarify", "approval"], "description": "clarify=信息追问，approval=高危操作审批", "default": "clarify"},
            "context": {"type": "string", "description": "可选：补充背景或影响评估说明"},
            "allow_custom": {"type": "boolean", "description": "是否允许用户在输入框自由回复，默认 true", "default": True}},
         "required": ["question"]},
        _ask_user,
    )
    register_tool(
        "a2a_delegate_parallel",
        "将多个相互独立的子任务并行扇出委托给多个子 Agent 同时执行并汇总结果（大幅降低团队多角色协作耗时，自动透传交付文件）",
        {"type": "object", "properties": {
            "tasks": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {
                        "agent_name": {"type": "string", "description": "目标已发布 Agent 名称"},
                        "message": {"type": "string", "description": "派发给该 Agent 的具体任务指令"},
                    },
                    "required": ["agent_name", "message"],
                },
                "description": "并行执行的子任务数组（1~8 项）",
            },
            "max_workers": {"type": "integer", "description": "最大并发数（默认 4，上限 5）", "default": 4}},
         "required": ["tasks"]},
        _a2a_delegate_parallel,
    )
    register_tool(
        "a2a_delegate_peer",
        "按白名单调用平台已登记且启用的外部 A2A Peer Agent（传 peer_name='list' 可查看可用外部 Peer 清单）",
        {"type": "object", "properties": {
            "peer_name": {"type": "string", "description": "外部 Peer 名称或 ID；传 'list' 查看已启用的外部 Peer"},
            "message": {"type": "string", "description": "发送给外部 Peer 的任务内容"}},
         "required": ["peer_name"]},
        _a2a_delegate_peer,
    )
    register_tool(
        "schedule_task",
        "管理定时与周期自动任务（支持标准 5 段 cron 如 '0 17 * * 5' 或一次性 delay_seconds 延迟触发），到期后自动后台唤醒指定 Agent 执行并可选推送通知",
        {"type": "object", "properties": {
            "action": {"type": "string", "enum": ["list", "create", "toggle", "run_now", "delete"], "default": "list"},
            "name": {"type": "string", "description": "任务名称（create 必填）"},
            "prompt": {"type": "string", "description": "到期时发给 Agent 的任务指令（create 必填）"},
            "cron": {"type": "string", "description": "可选：5 段 cron 表达式，如 '0 17 * * 5' 表示每周五 17:00"},
            "delay_seconds": {"type": "integer", "description": "可选：一次性延迟执行秒数（与 cron 二选一）"},
            "run_at": {"type": "string", "description": "可选：一次性触发的 ISO 时间"},
            "agent_name": {"type": "string", "description": "目标执行 Agent，默认 orchestrator", "default": "orchestrator"},
            "notify_channel": {"type": "string", "description": "可选：执行完成后自动推送的通知渠道名（如 in_app）"},
            "task_id": {"type": "string", "description": "toggle / run_now / delete 时的任务 ID"},
            "enabled": {"type": "boolean", "description": "toggle 时可选显式指定启用/停用"}},
         "required": ["action"]},
        _schedule_task,
    )
    register_tool(
        "send_notification",
        "向白名单通知渠道发送消息（支持站内通知 in_app、企微/钉钉/飞书 Webhook、SMTP 邮件），出站内容自动执行手机号/身份证/密钥隐私脱敏",
        {"type": "object", "properties": {
            "action": {"type": "string", "enum": ["list_channels", "send"], "default": "send"},
            "channel": {"type": "string", "description": "通知渠道名，默认 in_app（可先用 list_channels 查看）", "default": "in_app"},
            "title": {"type": "string", "description": "通知标题"},
            "content": {"type": "string", "description": "通知正文内容（支持 Markdown）"},
            "recipient": {"type": "string", "description": "可选：收件人/邮箱"}},
         "required": ["action"]},
        _send_notification,
    )
    register_tool(
        "sql_query",
        "受控只读查询关系型业务数据库（支持 list_sources 查数据源、schema 查表结构、query 执行只读 SELECT 并返回 Markdown 表格，可选 export_csv 导出供 code_execute 画图）；严格拦截一切写操作",
        {"type": "object", "properties": {
            "action": {"type": "string", "enum": ["list_sources", "schema", "query"], "default": "query"},
            "source": {"type": "string", "description": "数据源名称，默认 demo_projects（建筑项目台账只读演示库）", "default": "demo_projects"},
            "sql": {"type": "string", "description": "action='query' 时的只读 SELECT SQL 语句"},
            "limit": {"type": "integer", "description": "最多返回行数（默认 100，最大 200）", "default": 100},
            "export_csv": {"type": "string", "description": "可选：将查询结果同时导出为 CSV 交付文件名（如 result.csv）"}},
         "required": ["action"]},
        _sql_query,
    )
    register_tool(
        "browser_action",
        "在 SSRF 防护下对公网网页执行结构化 DOM 提取（支持 inspect 综合概览、extract_links 提取链接、extract_tables 提取表格、extract_forms 提取表单结构）",
        {"type": "object", "properties": {
            "action": {"type": "string", "enum": ["inspect", "extract_links", "extract_tables", "extract_forms"], "default": "inspect"},
            "url": {"type": "string", "description": "公网 http:// 或 https:// 网址"},
            "max_items": {"type": "integer", "description": "最多返回条目数，默认 30", "default": 30},
            "timeout": {"type": "integer", "description": "超时秒数，默认 15", "default": 15}},
         "required": ["action", "url"]},
        _browser_action,
    )
    register_tool(
        "vision_ocr",
        "读取用户上传或生成的图片（png/jpg/webp 等）并调用视觉多模态模型识别其中的文字、表格、图表与画面内容",
        {"type": "object", "properties": {
            "path": {"type": "string", "description": "图片路径（如 upload-xxx/图.png 或单文件名）"},
            "prompt": {"type": "string", "description": "可选：指定要从图片中识别或提取的问题", "default": "请详细识别并提取这张图片中的所有文字、表格数据与关键视觉信息。"}},
         "required": ["path"]},
        _vision_ocr,
    )
    register_tool(
        "plugin_action", "查询已安装插件的能力与配置",
        {"type": "object", "properties": {
            "plugin_key": {"type": "string", "description": "插件 key"},
            "action": {"type": "string", "description": "操作，默认 info", "default": "info"}},
         "required": ["plugin_key"]},
        _plugin_action,
    )
