"""插件管理服务：对齐 DSH 插件思想。

- 市场内置插件：平台预置，可停用/启用，不可卸载
- GitHub / 本地目录安装：按 bundle 清单（package.json + manifest）安装
- 用户自建插件：可修改配置与元信息
- 所有非内置插件可自由卸载
"""
from __future__ import annotations

import json
import re
from pathlib import Path

from sqlalchemy.orm import Session

from ..models import Plugin, new_id
from .audit_service import audit

# 内置插件的功能简介（对齐 DSH meta.description）
BUILTIN_DESCRIPTIONS = {
    "memory_short_term": "全量短期记忆插件：100%无损持久化当前会话历史轮次，维护「页码/章节」两级主题索引目录并自动防旧方案污染，支持按主题或混合检索无损召回原文。",
    "memory_long_term": "跨会话长期记忆插件（Neo4j本体图谱）：构建用户画像/行业领域/公司业务三大 Ontology 与挂载式经验记忆卡，支持 LLM 语义选实体多跳安全模板召回、本体受控自我生长与 3D 图谱实时可视化。",
    "intent_keyword": "关键词意图路由插件：识别闲聊/检索/总结/任务执行等意图，闲聊自动跳过无效 RAG，检索自动扩大召回并注入策略指引。",
    "compress_truncate": "相关性上下文压缩插件：对 RAG 召回片段去重，按查询关键词优先抽取高相关句子并按总字符预算精准压缩。",
    "compress_zone_d": "Zone D 动态防爆压缩插件：未超限零损耗直通；当轮用户输入/RAG/工具返回超限时先旁路无损暂存内存，再按 JSON/日志/长文档/代码分模态提炼结构骨架，支持 read_zone_d_buffer 游标切片精读与 ReAct 步间衰减。",
    "pii_guard": "合规审核与隐私脱敏插件：在四阶段钩子中自动对手机号、身份证号等敏感信息脱敏，并支持配置敏感词与危险工具拦截。",
}

# 运行机制：插件通过 Cordis 钩子与扩展能力接入 Runtime
BUILTIN_MECHANISMS = {
    "memory_short_term": (
        "三区滑动窗口与全量索引闭环：对话前（agent/pre-step & systemPrompt.section）注入 Zone B 紧凑主题索引目录并按水位裁剪 Zone C 热窗口（超长轮自动折叠）；"
        "推理中通过 ctx.tools.register 暴露 recall_short_term_memory 工具按 topic_id/turn_range 或会话内混合检索无损召回原文，出库自动附带废弃警告封条与局部修订补丁，且召回正文阅后即焚不回写热历史；"
        "对话后（agent/after-llm）无损追加原文轮次、运行否定词实时轻钩子消除时间差盲区，并在达高水位时触发 7 算子主题切分与回跳合并。"
    ),
    "memory_long_term": (
        "纯 Neo4j 5.x 图谱+原生 HNSW 向量一体化闭环：对话前（agent/pre-step & systemPrompt.section）注入 Zone B 常驻 HARD 红线与轻量本体导航目录；"
        "推理中暴露 recall_ontology_memory / remember_memory / forget_memory 工具，由主 LLM 语义分析消解指代后选实体填入 4 套预编译安全 Cypher 模板（1~2 跳邻居与交集经验卡 / <=3 跳双起点最短路径桥接 / <=4 跳行业规则垂直溯源 / 经验卡向量情境检索），结果路径化渲染进 Zone D 阅后即焚；"
        "支持 5 条硬门禁本体自生长蓄水池与侧边栏 3D 本体图谱实时同步演进。"
    ),
    "intent_keyword": (
        "自动注册 Cordis 钩子 rag/before（并在 DSH 桌面端兼容回退至 agent/pre-step）："
        "识别闲聊（chitchat）时自动跳过冗余 RAG，识别知识检索（search_knowledge）时扩容召回条数并注入策略指引。"
    ),
    "compress_truncate": (
        "自动注册 Cordis 钩子 rag/after（并在 DSH 桌面端兼容回退至 agent/pre-step）："
        "对 RAG 命中片段去重，按提问关键词做句级相关性打分并在总字符预算内精准裁剪，大幅降低上下文 token 消耗。"
    ),
    "compress_zone_d": (
        "自动注册 Cordis 钩子 agent/pre-step、tools/post-execute、agent/after-llm、systemPrompt.section 与工具 read_zone_d_buffer："
        "不超限 100% 原样直通；超限时将 100% 原文旁路暂存并分配 D_USER_0/D_TOOL_k 句柄，按 JSON/日志/长文档/代码四模态零延迟提炼骨架入 Zone D，"
        "推理中按游标局部精读并配合 ReAct 步间近清远淡衰减，本轮结束阅后即焚清理暂存。"
    ),
    "pii_guard": (
        "自动注册 tools/guard、agent/pre-step、tools/post-execute 与 agent/after-llm 全链路钩子："
        "自动按正则对工具输出与最终回答脱敏，并支持配置 block_keywords（敏感词拦截）与 block_tools（禁止调用的工具名）。"
    ),
}


def behavior_guide() -> dict:
    """配置驱动插件的 behavior 说明（用户设计插件时的参考）。"""
    return {
        "http_webhook": "HTTP POST 调用外部微服务（配置 url / hooks 支持 before_rag/after_rag/before_llm/before_tool/after_tool/after_llm），在指定阶段改写上下文、参数/结果或拦截。",
        "content_filter": "配置型合规审核与脱敏（配置 hooks / block_keywords / block_tools / redact_patterns / block_message），支持全阶段生命周期钩子。",
        "intent_keywords": "注册 rag/before 钩子扫描用户输入关键词，命中闲聊跳过 RAG、命中检索扩大召回。",
        "memory_short_term": "注册 agent/pre-step、agent/after-llm、systemPrompt.section 与 recall_short_term_memory 工具，实现全量无损短期记忆与防旧方案污染主题索引。",
        "memory_echo": "注册 agent/pre-step 与 agent/after-llm，把记忆召回注入系统指令并在回答后写入记忆。",
        "compress_truncate": "注册 rag/after 钩子按 max_chars 与相关性截断 RAG 检索片段，减少 token 消耗。",
        "compress_zone_d": "注册 agent/pre-step、tools/post-execute、agent/after-llm 与 read_zone_d_buffer 工具，实现 Zone D 旁路暂存、分模态骨架压缩与游标精读。",
        "inject_system": "调用 ctx.systemPrompt.section 把 config.prompt 注入系统指令，直接改变 LLM 角色/风格/约束。",
        "passthrough": "仅注册基础元数据，不改变运行时上下文（默认空行为）。",
    }


def manifest_of(p: Plugin) -> dict:
    """把 DB 插件行转成 plugin.json 清单（文件真相源）。"""
    return {
        "key": p.key, "name": p.name, "description": p.description,
        "mechanism": p.mechanism, "extension_point": p.extension_point,
        "slot_semantics": p.slot_semantics, "version": p.version_str,
        "author": p.author, "source": p.source, "source_url": p.source_url,
        "config": p.config or {}, "config_schema": p.config_schema or {},
        "builtin": bool(p.builtin), "enabled": bool(p.enabled),
    }


def _is_native_third_party_bundle(d) -> bool:
    pkg_file = d / "package.json"
    if pkg_file.is_file():
        try:
            pkg = json.loads(pkg_file.read_text(encoding="utf-8"))
            pkg_name = str(pkg.get("name") or "")
            if pkg_name and not pkg_name.startswith("@local/aws-"):
                return True
        except Exception:
            pass
    return (
        (d / "lib").is_dir()
        or (d / "dist").is_dir()
        or (d / "src").is_dir()
        or (d / "client.js").is_file()
    )


def _invalidate_runtime_and_models(*, force: bool = False, target_key: str = "") -> None:
    try:
        from . import plugin_runtime_client

        plugin_runtime_client.reload(force=force, target_key=target_key)
    except Exception:
        pass
    try:
        from . import model_gateway

        model_gateway.invalidate_models_cache()
    except Exception:
        pass


def sync_plugin_to_disk(db: Session, p: Plugin) -> str:
    """把插件写回 plugins/<key>/（同时维护 plugin.json 与标准 DSH Bundle 文件集）。

    非破坏性保护：若为第三方原生 DSH Bundle（非 @local/aws-* 包、含 lib/dist/src/client.js，
    或非本平台自动生成的自定义 index.js），仅更新 plugin.json 元数据，保留所有原始源码与配置。
    """
    from .artifact_store import plugin_dir, store_plugin_dir
    from . import dsh_bundle

    d = plugin_dir(p.key)
    idx_file = d / "index.js"
    preserve_custom = _is_native_third_party_bundle(d) or (
        idx_file.exists()
        and dsh_bundle.AUTO_GEN_MARKER not in idx_file.read_text(encoding="utf-8", errors="replace")
    )
    extra = None if preserve_custom else dsh_bundle.render_bundle_files(p)
    info = store_plugin_dir(p.key, manifest_of(p), extra_files=extra)
    p.install_path = f"plugins/{p.key}"
    return info["path"]


def sync_all_plugins_to_disk(db: Session) -> None:
    """把 DB 中所有插件同步到目录（用于迁移已有数据）。"""
    for p in db.query(Plugin).all():
        sync_plugin_to_disk(db, p)
    db.commit()


def rebuild_index_from_disk(db: Session) -> int:
    """从 plugins 目录重建 DB 索引（DB 丢失时自动恢复）。

    目录里有、DB 没有 → 插入；两边都有 → 以文件为准更新元数据。
    """
    from .artifact_store import scan_plugin_dirs

    scanned = scan_plugin_dirs()
    created = 0
    for mf in scanned:
        key = mf.get("key")
        if not key:
            continue
        p = db.query(Plugin).filter(Plugin.key == key).first()
        if p is None:
            p = Plugin(id=new_id("plugin"), key=key)
            db.add(p)
            created += 1
        p.name = mf.get("name") or key
        p.description = mf.get("description") or ""
        p.mechanism = mf.get("mechanism") or ""
        p.extension_point = mf.get("extension_point") or "WorkflowNode"
        p.slot_semantics = mf.get("slot_semantics") or "single"
        p.version_str = mf.get("version") or "1.0.0"
        p.author = mf.get("author") or ""
        p.source = mf.get("source") or "local"
        p.source_url = mf.get("source_url") or ""
        p.config = mf.get("config") or {}
        p.config_schema = mf.get("config_schema") or {}
        p.builtin = bool(mf.get("builtin", False))
        p.enabled = bool(mf.get("enabled", True))
        p.install_path = f"plugins/{key}"
    db.commit()
    return created


def ensure_descriptions(db: Session) -> None:
    """为存量内置插件回填简介、机制描述与缺失配置 Schema 默认键（幂等）。"""
    from ..plugins.builtin import PLUGIN_REGISTRY

    changed = False
    for p in db.query(Plugin).all():
        if p.builtin and not p.description:
            p.description = BUILTIN_DESCRIPTIONS.get(p.key, f"平台内置插件：{p.key}")
            p.source = p.source or "builtin"
            changed = True
        if p.builtin and p.key in BUILTIN_MECHANISMS and (
            not p.mechanism
            or "Runtime 的 intent 阶段" in p.mechanism
            or "RAG 检索之后的 compress 阶段" in p.mechanism
            or "memory/<agent>.json" in p.mechanism
        ):
            p.mechanism = BUILTIN_MECHANISMS[p.key]
            changed = True
        elif p.builtin and not p.mechanism:
            p.mechanism = f"平台内置插件 {p.key}，按 DSH Cordis 生命周期钩子执行。"
            changed = True
        if p.config is None:
            p.config = {}
            changed = True
        if p.config_schema is None:
            p.config_schema = {}
            changed = True
        if p.builtin and p.key in PLUGIN_REGISTRY:
            reg_p = PLUGIN_REGISTRY[p.key]
            reg_schema = getattr(reg_p, "config_schema", None) or {}
            if reg_schema:
                merged_schema = dict(p.config_schema or {})
                s_changed = False
                for sk, sv in reg_schema.items():
                    if sk not in merged_schema:
                        merged_schema[sk] = sv
                        s_changed = True
                if s_changed:
                    p.config_schema = merged_schema
                    changed = True
            reg_defaults = getattr(reg_p, "default_config", None) or {}
            if reg_defaults:
                merged_cfg = dict(p.config or {})
                c_changed = False
                for ck, cv in reg_defaults.items():
                    if ck not in merged_cfg:
                        merged_cfg[ck] = cv
                        c_changed = True
                if c_changed:
                    p.config = merged_cfg
                    changed = True
    if changed:
        db.commit()


def _safe_key(key: str) -> str:
    if not re.match(r"^[a-zA-Z0-9_-]{2,64}$", key or ""):
        raise ValueError("插件 key 只能包含字母、数字、下划线、连字符（2-64 字符）")
    return key


def _sync_custom_aws_bundle_meta(p: Plugin) -> None:
    """当自定义 index.js 保留不重生成时，若仍为本平台 @local/aws-* Bundle，同步更新其元文件供 DSH 导出。"""
    from .artifact_store import plugin_dir
    from . import dsh_bundle

    d = plugin_dir(p.key)
    pkg_file = d / "package.json"
    if not pkg_file.exists():
        return
    try:
        pkg = json.loads(pkg_file.read_text(encoding="utf-8"))
    except Exception:
        return
    if not str(pkg.get("name") or "").startswith("@local/aws-"):
        return
    files = dsh_bundle.render_bundle_files(p)
    for rel in ("package.json", "cordis.patch.yml", "locale/en.json", "locale/zh.json", "README.md"):
        content = files.get(rel)
        if content is None:
            continue
        target = d / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")


def _probe_and_apply_runtime_caps(key: str, cfg: dict, current_ep: str) -> tuple[list[str], str, dict]:
    """在 plugin-runtime 中校验并探测 Cordis 插件暴露的工具、注册的钩子与提示词段落。"""
    from . import plugin_runtime_client

    next_cfg = dict(cfg or {})
    probe_scope = f"_probe_{key}"
    plugin_runtime_client.reload()
    try:
        caps = plugin_runtime_client.resolve_agent(
            probe_scope, [{"key": key, "slot": key, "config": next_cfg}]
        )
    except Exception as exc:
        raise ValueError(f"插件代码运行时校验失败: {exc}") from exc
    finally:
        try:
            plugin_runtime_client.reload(probe_scope)
        except Exception:
            pass

    errors = caps.get("errors") or []
    if errors:
        err_msg = errors[0].get("error") or str(errors[0])
        raise ValueError(f"插件 JS 代码加载失败: {err_msg}")

    tool_names = [t["name"] for t in (caps.get("tools") or []) if t.get("name")]
    hook_names = [str(h) for h in (caps.get("hooks") or []) if h]
    section_names = [str(s) for s in (caps.get("sections") or []) if s]

    # 并合全局 DSH 宿主挂载的能力（Model Provider / WebServer / Search / Commands / Global Tools）
    g_state: dict = {}
    try:
        g_caps = plugin_runtime_client.get_global_capabilities()
        g_state = (g_caps.get("plugin_states") or {}).get(key) or {}
    except Exception:
        g_state = {}

    for tname in g_state.get("dsh_tools") or []:
        if tname and tname not in tool_names:
            tool_names.append(tname)
    for hname in g_state.get("dsh_hooks") or []:
        if hname and hname not in hook_names:
            hook_names.append(hname)
    for sname in g_state.get("dsh_sections") or []:
        if sname and sname not in section_names:
            section_names.append(sname)

    dsh_models = [str(m.get("id")) for m in (g_state.get("dsh_models") or []) if m.get("id")]
    dsh_routes = [str(r.get("path")) for r in (g_state.get("dsh_web_routes") or []) if r.get("path")]
    dsh_search = [str(s.get("id")) for s in (g_state.get("dsh_search_providers") or []) if s.get("id")]
    dsh_cmds = [str(c.get("name")) for c in (g_state.get("dsh_commands") or []) if c.get("name")]

    next_cfg["_dsh_kind"] = next_cfg.get("_dsh_kind") or "host"
    next_cfg["_dsh_tools"] = tool_names
    next_cfg["_dsh_hooks"] = hook_names
    next_cfg["_dsh_sections"] = section_names
    if dsh_models:
        next_cfg["_dsh_models"] = dsh_models
    if dsh_routes:
        next_cfg["_dsh_web_routes"] = dsh_routes
    if dsh_search:
        next_cfg["_dsh_search_providers"] = dsh_search
    if dsh_cmds:
        next_cfg["_dsh_commands"] = dsh_cmds

    ep = current_ep or "HostPlugin"
    if dsh_models:
        ep = "ModelProvider"
    elif dsh_search:
        ep = "WebSearchProvider"
    elif tool_names and ep in ("WorkflowNode", "HostPlugin", ""):
        ep = "ToolProvider"
    return tool_names, ep, next_cfg


def refresh_all_runtime_metadata(db: Session) -> None:
    """启动时探测所有已落盘 Host 插件的实际钩子与工具能力，同步至元数据。"""
    from .artifact_store import plugin_dir

    changed = False
    for p in db.query(Plugin).all():
        cfg = dict(p.config or {})
        if cfg.get("_dsh_kind") in ("ui-only", "mcp-bundle") or p.extension_point == "ClientUI":
            continue
        d = plugin_dir(p.key)
        if not ((d / "index.js").is_file() or (d / "lib" / "index.js").is_file()):
            continue
        try:
            _tools, resolved_ep, next_cfg = _probe_and_apply_runtime_caps(p.key, cfg, p.extension_point)
            if (
                next_cfg.get("_dsh_hooks") != cfg.get("_dsh_hooks")
                or next_cfg.get("_dsh_tools") != cfg.get("_dsh_tools")
                or next_cfg.get("_dsh_sections") != cfg.get("_dsh_sections")
            ):
                p.config = next_cfg
                if resolved_ep and not p.builtin:
                    p.extension_point = resolved_ep
                sync_plugin_to_disk(db, p)
                changed = True
        except Exception:
            continue
    if changed:
        db.commit()


def install_plugin(db: Session, *, key: str, name: str, description: str,
                   extension_point: str = "HostPlugin", slot_semantics: str = "pipeline",
                   source: str = "market", source_url: str = "",
                   mechanism: str = "",
                   config: dict | None = None, config_schema: dict | None = None,
                   index_js: str | None = None,
                   version_str: str = "1.0.0", author: str = "",
                   user_editable: bool = True, install_path: str = "") -> Plugin:
    """安装插件（市场/GitHub/本地/自定义 Cordis 代码）：已存在则拒绝，提示先卸载。"""
    from .artifact_store import delete_plugin_dir, plugin_dir
    from . import asset_sync, dsh_bundle

    key = _safe_key(key)
    custom_js = (index_js or "").strip()
    with asset_sync._LOCK:
        if db.query(Plugin).filter(Plugin.key == key).first():
            raise ValueError(f"插件 '{key}' 已安装，请先卸载")

        ep = extension_point or "HostPlugin"
        slot_sem = "pipeline" if ep in ("ToolProvider", "HostPlugin", "ClientUI", "WorkflowNode", "ContextCompressor") else (slot_semantics or "pipeline")

        p = Plugin(
            id=new_id("plugin"), key=key, name=name or key, description=description or "",
            mechanism=mechanism or "",
            extension_point=ep, slot_semantics=slot_sem,
            config_schema=config_schema or {}, config=dict(config or {}), builtin=False, enabled=True,
            source=source, source_url=source_url, version_str=version_str, author=author,
            user_editable=user_editable, install_path=install_path,
        )
        db.add(p)
        db.flush()
        sync_plugin_to_disk(db, p)  # 目录是真相源

        if custom_js:
            clean_js = index_js.replace(dsh_bundle.AUTO_GEN_MARKER, "// @aws-custom-dsh-bundle")
            idx_file = plugin_dir(key) / "index.js"
            idx_file.write_text(clean_js, encoding="utf-8")
            try:
                tool_names, resolved_ep, next_cfg = _probe_and_apply_runtime_caps(key, p.config or {}, p.extension_point)
            except Exception:
                delete_plugin_dir(key)
                db.rollback()
                raise
            p.extension_point = resolved_ep
            if resolved_ep in ("ToolProvider", "HostPlugin", "ClientUI"):
                p.slot_semantics = "pipeline"
            p.config = next_cfg
            if not p.mechanism:
                hooks = next_cfg.get("_dsh_hooks") or []
                p.mechanism = (
                    f"自定义 DSH Cordis Host 插件：暴露工具 {', '.join(tool_names)}。"
                    if tool_names
                    else f"自定义 DSH Cordis Host 插件（注册钩子 {', '.join(hooks) or 'apply(ctx, config)'}）。"
                )
            sync_plugin_to_disk(db, p)
            _sync_custom_aws_bundle_meta(p)
        else:
            try:
                _tools, resolved_ep, next_cfg = _probe_and_apply_runtime_caps(key, p.config or {}, p.extension_point)
                p.config = next_cfg
                if _tools:
                    p.extension_point = resolved_ep
                sync_plugin_to_disk(db, p)
            except Exception:
                pass

        audit(db, "plugin.install", target=f"plugin:{key}",
              detail={"source": source, "source_url": source_url, "extension_point": p.extension_point,
                      "custom_js": bool(custom_js)})
        db.commit()
        asset_sync.mark_synced("plugins", db, item_key=key)

    _invalidate_runtime_and_models(force=bool(custom_js), target_key=key)
    return p


def _import_mcp_entries_from_bundle(db: Session, mcp_entries: list[dict], bundle_key: str) -> list[str]:
    """把 DSH configuration-only MCP Bundle 中的 dsh-mcp-client 条目自动注册到平台 MCP 服务。"""
    from ..models import MCPServer
    from . import mcp_service

    imported: list[str] = []
    for idx, entry in enumerate(mcp_entries or []):
        if not isinstance(entry, dict):
            continue
        raw_name = str(entry.get("serverName") or entry.get("id") or f"{bundle_key}_{idx}")
        srv_name = re.sub(r"[^a-zA-Z0-9_-]", "-", raw_name).strip("-") or bundle_key
        raw_tr = str(entry.get("transport") or "http").lower()
        transport = "stdio" if raw_tr == "stdio" else ("sse" if raw_tr == "sse" else "http")
        endpoint = str(entry.get("url") or entry.get("endpoint") or "")
        cmd = str(entry.get("command") or "")
        args = entry.get("args") or []
        if cmd and isinstance(args, list) and args:
            cmd = " ".join([cmd, *[str(a) for a in args]])

        srv = db.query(MCPServer).filter(MCPServer.name == srv_name).first()
        if srv is None:
            srv = MCPServer(id=new_id("mcp"), name=srv_name)
            db.add(srv)
        srv.transport = transport
        srv.endpoint = endpoint
        srv.command = cmd
        srv.env_json = entry.get("env") if isinstance(entry.get("env"), dict) else {}
        srv.headers_json = entry.get("headers") if isinstance(entry.get("headers"), dict) else {}
        srv.enabled = True
        if not srv.description:
            srv.description = f"从 DSH MCP Bundle「{bundle_key}」导入的 MCP 服务"
        srv.category = mcp_service.classify(srv.description)
        db.flush()
        mcp_service.save_config(srv)
        # 尝试发现工具（若服务当前不可达则保留配置不中断导入）
        try:
            mcp_service.connect_server(db, srv)
        except Exception:
            pass
        imported.append(srv_name)
    return imported


def register_installed_bundle(
    db: Session,
    desc: dict,
    *,
    source: str,
    source_url: str = "",
    overwrite: bool = False,
) -> tuple[Plugin, dict]:
    """把已落盘到 plugins/<key>/ 的标准 DSH Bundle 注册/更新到数据库，并自动探测工具与分类。"""
    from . import asset_sync, plugin_runtime_client

    key = _safe_key(str(desc.get("key") or ""))
    with asset_sync._LOCK:
        existing = db.query(Plugin).filter(Plugin.key == key).first()
        if existing and not overwrite:
            raise ValueError(f"插件 '{key}' 已安装，请先卸载")

        kind = str(desc.get("kind") or "host")
        cfg = dict(desc.get("default_config") or {})
        extra_info = {
            "kind": kind,
            "mcp_servers": [],
            "dsh_tools": [],
            "dep_warning": str(desc.get("dep_warning") or ""),
        }

        if kind == "mcp-bundle":
            imported_mcps = _import_mcp_entries_from_bundle(db, desc.get("mcp_entries") or [], key)
            extra_info["mcp_servers"] = imported_mcps
            ep = "WorkflowNode"
            slot_sem = "pipeline"
            cfg["_dsh_kind"] = "mcp-bundle"
            cfg["_mcp_servers"] = imported_mcps
            default_mech = f"DSH MCP 配置包：已自动接入 MCP 服务 {', '.join(imported_mcps) or '（无条目）'}。"
        elif kind == "ui-only":
            ep = "ClientUI"
            slot_sem = "pipeline"
            cfg["_dsh_kind"] = "ui-only"
            default_mech = "DSH 客户端 UI 主题/界面插件（仅在 DSH 客户端界面生效，不注入后端 Agent 逻辑）。"
        else:
            g_state: dict = {}
            try:
                g_caps = plugin_runtime_client.get_global_capabilities()
                g_state = (g_caps.get("plugin_states") or {}).get(key) or {}
            except Exception:
                g_state = {}

            probe_scope = f"_probe_{key}"
            tool_names = list(g_state.get("dsh_tools") or [])
            hook_names = list(g_state.get("dsh_hooks") or [])
            section_names = list(g_state.get("dsh_sections") or [])
            dsh_models = [str(m.get("id")) for m in (g_state.get("dsh_models") or []) if m.get("id")]
            dsh_routes = [str(r.get("path")) for r in (g_state.get("dsh_web_routes") or []) if r.get("path")]
            dsh_search = [str(s.get("id")) for s in (g_state.get("dsh_search_providers") or []) if s.get("id")]
            dsh_cmds = [str(c.get("name")) for c in (g_state.get("dsh_commands") or []) if c.get("name")]

            if "llm" not in (g_state.get("inject") or []):
                try:
                    caps = plugin_runtime_client.resolve_agent(
                        probe_scope, [{"key": key, "slot": key, "config": cfg}]
                    )
                    for t in (caps.get("tools") or []):
                        if t.get("name") and t["name"] not in tool_names:
                            tool_names.append(t["name"])
                    for h in (caps.get("hooks") or []):
                        if h and str(h) not in hook_names:
                            hook_names.append(str(h))
                    for s in (caps.get("sections") or []):
                        if s and str(s) not in section_names:
                            section_names.append(str(s))
                except Exception:
                    pass
                finally:
                    try:
                        plugin_runtime_client.reload(probe_scope)
                    except Exception:
                        pass

            extra_info["dsh_tools"] = tool_names
            extra_info["dsh_hooks"] = hook_names
            extra_info["dsh_models"] = dsh_models
            extra_info["dsh_commands"] = dsh_cmds
            extra_info["dsh_web_routes"] = dsh_routes
            extra_info["dsh_search_providers"] = dsh_search
            desc_ep = str(desc.get("extension_point") or "")
            ep = (
                "ModelProvider" if dsh_models
                else ("WebSearchProvider" if dsh_search
                      else (desc_ep if desc_ep == "MemoryProvider"
                            else ("ToolProvider" if tool_names else (desc_ep or "HostPlugin"))))
            )
            slot_sem = "pipeline"
            cfg["_dsh_kind"] = "host"
            cfg["_dsh_tools"] = tool_names
            cfg["_dsh_hooks"] = hook_names
            cfg["_dsh_sections"] = section_names
            if dsh_models:
                cfg["_dsh_models"] = dsh_models
            if dsh_routes:
                cfg["_dsh_web_routes"] = dsh_routes
            if dsh_search:
                cfg["_dsh_search_providers"] = dsh_search
            if dsh_cmds:
                cfg["_dsh_commands"] = dsh_cmds
            caps_desc = []
            if dsh_models:
                caps_desc.append(f"接入 {len(dsh_models)} 个对话模型")
            if tool_names:
                caps_desc.append(f"工具 {', '.join(tool_names)}")
            if dsh_search:
                caps_desc.append(f"联网搜索 {', '.join(dsh_search)}")
            if dsh_cmds:
                caps_desc.append(f"斜杠命令 {', '.join('/' + c for c in dsh_cmds)}")
            if dsh_routes:
                caps_desc.append(f"{len(dsh_routes)} 个 HTTP 路由")
            default_mech = (
                f"DSH Host 插件（Node Cordis 运行时）：{'；'.join(caps_desc)}。"
                if caps_desc
                else f"DSH Host 插件（自动注册 Cordis 钩子：{', '.join(hook_names) or 'systemPrompt / 生命周期事件'}）。"
            )

        p = existing or Plugin(id=new_id("plugin"), key=key)
        if existing is None:
            db.add(p)
        p.name = str(desc.get("title") or desc.get("package_name") or key)
        p.description = str(desc.get("description") or "")
        p.mechanism = str(desc.get("mechanism") or default_mech)
        p.extension_point = ep
        p.slot_semantics = slot_sem
        p.config_schema = desc.get("config_schema") or {}
        p.config = cfg
        p.builtin = False
        p.enabled = True
        p.source = source
        p.source_url = source_url or str(desc.get("package_name") or "")
        p.version_str = str(desc.get("version") or "1.0.0")
        p.author = str(desc.get("author") or "")
        p.user_editable = True
        p.install_path = f"plugins/{key}"
        db.flush()
        audit(db, "plugin.install", target=f"plugin:{key}", detail={"source": source, **extra_info})
        sync_plugin_to_disk(db, p)
        db.commit()
        asset_sync.mark_synced("plugins", db, item_key=key)

    _invalidate_runtime_and_models(force=False, target_key=key)
    return p, extra_info


def install_from_manifest(db: Session, manifest: dict, *, source: str, source_url: str = "") -> Plugin:
    """按 bundle 清单安装（GitHub/本地目录解析出的 manifest）。

    清单字段：key/name/description/extension_point/slot_semantics/config_schema/version/author
    """
    return install_plugin(
        db,
        key=manifest.get("key") or manifest.get("name", ""),
        name=manifest.get("name", ""),
        description=manifest.get("description", ""),
        extension_point=manifest.get("extension_point", "WorkflowNode"),
        slot_semantics=manifest.get("slot_semantics", "single"),
        config_schema=manifest.get("config_schema", {}),
        config=manifest.get("config", {}),
        source=source, source_url=source_url,
        version_str=manifest.get("version", "1.0.0"), author=manifest.get("author", ""),
        user_editable=True, install_path=manifest.get("install_path", ""),
    )


def parse_bundle_manifest(directory: str | Path) -> dict:
    """从本地插件目录解析 manifest（package.json 或 plugin.json）。

    对齐 DSH：package.json 的 name/description/version + dsh.bundle.patch 可选；
    我们额外要求 extension_point 等运行字段（plugin.json 或 package.json.plugin）。
    """
    d = Path(directory)
    if not d.is_dir():
        raise ValueError(f"插件目录不存在: {directory}")
    pkg_path = d / "package.json"
    plugin_path = d / "plugin.json"
    if plugin_path.exists():
        data = json.loads(plugin_path.read_text(encoding="utf-8"))
    elif pkg_path.exists():
        data = json.loads(pkg_path.read_text(encoding="utf-8"))
        plugin = data.get("plugin", {})
        data = {**data, **plugin}
    else:
        raise ValueError("插件目录缺少 package.json 或 plugin.json")
    return {
        "key": data.get("key") or str(data.get("name", "")).lstrip("@").replace("/", "-"),
        "name": data.get("title") or data.get("name", ""),
        "description": data.get("description", ""),
        "extension_point": data.get("extension_point", "WorkflowNode"),
        "slot_semantics": data.get("slot_semantics", "single"),
        "config_schema": data.get("config_schema", {}),
        "version": data.get("version", "1.0.0"),
        "author": data.get("author", ""),
        "install_path": str(d),
    }


def set_enabled(db: Session, key: str, enabled: bool) -> dict:
    from . import asset_sync

    with asset_sync._LOCK:
        p = db.query(Plugin).filter(Plugin.key == key).first()
        if not p:
            raise ValueError(f"插件 '{key}' 不存在")
        p.enabled = bool(enabled)
        audit(db, "plugin.enable" if enabled else "plugin.disable", target=f"plugin:{key}")
        sync_plugin_to_disk(db, p)
        db.commit()
        asset_sync.mark_synced("plugins", db, item_key=key)
        res = {"key": key, "enabled": p.enabled}

    _invalidate_runtime_and_models(force=False, target_key=key)
    return res


def update_plugin(db: Session, key: str, *, name: str = "", description: str = "",
                  mechanism: str = "", config: dict | None = None,
                  config_schema: dict | None = None, index_js: str | None = None) -> dict:
    """修改插件的显示名/简介/运行机制/配置/Cordis 源码。所有插件（含内置）均可修改。"""
    from .artifact_store import plugin_dir
    from . import asset_sync, dsh_bundle, plugin_runtime_client

    custom_js_edited = index_js is not None and bool(index_js.strip())
    with asset_sync._LOCK:
        p = db.query(Plugin).filter(Plugin.key == key).first()
        if not p:
            raise ValueError(f"插件 '{key}' 不存在")

        d = plugin_dir(key)
        idx_file = d / "index.js"
        old_idx = idx_file.read_text(encoding="utf-8", errors="replace") if idx_file.exists() else None

        if name:
            p.name = name
        if description:
            p.description = description
        if mechanism:
            p.mechanism = mechanism
        if config is not None:
            merged_cfg = dict(config)
            for internal_k in (
                "_dsh_kind", "_dsh_tools", "_dsh_hooks", "_dsh_sections", "_mcp_servers",
                "_dsh_models", "_dsh_web_routes", "_dsh_search_providers", "_dsh_commands",
            ):
                if internal_k not in merged_cfg and isinstance(p.config, dict) and internal_k in p.config:
                    merged_cfg[internal_k] = p.config[internal_k]
            p.config = merged_cfg
        if config_schema is not None:
            p.config_schema = config_schema

        sync_plugin_to_disk(db, p)

        if custom_js_edited:
            clean_js = index_js.replace(dsh_bundle.AUTO_GEN_MARKER, "// @aws-custom-dsh-bundle")
            d.mkdir(parents=True, exist_ok=True)
            idx_file.write_text(clean_js, encoding="utf-8")
            try:
                tool_names, resolved_ep, next_cfg = _probe_and_apply_runtime_caps(key, p.config or {}, p.extension_point)
            except Exception:
                if old_idx is not None:
                    idx_file.write_text(old_idx, encoding="utf-8")
                elif idx_file.exists():
                    idx_file.unlink()
                try:
                    plugin_runtime_client.reload(force=True, target_key=key)
                except Exception:
                    pass
                db.rollback()
                raise
            p.config = next_cfg
            p.extension_point = resolved_ep
            if resolved_ep in ("ToolProvider", "HostPlugin", "ClientUI"):
                p.slot_semantics = "pipeline"
            sync_plugin_to_disk(db, p)
            _sync_custom_aws_bundle_meta(p)
        else:
            _sync_custom_aws_bundle_meta(p)

        audit(db, "plugin.update", target=f"plugin:{key}", detail={"custom_js_edited": custom_js_edited})
        db.commit()
        asset_sync.mark_synced("plugins", db, item_key=key)
        result = {
            "key": key,
            "name": p.name,
            "description": p.description,
            "mechanism": p.mechanism,
            "extension_point": p.extension_point,
            "config": p.config,
            "dsh_tools": (p.config or {}).get("_dsh_tools", []),
            "dsh_hooks": (p.config or {}).get("_dsh_hooks", []),
        }

    if custom_js_edited or config is not None:
        _invalidate_runtime_and_models(force=custom_js_edited, target_key=key)
    return result


def uninstall_plugin(db: Session, key: str) -> bool:
    """卸载插件（所有插件均可卸载/删除）。"""
    from .artifact_store import delete_plugin_dir
    from . import asset_sync

    with asset_sync._LOCK:
        p = db.query(Plugin).filter(Plugin.key == key).first()
        if not p:
            return False
        db.delete(p)
        audit(db, "plugin.uninstall", target=f"plugin:{key}", detail={"source": p.source})
        delete_plugin_dir(key)
        db.commit()
        asset_sync.mark_synced("plugins", db, item_key=key)

    _invalidate_runtime_and_models(force=False, target_key=key)
    return True


def _has_plugin_icon(d) -> bool:
    cands = ["icon.svg", "icon.png", "icons/icon.png", f"icons/{d.name}-128.png"]
    pkg_file = d / "package.json"
    if pkg_file.is_file():
        try:
            pkg = json.loads(pkg_file.read_text(encoding="utf-8"))
            if isinstance(pkg.get("icon"), str) and pkg["icon"].strip():
                cands.insert(0, pkg["icon"].strip())
            exp_icon = (pkg.get("exports") or {}).get("./icon")
            if isinstance(exp_icon, str) and exp_icon.strip():
                cands.insert(0, exp_icon.strip())
        except Exception:
            pass
    base = str(d.resolve())
    for rel in cands:
        try:
            cand = (d / rel).resolve()
            if str(cand).startswith(base) and cand.is_file():
                return True
        except Exception:
            pass
    return False


def to_dict(p: Plugin) -> dict:
    from .artifact_store import plugin_dir

    cfg = p.config or {}
    d = plugin_dir(p.key)
    has_icon = _has_plugin_icon(d)
    has_detail = (d / "README.md").is_file() or (d / "detail.zh.md").is_file() or (d / "detail.en.md").is_file()
    return {
        "id": p.id, "key": p.key, "name": p.name, "description": p.description,
        "mechanism": p.mechanism,
        "extension_point": p.extension_point, "slot_semantics": p.slot_semantics,
        "config_schema": p.config_schema or {}, "config": cfg,
        "builtin": bool(p.builtin), "enabled": bool(p.enabled),
        "source": p.source, "source_url": p.source_url,
        "version": p.version_str, "author": p.author,
        "user_editable": bool(p.user_editable), "install_path": p.install_path,
        "dsh_kind": cfg.get("_dsh_kind", "ui-only" if p.extension_point == "ClientUI" else "host"),
        "dsh_tools": cfg.get("_dsh_tools", []),
        "dsh_hooks": cfg.get("_dsh_hooks", []),
        "dsh_sections": cfg.get("_dsh_sections", []),
        "dsh_models": cfg.get("_dsh_models", []),
        "dsh_web_routes": cfg.get("_dsh_web_routes", []),
        "dsh_search_providers": cfg.get("_dsh_search_providers", []),
        "dsh_commands": cfg.get("_dsh_commands", []),
        "mcp_servers": cfg.get("_mcp_servers", []),
        "has_icon": has_icon,
        "has_detail": has_detail,
    }
