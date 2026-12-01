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
    try:
        from . import plugin_runtime_client
        from .run_service import _has_cordis_bundle, agent_scope_of, resolve_agent_mounted_plugins

        mounted = [m for m in resolve_agent_mounted_plugins(db, agent) if _has_cordis_bundle(m["key"])]
        if not mounted:
            return empty
        resolved = plugin_runtime_client.resolve_agent(agent_scope_of(agent), mounted)
        return {
            "tools": resolved.get("tools") or [],
            "restricted_tools": resolved.get("restricted_tools") or [],
            "mounted": mounted,
        }
    except Exception:
        return empty


def list_tools_for_agent(db: Session | None = None, agent=None) -> list[dict]:
    """返回指定 Agent 可见的工具列表（过滤 ctx.tools.restrict 并追加 ctx.tools.register 工具）。"""
    base = list_tools()
    if agent is None:
        return base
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
        if any(pt.get("name") == name for pt in (caps.get("tools") or [])):
            try:
                from . import plugin_runtime_client
                from .run_service import agent_scope_of

                res = plugin_runtime_client.execute_tool(
                    agent_scope_of(agent),
                    caps["mounted"],
                    name,
                    args=args or {},
                    context={
                        "agent_id": getattr(agent, "id", ""),
                        "agent_name": getattr(agent, "name", ""),
                    },
                )
                if res.get("ok"):
                    return str(res.get("result", ""))
                return f"插件工具 {name} 执行失败: {res.get('error', 'unknown error')}"
            except Exception as exc:
                return f"插件工具 {name} 执行失败: {type(exc).__name__}: {exc}"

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
        "plugin_action", "查询已安装插件的能力与配置",
        {"type": "object", "properties": {
            "plugin_key": {"type": "string", "description": "插件 key"},
            "action": {"type": "string", "description": "操作，默认 info", "default": "info"}},
         "required": ["plugin_key"]},
        _plugin_action,
    )
