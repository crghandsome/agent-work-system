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
    "memory_simple": "跨轮持久化记忆插件：按 Agent 隔离落盘保存用户事实、偏好与对话摘要，下一轮自动按相关度与新鲜度召回。",
    "intent_keyword": "关键词意图路由插件：识别闲聊/检索/总结/任务执行等意图，闲聊自动跳过无效 RAG，检索自动扩大召回并注入策略指引。",
    "compress_truncate": "相关性上下文压缩插件：对 RAG 召回片段去重，按查询关键词优先抽取高相关句子并按总字符预算精准压缩。",
    "pii_guard": "合规审核与隐私脱敏插件：在四阶段钩子中自动对手机号、身份证号等敏感信息脱敏，并支持配置敏感词与危险工具拦截。",
}

# 运行机制：插件如何介入 Runtime、如何影响 LLM 的系统指令与生成
BUILTIN_MECHANISMS = {
    "memory_simple": (
        "双阶段生效：对话前（before_llm）从 memory/<agent>.json 按查询词相关度与时间新鲜度召回 Top-K 历史记忆注入系统提示词；"
        "对话后（after_llm）自动提取用户偏好/事实声明及本轮摘要持久化落盘，真正实现跨轮与跨重启记忆。"
    ),
    "intent_keyword": (
        "在 Runtime 的 intent 阶段执行：支持默认与自定义 rules，识别出 chitchat（短句闲聊）时自动设置 skip_rag 跳过冗余检索提速；"
        "识别出 search_knowledge 时自动扩大 RAG top_k 并向系统提示词注入对应回答策略指引。"
    ),
    "compress_truncate": (
        "在 RAG 检索之后的 compress 阶段执行：先对命中片段去重，再按用户提问词项对每个句子相关性打分，"
        "在 max_chars 与 max_total_chars 总预算内按句末边界保留最核心信息，显著降低输入 token 消耗。"
    ),
    "pii_guard": (
        "贯穿 before_llm / before_tool / after_tool / after_llm 四个生命周期钩子：自动按正则对工具结果与最终回答中的手机号、身份证号脱敏；"
        "可在插件配置或单 Agent 覆盖参数中配置 block_keywords（敏感词拦截）与 block_tools（禁止调用的工具名）。"
    ),
}


def behavior_guide() -> dict:
    """配置驱动插件的 behavior 说明（用户设计插件时的参考）。"""
    return {
        "http_webhook": "HTTP POST 调用外部微服务（配置 url / hooks / headers / timeout / fail_open），支持在 before_llm / before_tool / after_tool / after_llm 四个钩子阶段改写上下文、改写参数/结果或直接拦截。",
        "content_filter": "配置型合规审核与脱敏（配置 hooks / block_keywords / block_tools / redact_patterns / block_message），支持全 4 个生命周期钩子。",
        "intent_keywords": "扫描用户输入的关键词，输出 intent/confidence；命中 search_knowledge 时触发 RAG 检索。",
        "memory_echo": "把本轮用户输入整理为记忆条目，注入系统指令的「会话记忆」段落。",
        "compress_truncate": "按 max_chars 截断 RAG 检索片段，减少进入系统指令的 token 量。",
        "inject_system": "把 config.prompt 作为附加段落注入系统指令，直接改变 LLM 的角色/风格/约束。",
        "passthrough": "仅记录执行轨迹，不改变上下文（默认安全行为）。",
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


def sync_plugin_to_disk(db: Session, p: Plugin) -> str:
    """把插件写回 plugins/<key>/（同时维护 plugin.json 与标准 DSH Bundle 文件集）。

    非破坏性保护：若目录内已存在非本平台自动生成的 index.js（如从 DSH 导入或用户手写的代码），
    仅更新 plugin.json 元数据，保留原始 index.js / cordis.patch.yml / package.json 不动。
    """
    from .artifact_store import plugin_dir, store_plugin_dir
    from . import dsh_bundle

    d = plugin_dir(p.key)
    idx_file = d / "index.js"
    preserve_custom = (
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
    """为存量内置插件回填简介（幂等）。"""
    changed = False
    for p in db.query(Plugin).all():
        if p.builtin and not p.description:
            p.description = BUILTIN_DESCRIPTIONS.get(p.key, f"平台内置插件：{p.key}")
            p.source = p.source or "builtin"
            changed = True
        if p.builtin and not p.mechanism:
            p.mechanism = BUILTIN_MECHANISMS.get(p.key, "平台内置插件，按 Runtime 标准步骤执行。")
            changed = True
        if p.config is None:
            p.config = {}
            changed = True
        if p.config_schema is None:
            p.config_schema = {}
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
    """在 plugin-runtime 中校验并探测自定义 Cordis 插件暴露的工具与合法性。"""
    from . import plugin_runtime_client

    next_cfg = dict(cfg or {})
    probe_scope = f"_probe_{key}"
    plugin_runtime_client.reload()
    try:
        caps = plugin_runtime_client.resolve_agent(
            probe_scope, [{"key": key, "slot": f"host:{key}", "config": next_cfg}]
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
    next_cfg["_dsh_kind"] = next_cfg.get("_dsh_kind") or "host"
    next_cfg["_dsh_tools"] = tool_names

    ep = current_ep or "HostPlugin"
    if tool_names and ep in ("WorkflowNode", "HostPlugin", ""):
        ep = "ToolProvider"
    return tool_names, ep, next_cfg


def install_plugin(db: Session, *, key: str, name: str, description: str,
                   extension_point: str, slot_semantics: str = "single",
                   source: str = "market", source_url: str = "",
                   mechanism: str = "",
                   config: dict | None = None, config_schema: dict | None = None,
                   index_js: str | None = None,
                   version_str: str = "1.0.0", author: str = "",
                   user_editable: bool = True, install_path: str = "") -> Plugin:
    """安装插件（市场/GitHub/本地/自定义 Cordis 代码）：已存在则拒绝，提示先卸载。"""
    from .artifact_store import delete_plugin_dir, plugin_dir
    from . import dsh_bundle

    key = _safe_key(key)
    if db.query(Plugin).filter(Plugin.key == key).first():
        raise ValueError(f"插件 '{key}' 已安装，请先卸载")

    ep = extension_point or "WorkflowNode"
    if ep in ("ToolProvider", "HostPlugin", "ClientUI"):
        slot_sem = "pipeline"
    else:
        slot_sem = slot_semantics or "single"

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

    custom_js = (index_js or "").strip()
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
            p.mechanism = (
                f"自定义 DSH Cordis Host 插件：暴露工具 {', '.join(tool_names)}。"
                if tool_names
                else "自定义 DSH Cordis Host 插件（通过 Node Cordis 运行时执行 apply(ctx, config)）。"
            )
        sync_plugin_to_disk(db, p)
        _sync_custom_aws_bundle_meta(p)

    audit(db, "plugin.install", target=f"plugin:{key}",
          detail={"source": source, "source_url": source_url, "extension_point": p.extension_point,
                  "custom_js": bool(custom_js)})
    db.commit()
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
    from . import plugin_runtime_client

    key = _safe_key(str(desc.get("key") or ""))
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
        probe_scope = f"_probe_{key}"
        tool_names: list[str] = []
        try:
            caps = plugin_runtime_client.resolve_agent(
                probe_scope, [{"key": key, "slot": f"host:{key}", "config": cfg}]
            )
            tool_names = [t["name"] for t in (caps.get("tools") or []) if t.get("name")]
        except Exception:
            pass
        finally:
            try:
                plugin_runtime_client.reload(probe_scope)
            except Exception:
                pass
        extra_info["dsh_tools"] = tool_names
        ep = "ToolProvider" if tool_names else (desc.get("extension_point") or "HostPlugin")
        slot_sem = "pipeline"
        cfg["_dsh_kind"] = "host"
        cfg["_dsh_tools"] = tool_names
        default_mech = (
            f"DSH Host 插件（Node Cordis 运行时）：暴露工具 {', '.join(tool_names)}。"
            if tool_names
            else "DSH Host 插件（通过 Node Cordis 运行时注入提示词/生命周期钩子）。"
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
    p = db.query(Plugin).filter(Plugin.key == key).first()
    if not p:
        raise ValueError(f"插件 '{key}' 不存在")
    p.enabled = bool(enabled)
    audit(db, "plugin.enable" if enabled else "plugin.disable", target=f"plugin:{key}")
    sync_plugin_to_disk(db, p)
    db.commit()
    return {"key": key, "enabled": p.enabled}


def update_plugin(db: Session, key: str, *, name: str = "", description: str = "",
                  mechanism: str = "", config: dict | None = None,
                  config_schema: dict | None = None, index_js: str | None = None) -> dict:
    """修改插件的显示名/简介/运行机制/配置/Cordis 源码。所有插件（含内置）均可修改。"""
    from .artifact_store import plugin_dir
    from . import dsh_bundle, plugin_runtime_client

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
        for internal_k in ("_dsh_kind", "_dsh_tools", "_mcp_servers"):
            if internal_k not in merged_cfg and isinstance(p.config, dict) and internal_k in p.config:
                merged_cfg[internal_k] = p.config[internal_k]
        p.config = merged_cfg
    if config_schema is not None:
        p.config_schema = config_schema

    sync_plugin_to_disk(db, p)

    custom_js_edited = index_js is not None and bool(index_js.strip())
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
                plugin_runtime_client.reload()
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
        try:
            plugin_runtime_client.reload()
        except Exception:
            pass

    audit(db, "plugin.update", target=f"plugin:{key}", detail={"custom_js_edited": custom_js_edited})
    db.commit()
    return {
        "key": key,
        "name": p.name,
        "description": p.description,
        "mechanism": p.mechanism,
        "extension_point": p.extension_point,
        "config": p.config,
        "dsh_tools": (p.config or {}).get("_dsh_tools", []),
    }


def uninstall_plugin(db: Session, key: str) -> bool:
    """卸载插件（所有插件均可卸载/删除）。"""
    p = db.query(Plugin).filter(Plugin.key == key).first()
    if not p:
        return False
    from .artifact_store import delete_plugin_dir

    db.delete(p)
    audit(db, "plugin.uninstall", target=f"plugin:{key}", detail={"source": p.source})
    delete_plugin_dir(key)
    db.commit()
    return True


def to_dict(p: Plugin) -> dict:
    from .artifact_store import plugin_dir

    cfg = p.config or {}
    d = plugin_dir(p.key)
    has_icon = (
        (d / "icon.svg").is_file()
        or (d / "icon.png").is_file()
        or (d / "icons" / "icon.png").is_file()
    )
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
        "mcp_servers": cfg.get("_mcp_servers", []),
        "has_icon": has_icon,
        "has_detail": has_detail,
    }
