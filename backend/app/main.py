"""FastAPI 入口：启动时建表、注册内置插件、建 Qdrant collection。"""
from __future__ import annotations

from contextlib import asynccontextmanager

from fastapi import FastAPI

from .config import get_settings
from .db import get_session_factory, init_db
from .models import Plugin, Agent
from .plugins.builtin import ContextCompressorPlugin, IntentPlugin, LongTermMemoryPlugin, ShortTermMemoryPlugin, ZoneDCompressorPlugin
from .services import rag_service, skill_designer_service, plugin_service, plugin_designer_service, agent_store, ltm_neo4j_store
from .routers.api import router as api_router
from .routers.api_full import router as full_router
from .routers.ltm_api import router as ltm_router
from .version import VERSION


def _rebuild_skills_from_disk(session) -> None:
    """从 skills 目录重建 Skill 索引（DB 丢失/目录新增时自动恢复）。"""
    from .models import Skill, new_id
    from .services.artifact_store import scan_skill_dirs
    from .services.skill_catalog import make_summary, skill_category

    for info in scan_skill_dirs():
        name = info["name"]
        s = session.query(Skill).filter(Skill.name == name).first()
        if s is None:
            s = Skill(id=new_id("skill"), name=name, source="local_dir")
            session.add(s)
        s.description = info.get("description") or s.description
        s.instructions = info.get("instructions") or s.instructions
        s.artifact_path = f"skills/{name}"
        s.artifact_sha256 = info.get("sha256", "")
        s.files = info.get("files", [])
        s.status = "published"
        s.category = skill_category(name, s.description, s.instructions)
        s.summary = make_summary(s.description, s.instructions)


@asynccontextmanager
async def lifespan(app: FastAPI):
    init_db()
    # 注册内置插件（幂等）并清理已下线的旧插件（chunking_fixed / memory_simple / memory_semantic）
    session = get_session_factory()()
    try:
        session.query(Plugin).filter(
            Plugin.key.in_(["chunking_fixed", "memory_simple", "memory_semantic"])
        ).delete(synchronize_session=False)
        for p in (ShortTermMemoryPlugin(), LongTermMemoryPlugin(), IntentPlugin(), ContextCompressorPlugin(), ZoneDCompressorPlugin()):
            exists = session.query(Plugin).filter(Plugin.key == p.key).first()
            if not exists:
                session.add(
                    Plugin(
                        id=f"plugin_{p.key}",
                        key=p.key,
                        name=getattr(p, "display_name", "") or p.key,
                        extension_point=p.extension_point,
                        slot_semantics=p.slot_semantics,
                        config=dict(getattr(p, "default_config", {}) or {}),
                        config_schema=p.config_schema,
                        builtin=True,
                        source="builtin",
                    )
                )
        # 预置内置合规审核与隐私脱敏插件（配置驱动 content_filter，支持四阶段钩子）
        if not session.query(Plugin).filter(Plugin.key == "pii_guard").first():
            session.add(
                Plugin(
                    id="plugin_pii_guard",
                    key="pii_guard",
                    name="合规审核与隐私脱敏",
                    description=plugin_service.BUILTIN_DESCRIPTIONS["pii_guard"],
                    mechanism=plugin_service.BUILTIN_MECHANISMS["pii_guard"],
                    extension_point="WorkflowNode",
                    slot_semantics="pipeline",
                    config={
                        "behavior": "content_filter",
                        "hooks": ["before_llm", "before_tool", "after_tool", "after_llm"],
                        "block_keywords": [],
                        "block_tools": [],
                        "redact_patterns": [
                            {"pattern": r"1[3-9]\d{9}", "replace": "[手机号已脱敏]"},
                            {"pattern": r"\b\d{17}[\dXx]\b", "replace": "[身份证号已脱敏]"},
                        ],
                        "block_message": "内容或操作触发安全合规策略，已拦截",
                    },
                    config_schema={
                        "hooks": {"type": "list", "default": ["before_llm", "before_tool", "after_tool", "after_llm"]},
                        "block_keywords": {"type": "list", "default": []},
                        "block_tools": {"type": "list", "default": []},
                        "redact_patterns": {"type": "list", "default": []},
                    },
                    builtin=True,
                    enabled=True,
                    source="builtin",
                )
            )
        session.commit()
    finally:
        session.close()
    # 注册内置 Skill 设计子 Agent（创作模式一，供主 Agent 经 A2A 调用）
    session = get_session_factory()()
    try:
        plugin_service.ensure_descriptions(session)  # 回填内置插件功能简介
        plugin_service.sync_all_plugins_to_disk(session)  # DB 中已有插件写回目录（迁移）
        plugin_service.rebuild_index_from_disk(session)   # 目录中有、DB 没有的插件补建索引
        plugin_service.refresh_all_runtime_metadata(session)  # 探测插件注册的 Cordis 钩子与工具能力
        _rebuild_skills_from_disk(session)
        agent_store.rebuild_agents_from_disk(session)
        # MCP 文件优先：先从 mcp/ 目录重建 DB 索引，再恢复工具注册
        from .services import local_tool_service, mcp_service
        mcp_service.rebuild_index_from_disk(session)
        mcp_service.register_all_enabled(session)
        local_tool_service.ensure_seed_local_tools()
        # 内置设计 Agent 必须在磁盘重建之后 ensure（否则旧 agent.json 会覆盖 prompt 迁移）
        skill_designer_service.ensure_designer(session)
        plugin_designer_service.ensure_designer(session)
        # 迁移存量 Agent 中已下线的旧记忆插件引用 -> memory_short_term，并回写目录
        legacy_mem_keys = {"memory_simple", "memory_semantic"}
        for _a in session.query(Agent).all():
            pk = _a.plugin_keys
            if isinstance(pk, dict) and any(v in legacy_mem_keys for v in pk.values()):
                _a.plugin_keys = {s: ("memory_short_term" if v in legacy_mem_keys else v) for s, v in pk.items()}
            elif isinstance(pk, list) and any(v in legacy_mem_keys for v in pk):
                _a.plugin_keys = ["memory_short_term" if v in legacy_mem_keys else v for v in pk]
            agent_store.save_agent_dir(_a)
        session.commit()
        # 记录三向同步初始基线快照（后续运行时实时检测磁盘与数据库双向变化）
        from .services import asset_sync
        asset_sync.init_all_baselines(session)
        # 从 DB 重建向量索引（维度变更/服务重启后；DB 文档是真相源）
        try:
            rag_service.ensure_collection()
            n = rag_service.reindex_all_documents(session)
            if n:
                print(f"[startup] reindexed {n} vectors from documents")
        except Exception as exc:
            # 模型服务不可用时降级：不阻断启动
            print(f"[startup] vector reindex skipped: {exc}")
        # 初始化 Neo4j 长期记忆本体图谱约束与索引（不阻断启动）
        try:
            if ltm_neo4j_store.is_available():
                res = ltm_neo4j_store.ensure_schema_and_indexes()
                print(f"[startup] neo4j LTM schema & indexes ready (dim={res.get('embedding_dim')})")
            else:
                print("[startup] neo4j LTM not yet available, skipped init")
        except Exception as exc:
            print(f"[startup] neo4j LTM init skipped: {exc}")
        # 启动 P2 定时任务后台守护调度线程
        try:
            from .services import p2_tools_service
            p2_tools_service.start_scheduler_daemon()
        except Exception as exc:
            print(f"[startup] scheduler daemon skipped: {exc}")
    finally:
        session.close()
    yield


app = FastAPI(title="Agent Work System", version=VERSION, lifespan=lifespan)


@app.middleware("http")
async def block_sandbox_ingress(request, call_next):
    """安全防线：拒绝来自 code-sandbox 容器的主动入站请求，确保仅允许 api → code-sandbox 单向调用。"""
    from fastapi.responses import JSONResponse
    from .services import sandbox_client

    client_host = request.client.host if request.client else ""
    if client_host and client_host in sandbox_client.get_sandbox_ips():
        return JSONResponse(status_code=403, content={"detail": "Forbidden: sandbox ingress blocked"})
    return await call_next(request)


# 先注册 full_router：其静态路由（如 /skills/categories）需优先于 api.py 的 /skills/{name}
app.include_router(ltm_router)
app.include_router(full_router)
app.include_router(api_router)


@app.get("/console")
def console():
    """Web 控制台（静态 SPA）。"""
    from pathlib import Path
    html = Path(__file__).resolve().parent.parent / "web" / "index.html"
    from fastapi.responses import HTMLResponse
    return HTMLResponse(html.read_text(encoding="utf-8"))


@app.get("/static/ontology3d.js")
def ontology3d_js():
    """3D 本体记忆图谱可视化脚本。"""
    from pathlib import Path
    from fastapi.responses import Response
    js = Path(__file__).resolve().parent.parent / "web" / "ontology3d.js"
    return Response(
        content=js.read_text(encoding="utf-8"),
        media_type="application/javascript; charset=utf-8",
        headers={"Cache-Control": "no-cache"},
    )


@app.get("/health")
def health():
    from .services import sandbox_client

    s = get_settings()
    sb = sandbox_client.health(timeout=1.0) if s.sandbox_enabled else {"ok": False, "reason": "disabled"}
    return {
        "status": "ok",
        "version": VERSION,
        "llm": "anthropic-compat" if s.anthropic_auth_token else "mock",
        "embedding": s.embedding_provider,
        "rerank": s.rerank_provider,
        "sandbox": "ok" if sb.get("ok") else sb.get("reason", "unavailable"),
    }
