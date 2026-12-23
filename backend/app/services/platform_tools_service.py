"""平台自操控工具集（8 大域控多路复用工具 + 5 道安全护栏）。

让 Agent 能以受控、可审计、防误操作的方式管理本平台全部核心资产：
1. platform_skill_manage       (Skill 市场生命周期)
2. platform_plugin_manage      (插件市场与 Node 运行时)
3. platform_agent_manage       (Agent 组装、评测与团队编排)
4. platform_mcp_manage         (外部 MCP Server 接入与刷新)
5. platform_kb_manage          (知识库入库、检索测试与清理)
6. platform_a2a_manage         (外部协作节点与调用链追踪)
7. platform_system_inspect     (模型目录、用量计量与操作审计)
8. platform_local_tool_manage  (本地工具市场与对外 MCP Server 控制)
"""
from __future__ import annotations

import json
import re
import secrets
import threading
import time
from pathlib import Path
from typing import Any

from sqlalchemy.orm import Session

from .audit_service import audit, get_usage

_CONFIRM_LOCK = threading.RLock()
_DEPTH_TLS = threading.local()
_SECRET_KEY_RE = re.compile(r"(?:key|token|secret|password|authorization|cookie)", re.I)
_PROTECTED_PLUGINS = {"memory_short_term"}
_MAX_OUTPUT_CHARS = 6000


def _cap(text: str) -> str:
    s = str(text or "")
    if len(s) <= _MAX_OUTPUT_CHARS:
        return s
    return s[:_MAX_OUTPUT_CHARS] + f"\n... [输出已截断，原长 {len(s)} 字符]"


def _actor_name(agent) -> str:
    nm = getattr(agent, "name", "") if agent is not None else ""
    return f"agent:{nm}" if nm else "agent:orchestrator"


def _to_bool(val: Any, default: bool | None = True) -> bool | None:
    if val is None:
        return default
    if isinstance(val, bool):
        return val
    if isinstance(val, (int, float)):
        return bool(val)
    s = str(val).strip().lower()
    if s in ("false", "0", "no", "off", "disable", "disabled", "关闭", "停用", "禁用"):
        return False
    if s in ("true", "1", "yes", "on", "enable", "enabled", "开启", "启用"):
        return True
    return default


def mask_secrets(obj: Any) -> Any:
    """递归对密钥、Token、Authorization 等敏感字段做脱敏掩码。"""
    if isinstance(obj, dict):
        out: dict[str, Any] = {}
        for k, v in obj.items():
            ks = str(k)
            if _SECRET_KEY_RE.search(ks) and isinstance(v, str) and v.strip():
                sv = v.strip()
                out[k] = f"{sv[:3]}****{sv[-3:]}" if len(sv) > 8 else "******"
            else:
                out[k] = mask_secrets(v)
        return out
    if isinstance(obj, list):
        return [mask_secrets(x) for x in obj]
    return obj


def _confirm_file() -> Path:
    from .artifact_store import tools_root

    return tools_root() / "_confirm_tokens.json"


def issue_or_verify_confirm(
    tool: str, action: str, target: str, confirm_token: str = "", *, impact: str = "", desc: str = ""
) -> str | None:
    """两步确认机制：未传有效 confirm_token 时签发一次性 5 分钟令牌并拦截执行。"""
    fp = _confirm_file()
    key = f"{tool}:{action}:{target}"
    now = int(time.time())
    with _CONFIRM_LOCK:
        data: dict[str, dict] = {}
        if fp.is_file():
            try:
                raw = json.loads(fp.read_text(encoding="utf-8"))
                if isinstance(raw, dict):
                    data = {k: v for k, v in raw.items() if isinstance(v, dict) and int(v.get("expires", 0)) > now}
            except Exception:
                data = {}
        tok_in = (confirm_token or "").strip()
        if tok_in and tok_in in data:
            rec = data[tok_in]
            if rec.get("key") == key and int(rec.get("expires", 0)) > now:
                data.pop(tok_in, None)
                fp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
                return None
        new_tok = f"CFM_{secrets.token_hex(3)}"
        data[new_tok] = {"key": key, "expires": now + 300}
        fp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    return (
        f"⚠️ [需要二次确认] 即将执行不可逆操作：{desc or key}。\n"
        f"影响评估：{impact or '无关联引用'}。\n"
        f"请先向用户完整汇报以上影响并征求同意；待用户明确确认后，下一轮调用请传入 confirm_token=\"{new_tok}\" 完成执行（5 分钟内有效）。"
    )


def _enter_eval_guard() -> int:
    d = int(getattr(_DEPTH_TLS, "depth", 0) or 0)
    if d >= 1:
        raise RuntimeError("防递归保护：禁止在子评测或试运行链路内递归发起评测/调用自身")
    _DEPTH_TLS.depth = d + 1
    return d


def _exit_eval_guard(prev: int) -> None:
    _DEPTH_TLS.depth = prev


def _j(obj: Any) -> str:
    return _cap(json.dumps(obj, ensure_ascii=False, indent=2, default=str))


# ── 1. Skill 市场管控 ──

def _handle_skill(db: Session, agent, args: dict) -> str:
    from ..models import Agent, Skill, SkillReview
    from . import asset_sync, dsh_export_service, skill_pipeline
    from .artifact_store import (
        delete_skill_dir, delete_skill_file, list_skill_files, load_skill_bundle,
        read_skill_file, skill_digest, skill_dir, write_skill_file,
    )
    from .skill_catalog import CATEGORY_RULES, make_summary, skill_category, split_frontmatter, strip_frontmatter

    action = str(args.get("action") or "list").strip()
    name = str(args.get("name") or "").strip()
    actor = _actor_name(agent)

    if action == "list":
        asset_sync.sync_skills(db)
        cat = str(args.get("category") or "").strip()
        q = db.query(Skill).filter(Skill.status == "published")
        if cat:
            q = q.filter(Skill.category == cat)
        rows = q.order_by(Skill.name.asc()).all()
        return _j([
            {
                "name": s.name, "category": s.category, "source": s.source,
                "description": (s.description or "")[:140], "files_count": len(s.files or []),
            }
            for s in rows
        ])

    if action == "detail":
        if not name:
            return "缺少参数 name"
        asset_sync.sync_skills(db)
        s = db.query(Skill).filter(Skill.name == name).first()
        if not s:
            return f"Skill 不存在: {name}"
        bundle = load_skill_bundle(s.name, s.artifact_sha256) if s.artifact_sha256 else {}
        _, body = strip_frontmatter(s.instructions or "")
        return _j({
            "name": s.name, "category": s.category, "source": s.source,
            "description": s.description, "summary": s.summary,
            "files": [f.get("path") for f in (s.files or [])],
            "scripts": bundle.get("scripts", []) if isinstance(bundle, dict) else [],
            "instructions_preview": body[:1600],
        })

    if action == "read_file":
        rel = str(args.get("path") or "SKILL.md").strip()
        if not name:
            return "缺少参数 name"
        s = db.query(Skill).filter(Skill.name == name).first()
        if not s or not skill_dir(name).exists():
            return f"Skill 不存在: {name}"
        txt = read_skill_file(name, rel)
        return _cap(txt) if txt is not None else f"文件不存在: {rel}"

    if action == "create":
        desc = str(args.get("description") or "").strip()
        instr = str(args.get("instructions") or "").strip()
        if not name or not desc or not instr:
            return "create 需要提供 name、description 与 instructions"
        try:
            skill, warnings = skill_pipeline.publish_skill_manual(
                db, name=name, description=desc, instructions=instr, source="platform-tool"
            )
        except skill_pipeline.SkillValidationError as exc:
            return f"Skill 准入校验失败 [{exc.rule}]: {exc.message}"
        extra_files = args.get("files") if isinstance(args.get("files"), dict) else {}
        if extra_files:
            for rel, content in extra_files.items():
                if content:
                    write_skill_file(name, str(rel), str(content))
            art = {"path": f"skills/{name}", "sha256": skill_digest(name), "files": list_skill_files(name)}
            skill.artifact_path = art["path"]
            skill.artifact_sha256 = art["sha256"]
            skill.files = art["files"]
        audit(db, "platform_tool.skill.create", target=f"skill:{name}", actor=actor, detail={"warnings": warnings})
        db.commit()
        asset_sync.mark_synced("skills", db)
        return _j({"ok": True, "name": skill.name, "category": skill.category, "warnings": warnings})

    if action == "write_file":
        if not name:
            return "缺少参数 name"
        s = db.query(Skill).filter(Skill.name == name).first()
        if not s or not skill_dir(name).exists():
            return f"Skill 不存在: {name}"
        changes = args.get("files") if isinstance(args.get("files"), dict) else {}
        if not changes and args.get("path") is not None:
            changes = {str(args["path"]): str(args.get("content") or "")}
        if not changes:
            return "缺少要写入的文件字典 files 或 path/content"
        for rel, content in changes.items():
            if content == "":
                delete_skill_file(name, str(rel))
            else:
                write_skill_file(name, str(rel), str(content))
        raw = read_skill_file(name, "SKILL.md")
        if raw:
            _, md_body = split_frontmatter(raw)
            if args.get("description"):
                s.description = str(args["description"]).strip()
            s.instructions = raw.strip()
            s.category = skill_category(s.name, s.description, md_body)
            s.summary = make_summary(s.description, md_body)
        art = {"path": f"skills/{name}", "sha256": skill_digest(name), "files": list_skill_files(name)}
        s.artifact_path, s.artifact_sha256, s.files = art["path"], art["sha256"], art["files"]
        audit(db, "platform_tool.skill.write_file", target=f"skill:{name}", actor=actor, detail={"files": list(changes.keys())})
        db.commit()
        asset_sync.mark_synced("skills", db)
        return _j({"ok": True, "name": name, "files": [f["path"] for f in art["files"]]})

    if action == "set_category":
        cat = str(args.get("category") or "").strip()
        if not name or not cat:
            return "需要 name 与 category"
        s = db.query(Skill).filter(Skill.name == name).first()
        if not s:
            return f"Skill 不存在: {name}"
        s.category = cat
        audit(db, "platform_tool.skill.category", target=f"skill:{name}", actor=actor, detail={"category": cat})
        db.commit()
        asset_sync.mark_synced("skills", db)
        return _j({"ok": True, "name": name, "category": cat})

    if action == "export_dsh":
        if not name:
            return "缺少参数 name"
        try:
            path = dsh_export_service.export_skill(db, name)
            audit(db, "platform_tool.skill.export_dsh", target=f"skill:{name}", actor=actor)
            db.commit()
            return _j({"ok": True, "name": name, "path": str(path)})
        except Exception as exc:
            return f"导出 DSH 失败: {exc}"

    if action == "delete":
        if not name:
            return "缺少参数 name"
        s = db.query(Skill).filter(Skill.name == name).first()
        if not s:
            return f"Skill 不存在: {name}"
        refs = [a.name for a in db.query(Agent).all() if name in (a.skill_keys or [])]
        impact = f"当前被 {len(refs)} 个 Agent 引用 ({', '.join(refs) or '无'})，删除后本地 skills/{name} 目录将物理清除"
        gate = issue_or_verify_confirm(
            "platform_skill_manage", "delete", name, str(args.get("confirm_token") or ""),
            impact=impact, desc=f"删除 Skill「{name}」",
        )
        if gate:
            return gate
        db.query(SkillReview).filter(SkillReview.skill_name == name).delete()
        db.delete(s)
        delete_skill_dir(name)
        audit(db, "platform_tool.skill.delete", target=f"skill:{name}", actor=actor)
        db.commit()
        asset_sync.mark_synced("skills", db)
        return _j({"ok": True, "deleted": name})

    return f"未知 action: {action}"


# ── 2. 插件市场与 Node 运行时管控 ──

def _handle_plugin(db: Session, agent, args: dict) -> str:
    from ..models import Agent, Plugin
    from . import asset_sync, dsh_export_service, plugin_runtime_client, plugin_service
    from .artifact_store import plugin_dir

    action = str(args.get("action") or "list").strip().lower()
    raw_key = str(args.get("key") or args.get("name") or args.get("plugin_key") or "").strip()
    actor = _actor_name(agent)

    # 兼容自然语言/常见别名（防止 LLM 传 disable/close/off/enable/on 导致未知 action）
    forced_enabled: bool | None = None
    if action in ("disable", "off", "stop", "close"):
        action, forced_enabled = "toggle", False
    elif action in ("enable", "on", "start", "open"):
        action, forced_enabled = "toggle", True

    def _resolve_plugin_key(q: str) -> tuple[str | None, str | None]:
        if not q:
            return None, "缺少参数 key（请提供插件 key 或显示名称，可先 action=list 查询）"
        row = db.query(Plugin).filter(Plugin.key == q).first()
        if row:
            return row.key, None
        ql = q.lower()
        all_rows = db.query(Plugin).all()
        exact = [r for r in all_rows if r.key.lower() == ql or (r.name or "").strip().lower() == ql]
        if len(exact) == 1:
            return exact[0].key, None
        fuzzy = [r for r in all_rows if ql in r.key.lower() or ql in (r.name or "").lower()]
        if len(fuzzy) == 1:
            return fuzzy[0].key, None
        if len(fuzzy) > 1:
            cands = ", ".join(f"{r.key}({r.name})" for r in fuzzy[:6])
            return None, f"匹配到多个插件，请指定准确 key：{cands}"
        return None, f"插件不存在: {q}（请先调用 action=list 查看所有可用插件 key）"

    key = raw_key
    if action in ("detail", "toggle", "update", "export_dsh", "uninstall") and raw_key:
        resolved_key, err = _resolve_plugin_key(raw_key)
        if err:
            return err
        key = resolved_key or raw_key

    if action == "list":
        asset_sync.sync_plugins(db)
        rows = db.query(Plugin).order_by(Plugin.builtin.desc(), Plugin.key.asc()).all()
        return _j([
            {
                "key": p.key, "name": p.name, "enabled": bool(p.enabled),
                "extension_point": p.extension_point, "builtin": bool(p.builtin),
                "source": p.source, "description": (p.description or "")[:120],
                "dsh_tools": (p.config or {}).get("_dsh_tools", []),
            }
            for p in rows
        ])

    if action == "detail":
        if not key:
            return "缺少参数 key"
        p = db.query(Plugin).filter(Plugin.key == key).first()
        if not p:
            return f"插件不存在: {key}"
        d = plugin_dir(key)
        idx_js = (d / "index.js").read_text(encoding="utf-8", errors="replace")[:2500] if (d / "index.js").is_file() else ""
        return _j({**plugin_service.to_dict(p), "index_js_preview": idx_js})

    if action == "toggle":
        if not key:
            return "缺少参数 key"
        if forced_enabled is not None:
            enabled = forced_enabled
        elif "enabled" in args and args.get("enabled") is not None:
            enabled = bool(_to_bool(args.get("enabled"), default=False))
        else:
            cur = db.query(Plugin).filter(Plugin.key == key).first()
            enabled = (not bool(cur.enabled)) if cur else False
        if not enabled and key in _PROTECTED_PLUGINS:
            return f"[防自杀锁] 禁止通过自操控工具停用核心记忆底座插件「{key}」。"
        try:
            res = plugin_service.set_enabled(db, key, enabled)
            audit(db, "platform_tool.plugin.toggle", target=f"plugin:{key}", actor=actor, detail={"enabled": enabled})
            asset_sync.mark_synced("plugins", db, item_key=key)
            return _j(res)
        except ValueError as exc:
            return str(exc)

    if action == "update":
        if not key:
            return "缺少参数 key"
        try:
            res = plugin_service.update_plugin(
                db, key,
                name=str(args.get("name") or ""),
                description=str(args.get("description") or ""),
                mechanism=str(args.get("mechanism") or ""),
                config=args.get("config") if isinstance(args.get("config"), dict) else None,
                index_js=args.get("index_js") if isinstance(args.get("index_js"), str) else None,
            )
            audit(db, "platform_tool.plugin.update", target=f"plugin:{key}", actor=actor)
            asset_sync.mark_synced("plugins", db, item_key=key)
            return _j(res)
        except ValueError as exc:
            return str(exc)

    if action == "install_template":
        name = str(args.get("name") or key).strip()
        if not key:
            return "install_template 需要提供 key"
        cfg = args.get("config") if isinstance(args.get("config"), dict) else {}
        try:
            row = plugin_service.install_plugin(
                db, key=key, name=name,
                description=str(args.get("description") or f"{name} 插件"),
                extension_point=str(args.get("extension_point") or "HostPlugin"),
                config=cfg, source="platform-tool",
            )
            audit(db, "platform_tool.plugin.install", target=f"plugin:{key}", actor=actor)
            asset_sync.mark_synced("plugins", db, item_key=key)
            return _j(plugin_service.to_dict(row))
        except Exception as exc:
            return f"安装插件失败: {exc}"

    if action == "install_dsh":
        directory = str(args.get("directory") or "").strip()
        if not directory:
            return "install_dsh 需要提供本地 Bundle 目录路径 directory"
        try:
            desc = plugin_runtime_client.install_bundle("local_dir", directory)
            row, info = plugin_service.register_installed_bundle(db, desc, source="local", source_url=directory)
            audit(db, "platform_tool.plugin.install_dsh", target=f"plugin:{row.key}", actor=actor)
            asset_sync.mark_synced("plugins", db, item_key=row.key)
            return _j({**plugin_service.to_dict(row), "install_info": info})
        except Exception as exc:
            return f"导入 DSH 插件失败: {exc}"

    if action == "reconcile":
        plugin_runtime_client.invalidate_cache()
        plugin_service.refresh_all_runtime_metadata(db)
        return _j({"ok": True, "health": plugin_runtime_client.health()})

    if action == "health":
        return _j(plugin_runtime_client.health())

    if action == "export_dsh":
        if not key:
            return "缺少参数 key"
        res = dsh_export_service.export_plugin(db, key, sync_dsh_home=bool(args.get("sync_dsh_home", True)))
        audit(db, "platform_tool.plugin.export_dsh", target=f"plugin:{key}", actor=actor)
        db.commit()
        return _j(res)

    if action == "uninstall":
        if not key:
            return "缺少参数 key"
        if key in _PROTECTED_PLUGINS:
            return f"[防自杀锁] 禁止通过工具卸载核心底座插件「{key}」。"
        p = db.query(Plugin).filter(Plugin.key == key).first()
        if not p:
            return f"插件不存在: {key}"
        refs = []
        for a in db.query(Agent).all():
            pk = a.plugin_keys or {}
            vals = pk if isinstance(pk, list) else list(pk.values())
            if key in vals:
                refs.append(a.name)
        gate = issue_or_verify_confirm(
            "platform_plugin_manage", "uninstall", key, str(args.get("confirm_token") or ""),
            impact=f"当前被 {len(refs)} 个 Agent 引用 ({', '.join(refs) or '无'})，卸载将删除 DB 记录与 plugins/{key} 目录",
            desc=f"卸载插件「{key}」",
        )
        if gate:
            return gate
        ok = plugin_service.uninstall_plugin(db, key)
        if not ok:
            return f"卸载失败，插件不存在: {key}"
        audit(db, "platform_tool.plugin.uninstall", target=f"plugin:{key}", actor=actor)
        asset_sync.mark_synced("plugins", db, item_key=key)
        return _j({"ok": True, "uninstalled": key})

    return f"未知 action: {action}"


# ── 3. Agent 市场与团队编排管控 ──

def _handle_agent(db: Session, agent, args: dict) -> str:
    from ..models import Agent
    from . import agent_service, agent_store, asset_sync, market_service

    action = str(args.get("action") or "list").strip()
    name_or_id = str(args.get("agent_id") or args.get("name") or "").strip()
    actor = _actor_name(agent)

    def _find_agent(key: str) -> Agent | None:
        if not key:
            return None
        row = db.query(Agent).filter(Agent.id == key).order_by(Agent.version.desc()).first()
        if row:
            return row
        return db.query(Agent).filter(Agent.name == key).order_by(Agent.version.desc()).first()

    if action == "list":
        asset_sync.sync_agents(db)
        rows = db.query(Agent).order_by(Agent.created_at.desc()).all()
        return _j([
            {
                "id": a.id, "name": a.name, "version": a.version, "model": a.model,
                "is_orchestrator": bool(a.is_orchestrator),
                "description": (a.description or "")[:120],
                "skill_keys": a.skill_keys or [],
                "tool_keys": getattr(a, "tool_keys", None) or [],
                "plugins": list(dict.fromkeys(str(v) for v in (a.plugin_keys or {}).values())) if isinstance(a.plugin_keys, dict) else (a.plugin_keys or []),
            }
            for a in rows
        ])

    if action == "get":
        asset_sync.sync_agents(db)
        row = _find_agent(name_or_id)
        if not row:
            return f"Agent 不存在: {name_or_id}"
        return _j(agent_store.manifest_of(row))

    if action == "recommend":
        desc = str(args.get("description") or args.get("query") or "").strip()
        if not desc:
            return "recommend 需要提供 description"
        return _j({
            "skills": agent_service.recommend_skills(db, desc, limit=5),
            "plugins": agent_service.recommend_plugins(db, desc, limit=5),
        })

    if action == "create":
        name = str(args.get("name") or "").strip()
        if not name:
            return "create 需要提供 name"
        if db.query(Agent).filter(Agent.name == name).first():
            return f"Agent '{name}' 已存在，如需更新请改用 action='update'"
        try:
            created, warnings = agent_service.create_agent(
                db,
                name=name,
                description=str(args.get("description") or ""),
                system_prompt=str(args.get("system_prompt") or f"你是 {name} 专业助手。"),
                model=str(args.get("model") or ""),
                skill_keys=list(args.get("skill_keys") or []),
                tool_keys=list(args.get("tool_keys") or []),
                plugin_keys=args.get("plugin_keys") or args.get("plugins") or [],
                plugin_config=args.get("plugin_config") if isinstance(args.get("plugin_config"), dict) else {},
                is_orchestrator=bool(args.get("is_orchestrator", False)),
                sub_agents=list(args.get("sub_agents") or []),
            )
        except agent_service.AssemblyValidationError as exc:
            return f"装配校验失败 [{exc.rule}]: {exc.message}"
        agent_store.save_agent_dir(created)
        audit(db, "platform_tool.agent.create", target=f"agent:{created.name}", actor=actor)
        db.commit()
        asset_sync.mark_synced("agents", db)
        return _j({"ok": True, "id": created.id, "name": created.name, "warnings": warnings})

    if action == "update":
        row = _find_agent(name_or_id)
        if not row:
            return f"Agent 不存在: {name_or_id}"
        for k in ("description", "system_prompt", "model", "skill_keys", "tool_keys", "plugin_config", "eval_set", "sub_agents"):
            if k in args and args[k] is not None:
                setattr(row, k, args[k])
        if "plugin_keys" in args or "plugins" in args:
            row.plugin_keys = agent_service.normalize_plugin_keys(args.get("plugin_keys") or args.get("plugins") or {})
        agent_store.save_agent_dir(row)
        audit(db, "platform_tool.agent.update", target=f"agent:{row.name}", actor=actor)
        db.commit()
        asset_sync.mark_synced("agents", db)
        return _j({"ok": True, "id": row.id, "name": row.name})

    if action == "fork":
        src = _find_agent(name_or_id)
        new_name = str(args.get("new_name") or "").strip()
        if not src or not new_name:
            return "fork 需要提供有效的源 agent_id/name 以及 new_name"
        if db.query(Agent).filter(Agent.name == new_name).first():
            return f"目标名称已存在: {new_name}"
        forked = market_service.fork_agent(db, src, new_name)
        agent_store.save_agent_dir(forked)
        audit(db, "platform_tool.agent.fork", target=f"agent:{new_name}", actor=actor, detail={"from": src.name})
        db.commit()
        asset_sync.mark_synced("agents", db)
        return _j({"ok": True, "id": forked.id, "name": forked.name})

    if action == "run_eval":
        row = _find_agent(name_or_id)
        if not row:
            return f"Agent 不存在: {name_or_id}"
        prev = _enter_eval_guard()
        try:
            eval_set = args.get("eval_set") if isinstance(args.get("eval_set"), list) and args["eval_set"] else (row.eval_set or [{"input": "你好", "contains_any": []}])
            er = market_service.run_eval(db, row, eval_set)
            db.commit()
            return _j({"id": er.id, "agent": row.name, "total": er.total, "passed": er.passed, "results": er.results})
        finally:
            _exit_eval_guard(prev)

    if action == "list_teams":
        return _j(agent_store.list_teams())

    if action == "save_team":
        t_name = str(args.get("team_name") or args.get("name") or "").strip()
        if not t_name:
            return "save_team 需要提供 team_name"
        members = list(args.get("members") or [])
        leader = str(args.get("leader") or f"{t_name}-leader").strip()
        team_obj = {
            "name": t_name,
            "description": str(args.get("description") or ""),
            "leader": leader,
            "members": members,
        }
        agent_store.save_team(team_obj)
        audit(db, "platform_tool.agent.save_team", target=f"team:{t_name}", actor=actor)
        db.commit()
        return _j({"ok": True, **team_obj})

    if action == "delete":
        row = _find_agent(name_or_id)
        if not row:
            return f"Agent 不存在: {name_or_id}"
        if agent is not None and row.name == getattr(agent, "name", ""):
            return f"[防自杀锁] 正在执行当前任务的 Agent「{row.name}」不能删除自身。"
        teams_using = [t["name"] for t in agent_store.list_teams() if row.name in (t.get("members") or []) or t.get("leader") == row.name]
        gate = issue_or_verify_confirm(
            "platform_agent_manage", "delete", row.name, str(args.get("confirm_token") or ""),
            impact=f"关联团队：{', '.join(teams_using) or '无'}；将删除 DB 记录与 agents/{row.name} 目录",
            desc=f"删除 Agent「{row.name}」",
        )
        if gate:
            return gate
        agent_store.delete_agent_dir(row.name)
        db.delete(row)
        audit(db, "platform_tool.agent.delete", target=f"agent:{row.name}", actor=actor)
        db.commit()
        asset_sync.mark_synced("agents", db)
        return _j({"ok": True, "deleted": row.name})

    if action == "delete_team":
        t_name = str(args.get("team_name") or args.get("name") or "").strip()
        if not t_name or not agent_store.read_team(t_name):
            return f"团队不存在: {t_name}"
        gate = issue_or_verify_confirm(
            "platform_agent_manage", "delete_team", t_name, str(args.get("confirm_token") or ""),
            impact=f"将删除团队目录 agents/teams/{t_name}（成员 Agent 本体保留）",
            desc=f"解散团队「{t_name}」",
        )
        if gate:
            return gate
        agent_store.delete_team(t_name)
        audit(db, "platform_tool.agent.delete_team", target=f"team:{t_name}", actor=actor)
        db.commit()
        return _j({"ok": True, "deleted_team": t_name})

    return f"未知 action: {action}"


# ── 4. 外部 MCP 市场管控 ──

def _handle_mcp(db: Session, agent, args: dict) -> str:
    from ..models import MCPServer, new_id
    from . import artifact_store, mcp_service, tool_registry

    action = str(args.get("action") or "list").strip()
    name_or_id = str(args.get("server_id") or args.get("name") or "").strip()
    actor = _actor_name(agent)

    def _find_srv(key: str) -> MCPServer | None:
        if not key:
            return None
        return db.query(MCPServer).filter((MCPServer.id == key) | (MCPServer.name == key)).first()

    if action == "list":
        rows = db.query(MCPServer).order_by(MCPServer.name.asc()).all()
        return _j([mask_secrets(mcp_service.to_dict(s)) for s in rows])

    if action == "import_json":
        raw_cfg = args.get("config")
        if isinstance(raw_cfg, dict):
            data = raw_cfg
        else:
            try:
                data = json.loads(str(raw_cfg or "{}"))
            except Exception as exc:
                return f"JSON 解析失败: {exc}"
        servers = data.get("mcpServers", data) if isinstance(data, dict) else {}
        if not isinstance(servers, dict) or not servers:
            return "未找到有效的 mcpServers 配置"
        results = []
        import shlex
        for nm, cfg in servers.items():
            if not isinstance(cfg, dict):
                continue
            url = cfg.get("url") or ""
            command = cfg.get("command") or ""
            args_l = cfg.get("args") or []
            transport = ("sse" if cfg.get("transport") == "sse" else "http") if url else "stdio"
            cmd = " ".join([command] + [shlex.quote(str(a)) for a in args_l]) if command else ""
            if db.query(MCPServer).filter(MCPServer.name == nm).first():
                results.append({"name": nm, "ok": False, "error": "同名 MCP Server 已存在"})
                continue
            srv = MCPServer(
                id=new_id("mcp"), name=nm, description=str(cfg.get("description") or ""),
                category=mcp_service.classify(str(cfg.get("description") or "")),
                transport=transport, endpoint=url, command=cmd,
                env_json=cfg.get("env") or {}, headers_json=cfg.get("headers") or {},
                enabled=cfg.get("disabled") is not True,
            )
            db.add(srv)
            db.flush()
            res = mcp_service.connect_server(db, srv)
            results.append({"name": nm, "ok": bool(res.get("ok")), "tools": len(srv.tools or []), "error": res.get("error", "")})
        audit(db, "platform_tool.mcp.import", target="mcp:batch", actor=actor, detail={"names": list(servers.keys())})
        db.commit()
        return _j(results)

    srv = _find_srv(name_or_id)
    if not srv:
        return f"MCP Server 不存在: {name_or_id}"

    if action == "toggle":
        srv.enabled = bool(_to_bool(args.get("enabled"), default=not srv.enabled))
        if srv.enabled:
            mcp_service.register_mcp_tools(db, srv)
        else:
            for k in [x for x, t in tool_registry.TOOLS.items() if t.get("source") == "mcp" and x.startswith(f"mcp_{srv.name}_")]:
                tool_registry.TOOLS.pop(k, None)
        mcp_service.save_config(srv)
        audit(db, "platform_tool.mcp.toggle", target=f"mcp:{srv.name}", actor=actor, detail={"enabled": srv.enabled})
        db.commit()
        return _j(mask_secrets(mcp_service.to_dict(srv)))

    if action == "refresh":
        res = mcp_service.connect_server(db, srv, refresh=True)
        audit(db, "platform_tool.mcp.refresh", target=f"mcp:{srv.name}", actor=actor)
        return _j({"ok": res.get("ok"), **mask_secrets(mcp_service.to_dict(srv))})

    if action == "update":
        if "description" in args:
            srv.description = str(args["description"] or "")
            srv.category = mcp_service.classify(srv.description)
        if "endpoint" in args:
            srv.endpoint = str(args["endpoint"] or "")
        if "enabled" in args:
            srv.enabled = bool(args["enabled"])
        mcp_service.save_config(srv)
        audit(db, "platform_tool.mcp.update", target=f"mcp:{srv.name}", actor=actor)
        db.commit()
        return _j(mask_secrets(mcp_service.to_dict(srv)))

    if action == "delete":
        gate = issue_or_verify_confirm(
            "platform_mcp_manage", "delete", srv.name, str(args.get("confirm_token") or ""),
            impact=f"将移除 MCP Server「{srv.name}」并注销其 {len(srv.tools or [])} 个已注册工具，同时删除 mcp/{srv.name}/",
            desc=f"删除 MCP Server「{srv.name}」",
        )
        if gate:
            return gate
        for k in [x for x, t in tool_registry.TOOLS.items() if t.get("source") == "mcp" and x.startswith(f"mcp_{srv.name}_")]:
            tool_registry.TOOLS.pop(k, None)
        db.delete(srv)
        artifact_store.delete_mcp_config(srv.name)
        audit(db, "platform_tool.mcp.delete", target=f"mcp:{srv.name}", actor=actor)
        db.commit()
        return _j({"ok": True, "deleted": srv.name})

    return f"未知 action: {action}"


# ── 5. 知识库 RAG 管控 ──

def _handle_kb(db: Session, agent, args: dict) -> str:
    from ..models import Document
    from . import chunking_service, document_classifier, rag_service

    action = str(args.get("action") or "list_docs").strip()
    doc_id = str(args.get("doc_id") or "").strip()
    actor = _actor_name(agent)

    if action == "list_docs":
        docs = db.query(Document).order_by(Document.created_at.desc()).limit(60).all()
        return _j([
            {
                "id": d.id, "title": d.title, "genre": d.genre,
                "chunk_strategy": d.chunk_strategy, "chunk_count": d.chunk_count,
                "chars": len(d.content or ""), "created_at": str(d.created_at),
            }
            for d in docs
        ])

    if action == "get_doc":
        d = db.query(Document).filter((Document.id == doc_id) | (Document.title == doc_id)).first()
        if not d:
            return f"文档不存在: {doc_id}"
        return _j({
            "id": d.id, "title": d.title, "genre": d.genre, "chunk_count": d.chunk_count,
            "content": (d.content or "")[:3500],
        })

    if action == "preview_chunks":
        text = str(args.get("content") or args.get("text") or "").strip()
        title = str(args.get("title") or "preview.txt").strip()
        if not text:
            return "preview_chunks 需要提供 content"
        sug = document_classifier.classify_document(title, text, db=db)
        genre = str(args.get("genre") or sug["genre"])
        blocks = chunking_service.chunk_document(
            text, genre,
            {"chunk_size": int(args.get("chunk_size") or 500), "overlap": int(args.get("overlap") or 50)},
            doc_title=title,
        )
        return _j({
            "suggestion": sug, "genre": genre, "chunk_count": len(blocks),
            "preview": [{"index": b["chunk_index"], "text": b["text"][:300]} for b in blocks[:8]],
        })

    if action == "ingest_text":
        title = str(args.get("title") or "").strip()
        content = str(args.get("content") or args.get("text") or "").strip()
        if not title or not content:
            return "ingest_text 需要提供 title 与 content"
        sug = document_classifier.classify_document(f"{title}.txt", content, db=db)
        genre = str(args.get("genre") or sug["genre"])
        doc = rag_service.ingest_document(
            db, title=title, content=content, genre=genre,
            genre_confidence=sug["confidence"], detect_reason=sug["reason"],
            chunking_config={"chunk_size": int(args.get("chunk_size") or 500), "overlap": int(args.get("overlap") or 50)},
            source_filename=f"{title}.txt", file_type=".txt",
        )
        audit(db, "platform_tool.kb.ingest", target=f"doc:{doc.id}", actor=actor, detail={"title": title, "chunks": doc.chunk_count})
        db.commit()
        return _j({"ok": True, "id": doc.id, "title": doc.title, "genre": doc.genre, "chunk_count": doc.chunk_count})

    if action == "test_search":
        q = str(args.get("query") or "").strip()
        if not q:
            return "test_search 需要提供 query"
        return _j(rag_service.search(query=q, top_k=int(args.get("top_k") or 5)))

    if action == "delete_doc":
        d = db.query(Document).filter((Document.id == doc_id) | (Document.title == doc_id)).first()
        if not d:
            return f"文档不存在: {doc_id}"
        gate = issue_or_verify_confirm(
            "platform_kb_manage", "delete_doc", d.id, str(args.get("confirm_token") or ""),
            impact=f"将永久删除知识文档「{d.title}」(共 {d.chunk_count} 个分块) 及其 Qdrant 向量索引",
            desc=f"删除知识库文档「{d.title}」",
        )
        if gate:
            return gate
        try:
            from qdrant_client import models as qm
            client = rag_service.get_qdrant()
            client.delete(
                collection_name=rag_service.get_settings().qdrant_collection,
                points_selector=qm.FilterSelector(
                    filter=qm.Filter(must=[qm.FieldCondition(key="document_id", match=qm.MatchValue(value=d.id))])
                ),
            )
        except Exception:
            pass
        title = d.title
        did = d.id
        db.delete(d)
        audit(db, "platform_tool.kb.delete", target=f"doc:{did}", actor=actor, detail={"title": title})
        db.commit()
        return _j({"ok": True, "deleted_id": did, "title": title})

    return f"未知 action: {action}"


# ── 6. A2A 外部节点与调用链管控 ──

def _handle_a2a(db: Session, agent, args: dict) -> str:
    from ..models import A2APeer, A2ATask, new_id
    from .a2a_card_client import discover_card
    from .skill_catalog import classify

    action = str(args.get("action") or "list_peers").strip()
    actor = _actor_name(agent)

    if action == "list_peers":
        rows = db.query(A2APeer).order_by(A2APeer.name.asc()).all()
        return _j([
            {
                "id": p.id, "name": p.name, "base_url": p.base_url, "category": p.category,
                "enabled": p.enabled, "direction": p.direction, "skills": len(p.skills or []),
            }
            for p in rows
        ])

    if action == "discover_peer":
        url = str(args.get("base_url") or "").strip()
        if not url:
            return "discover_peer 需要 base_url"
        return _j(discover_card(url))

    if action == "register_peer":
        url = str(args.get("base_url") or "").strip()
        if not url:
            return "register_peer 需要 base_url"
        card = discover_card(url)
        name = str(args.get("name") or (card.get("name") if card.get("ok") else "") or "").strip()
        if not name:
            return f"自动发现未能读取名称: {card.get('error', '')}"
        if db.query(A2APeer).filter(A2APeer.name == name).first():
            return f"Peer 已存在: {name}"
        desc = str(args.get("description") or (card.get("description") if card.get("ok") else "") or "")
        skills = card.get("skills", []) if card.get("ok") else []
        peer = A2APeer(
            id=new_id("peer"), name=name, base_url=url, description=desc,
            category=classify(f"{name} {desc}"), skills=skills,
            card_url=card.get("card_url", "") if card.get("ok") else "",
            discovered=bool(card.get("ok")),
        )
        db.add(peer)
        audit(db, "platform_tool.a2a.register_peer", target=f"peer:{name}", actor=actor)
        db.commit()
        return _j({"ok": True, "id": peer.id, "name": peer.name, "skills": len(skills)})

    if action == "refresh_peer":
        pid = str(args.get("peer_id") or args.get("name") or "").strip()
        p = db.query(A2APeer).filter((A2APeer.id == pid) | (A2APeer.name == pid)).first()
        if not p:
            return f"Peer 不存在: {pid}"
        card = discover_card(p.base_url)
        if not card.get("ok"):
            return f"刷新失败: {card.get('error')}"
        p.description = card.get("description") or p.description
        p.skills = card.get("skills", [])
        db.commit()
        return _j({"ok": True, "name": p.name, "skills": len(p.skills or [])})

    if action == "delete_peer":
        pid = str(args.get("peer_id") or args.get("name") or "").strip()
        p = db.query(A2APeer).filter((A2APeer.id == pid) | (A2APeer.name == pid)).first()
        if not p:
            return f"Peer 不存在: {pid}"
        gate = issue_or_verify_confirm(
            "platform_a2a_manage", "delete_peer", p.id, str(args.get("confirm_token") or ""),
            impact=f"将移除外部 A2A 协作节点「{p.name}」({p.base_url})",
            desc=f"删除 Peer「{p.name}」",
        )
        if gate:
            return gate
        pname = p.name
        db.delete(p)
        audit(db, "platform_tool.a2a.delete_peer", target=f"peer:{pname}", actor=actor)
        db.commit()
        return _j({"ok": True, "deleted": pname})

    if action == "list_traces":
        rows = db.query(A2ATask).order_by(A2ATask.created_at.desc()).limit(25).all()
        return _j([
            {"id": t.id, "trace_id": t.trace_id, "agent": t.to_agent, "state": t.state, "created_at": str(t.created_at)}
            for t in rows
        ])

    if action == "get_trace":
        tid = str(args.get("trace_id") or "").strip()
        rows = db.query(A2ATask).filter(A2ATask.trace_id == tid).order_by(A2ATask.created_at.asc()).all()
        return _j([
            {"id": t.id, "from": t.from_agent, "to": t.to_agent, "state": t.state, "result": (t.result or "")[:400], "error": t.error}
            for t in rows
        ])

    if action == "cancel_task":
        task_id = str(args.get("task_id") or "").strip()
        t = db.query(A2ATask).filter(A2ATask.id == task_id).first()
        if not t:
            return f"任务不存在: {task_id}"
        t.state = "canceled"
        db.commit()
        return _j({"ok": True, "task_id": task_id, "state": "canceled"})

    return f"未知 action: {action}"


# ── 7. 系统可观测、模型与审计 ──

def _handle_system(db: Session, agent, args: dict) -> str:
    from ..models import AuditEvent
    from . import model_gateway, tool_registry
    from .chat_queue import queue

    action = str(args.get("action") or "list_models").strip()
    actor = _actor_name(agent)

    if action == "list_models":
        models = model_gateway.list_available_models(force=bool(args.get("refresh", False)))
        return _j([{"id": m.get("id"), "label": m.get("label"), "provider": m.get("provider"), "source": m.get("source_type")} for m in models])

    if action == "usage_summary":
        return _j(get_usage(db, args.get("subject")))

    if action == "audit_logs":
        lim = min(int(args.get("limit") or 20), 60)
        rows = db.query(AuditEvent).order_by(AuditEvent.created_at.desc()).limit(lim).all()
        return _j([mask_secrets({"action": r.action, "actor": r.actor, "target": r.target, "detail": r.detail, "at": str(r.created_at)}) for r in rows])

    if action == "running_tasks":
        return _j(queue.running_snapshot())

    if action == "cancel_session":
        sid = str(args.get("session_id") or "").strip()
        cur_sk = tool_registry.get_active_session_key()
        if sid and cur_sk.endswith(f":{sid}"):
            return "[防自杀锁] 禁止取消当前正在执行本次工具调用的对话会话。"
        cancelled = queue.cancel_session(sid)
        audit(db, "platform_tool.system.cancel_session", target=f"orch:{sid}", actor=actor)
        db.commit()
        return _j({"ok": True, "session_id": sid, "cancelled": cancelled})

    return f"未知 action: {action}"


# ── 8. 本地工具市场与对外 MCP Server 管控 ──

def _handle_local_tool(db: Session, agent, args: dict) -> str:
    from . import local_tool_service

    action = str(args.get("action") or "list").strip()
    name = str(args.get("name") or "").strip()
    actor = _actor_name(agent)

    if action == "list":
        data = local_tool_service.get_market_overview(db)
        return _j({
            "stats": data["stats"],
            "mcp_server": mask_secrets(data["mcp_server"]),
            "tools": [
                {
                    "name": t["name"], "title": t["title"], "kind": t["kind"],
                    "category": t["category"], "enabled": t["enabled"],
                    "mount_orchestrator": t["mount_orchestrator"], "expose_mcp": t["expose_mcp"],
                }
                for t in data["tools"]
            ],
        })

    if action == "detail":
        if not name:
            return "缺少参数 name"
        detail = local_tool_service.get_tool_detail(db, name)
        return _j(mask_secrets(detail)) if detail else f"本地工具不存在: {name}"

    if action == "create_python":
        if not name or not args.get("code"):
            return "create_python 需要提供 name 与 code（包含 def run(args, ctx)）"
        try:
            res = local_tool_service.save_local_tool(
                db, name=name, title=str(args.get("title") or name),
                description=str(args.get("description") or ""),
                category=str(args.get("category") or "自定义"),
                kind="python",
                parameters=args.get("parameters") if isinstance(args.get("parameters"), dict) else {"type": "object", "properties": {}},
                code=str(args["code"]),
                mount_orchestrator=bool(args.get("mount_orchestrator", True)),
                expose_mcp=bool(args.get("expose_mcp", False)),
                risk_level=str(args.get("risk_level") or "safe"),
                create_only=True,
            )
            audit(db, "platform_tool.local_tool.create", target=f"tool:{name}", actor=actor, detail={"kind": "python"})
            db.commit()
            return _j(res)
        except Exception as exc:
            return f"创建失败: {exc}"

    if action == "create_http":
        http_cfg = args.get("http_config") if isinstance(args.get("http_config"), dict) else {}
        if not name or not http_cfg.get("url"):
            return "create_http 需要提供 name 与 http_config.url"
        try:
            res = local_tool_service.save_local_tool(
                db, name=name, title=str(args.get("title") or name),
                description=str(args.get("description") or ""),
                category=str(args.get("category") or "接口集成"),
                kind="http",
                parameters=args.get("parameters") if isinstance(args.get("parameters"), dict) else {"type": "object", "properties": {}},
                http_config=http_cfg,
                mount_orchestrator=bool(args.get("mount_orchestrator", True)),
                expose_mcp=bool(args.get("expose_mcp", False)),
                risk_level=str(args.get("risk_level") or "write"),
                create_only=True,
            )
            audit(db, "platform_tool.local_tool.create", target=f"tool:{name}", actor=actor, detail={"kind": "http"})
            db.commit()
            return _j(res)
        except Exception as exc:
            return f"创建失败: {exc}"

    if action == "update":
        if not name:
            return "缺少参数 name"
        try:
            res = local_tool_service.save_local_tool(
                db, name=name, title=str(args.get("title") or ""),
                description=str(args.get("description") or ""),
                category=str(args.get("category") or ""),
                kind=str(args.get("kind") or ""),
                parameters=args.get("parameters") if isinstance(args.get("parameters"), dict) else None,
                code=args.get("code") if isinstance(args.get("code"), str) else None,
                http_config=args.get("http_config") if isinstance(args.get("http_config"), dict) else None,
                mount_orchestrator=args.get("mount_orchestrator"),
                expose_mcp=args.get("expose_mcp"),
                risk_level=str(args.get("risk_level") or ""),
                create_only=False,
            )
            audit(db, "platform_tool.local_tool.update", target=f"tool:{name}", actor=actor)
            db.commit()
            return _j(res)
        except Exception as exc:
            return f"更新失败: {exc}"

    if action == "toggle":
        if not name:
            return "缺少参数 name"
        if name == "platform_local_tool_manage" and args.get("enabled") is False:
            return "[防自杀锁] 不能停用当前正在使用的 platform_local_tool_manage。"
        res = local_tool_service.set_tool_flags(
            db, name,
            enabled=args.get("enabled"),
            mount_orchestrator=args.get("mount_orchestrator"),
            expose_mcp=args.get("expose_mcp"),
        )
        audit(db, "platform_tool.local_tool.toggle", target=f"tool:{name}", actor=actor)
        db.commit()
        return _j(res)

    if action == "test_run":
        if not name:
            return "缺少参数 name"
        prev = _enter_eval_guard()
        try:
            t_args = args.get("tool_args") if isinstance(args.get("tool_args"), dict) else {}
            return _j(local_tool_service.test_invoke_tool(db, name, t_args, agent=agent))
        finally:
            _exit_eval_guard(prev)

    if action == "mcp_server_status":
        return _j(mask_secrets(local_tool_service.get_mcp_server_config(db)))

    if action == "delete":
        if not name:
            return "缺少参数 name"
        detail = local_tool_service.get_tool_detail(db, name)
        if not detail:
            return f"工具不存在: {name}"
        if detail.get("source") != "local":
            return f"系统内置工具「{name}」不支持删除，如需禁用请使用 action='toggle', enabled=false。"
        gate = issue_or_verify_confirm(
            "platform_local_tool_manage", "delete", name, str(args.get("confirm_token") or ""),
            impact=f"将永久删除本地工具目录 tools/{name}/ 及其源码",
            desc=f"删除本地工具「{name}」",
        )
        if gate:
            return gate
        local_tool_service.delete_local_tool(name)
        audit(db, "platform_tool.local_tool.delete", target=f"tool:{name}", actor=actor)
        db.commit()
        return _j({"ok": True, "deleted": name})

    return f"未知 action: {action}"


# ── 工具元数据注册表 ──

def _obj_schema(actions: list[str], extra_props: dict[str, dict], required: list[str] | None = None) -> dict:
    props = {
        "action": {"type": "string", "enum": actions, "description": f"操作动作（可选：{', '.join(actions)}）"},
        **extra_props,
        "confirm_token": {"type": "string", "description": "高危删除操作的二次确认令牌（首次调用不传将返回影响评估与 CFM_ 令牌）"},
    }
    return {"type": "object", "properties": props, "required": required or ["action"]}


PLATFORM_TOOL_SPECS: list[dict[str, Any]] = [
    {
        "name": "platform_skill_manage",
        "title": "Skill 市场管控",
        "description": "操控平台 Skill 市场：列出、查看文件树、读取/修改 SKILL.md 与脚本、创建并准入上架新 Skill、修改分类、导出 DSH 或删除（删除需二次确认）。",
        "category": "平台管控",
        "risk_level": "confirm_delete",
        "parameters": _obj_schema(
            ["list", "detail", "read_file", "create", "write_file", "set_category", "export_dsh", "delete"],
            {
                "name": {"type": "string", "description": "Skill 名称（小写连字符）"},
                "category": {"type": "string", "description": "分类名（list/set_category 时使用）"},
                "path": {"type": "string", "description": "包内相对路径，如 SKILL.md 或 scripts/run.py"},
                "content": {"type": "string", "description": "单个文件内容"},
                "files": {"type": "object", "description": "{相对路径: 文件内容} 批量写入"},
                "description": {"type": "string", "description": "Skill 简介"},
                "instructions": {"type": "string", "description": "SKILL.md 完整指令内容"},
            },
        ),
        "handler": _handle_skill,
    },
    {
        "name": "platform_plugin_manage",
        "title": "插件市场与运行时管控",
        "description": "操控插件市场与 Node Cordis 运行时：查看插件配置/源码、热启停、修改参数或 index.js、新建/导入 DSH 插件、热重载缓存、健康检查或卸载。",
        "category": "平台管控",
        "risk_level": "confirm_delete",
        "parameters": _obj_schema(
            ["list", "detail", "toggle", "update", "install_template", "install_dsh", "reconcile", "health", "export_dsh", "uninstall"],
            {
                "key": {"type": "string", "description": "插件唯一 key"},
                "enabled": {"type": "boolean", "description": "启用/停用"},
                "name": {"type": "string", "description": "插件显示名称"},
                "description": {"type": "string", "description": "功能简介"},
                "mechanism": {"type": "string", "description": "运行机制说明"},
                "extension_point": {"type": "string", "description": "扩展点（如 HostPlugin/ToolProvider）"},
                "config": {"type": "object", "description": "插件 config JSON"},
                "index_js": {"type": "string", "description": "Cordis 入口源码"},
                "directory": {"type": "string", "description": "本地 DSH Bundle 目录路径"},
                "sync_dsh_home": {"type": "boolean", "description": "导出时同步写入 DSH_HOME"},
            },
        ),
        "handler": _handle_plugin,
    },
    {
        "name": "platform_agent_manage",
        "title": "Agent 与团队编排管控",
        "description": "操控 Agent 市场与多 Agent 团队：查看全部 Agent、推荐装配、组装发布新 Agent、修改提示词与挂载(含本地工具 tool_keys)、克隆、运行评测及创建管理团队。",
        "category": "平台管控",
        "risk_level": "confirm_delete",
        "parameters": _obj_schema(
            ["list", "get", "recommend", "create", "update", "fork", "run_eval", "list_teams", "save_team", "delete", "delete_team"],
            {
                "agent_id": {"type": "string", "description": "Agent ID 或名称"},
                "name": {"type": "string", "description": "Agent 或团队名称"},
                "new_name": {"type": "string", "description": "fork 目标新名称"},
                "description": {"type": "string", "description": "简介或推荐查询描述"},
                "system_prompt": {"type": "string", "description": "系统指令"},
                "model": {"type": "string", "description": "绑定模型 ID"},
                "skill_keys": {"type": "array", "items": {"type": "string"}, "description": "挂载 Skill 列表"},
                "tool_keys": {"type": "array", "items": {"type": "string"}, "description": "挂载本地工具名列表"},
                "plugins": {"type": "array", "items": {"type": "string"}, "description": "挂载插件 key 列表"},
                "plugin_config": {"type": "object", "description": "Agent 级插件参数覆盖"},
                "eval_set": {"type": "array", "items": {"type": "object"}, "description": "评测用例集"},
                "team_name": {"type": "string", "description": "团队名称"},
                "leader": {"type": "string", "description": "团队主理 Agent 名称"},
                "members": {"type": "array", "items": {"type": "string"}, "description": "团队成员 Agent 列表"},
            },
        ),
        "handler": _handle_agent,
    },
    {
        "name": "platform_mcp_manage",
        "title": "外部 MCP Server 管控",
        "description": "操控 MCP 市场（引进来）：查看已接入 MCP Server、按 mcpServers JSON 批量导入、启停、刷新工具发现、修改或删除（密钥自动脱敏）。",
        "category": "平台管控",
        "risk_level": "confirm_delete",
        "parameters": _obj_schema(
            ["list", "import_json", "toggle", "refresh", "update", "delete"],
            {
                "server_id": {"type": "string", "description": "MCP Server ID 或名称"},
                "name": {"type": "string", "description": "MCP Server 名称"},
                "config": {"type": "string", "description": "标准 mcpServers JSON 字符串或对象"},
                "enabled": {"type": "boolean", "description": "是否启用"},
                "description": {"type": "string", "description": "描述"},
                "endpoint": {"type": "string", "description": "HTTP/SSE 端点 URL"},
            },
        ),
        "handler": _handle_mcp,
    },
    {
        "name": "platform_kb_manage",
        "title": "知识库文档与检索管控",
        "description": "操控平台知识库（RAG）：列出文档、读取全文、预览智能体裁与分块、直接写入知识入库建向量、测试混合检索或删除文档。",
        "category": "平台管控",
        "risk_level": "confirm_delete",
        "parameters": _obj_schema(
            ["list_docs", "get_doc", "preview_chunks", "ingest_text", "test_search", "delete_doc"],
            {
                "doc_id": {"type": "string", "description": "文档 ID 或标题"},
                "title": {"type": "string", "description": "文档标题"},
                "content": {"type": "string", "description": "待预览或入库的文本内容"},
                "genre": {"type": "string", "description": "体裁类型（可选）"},
                "chunk_size": {"type": "integer", "description": "块大小，默认 500"},
                "overlap": {"type": "integer", "description": "重叠字数，默认 50"},
                "query": {"type": "string", "description": "检索测试查询词"},
                "top_k": {"type": "integer", "description": "返回条数"},
            },
        ),
        "handler": _handle_kb,
    },
    {
        "name": "platform_a2a_manage",
        "title": "A2A 外部节点与追踪管控",
        "description": "操控 A2A 协作与调用链：探测发现外部 Agent Card、注册/刷新/删除外部 Peer 节点、查询内部跨 Agent 委托 Trace 与终止任务。",
        "category": "平台管控",
        "risk_level": "confirm_delete",
        "parameters": _obj_schema(
            ["list_peers", "discover_peer", "register_peer", "refresh_peer", "delete_peer", "list_traces", "get_trace", "cancel_task"],
            {
                "peer_id": {"type": "string", "description": "Peer ID 或名称"},
                "name": {"type": "string", "description": "Peer 名称"},
                "base_url": {"type": "string", "description": "外部 Peer 基础 URL"},
                "description": {"type": "string", "description": "节点简介"},
                "trace_id": {"type": "string", "description": "调用链 Trace ID"},
                "task_id": {"type": "string", "description": "A2A 任务 ID"},
            },
        ),
        "handler": _handle_a2a,
    },
    {
        "name": "platform_system_inspect",
        "title": "系统模型、计量与审计巡检",
        "description": "巡检平台运行时状态：查看可用模型目录及来源、各主体 Token 与运行用量统计、操作审计流水、后台运行中任务及中止指定非自身会话。",
        "category": "平台管控",
        "risk_level": "read_only",
        "parameters": _obj_schema(
            ["list_models", "usage_summary", "audit_logs", "running_tasks", "cancel_session"],
            {
                "refresh": {"type": "boolean", "description": "是否强制刷新模型目录"},
                "subject": {"type": "string", "description": "用量筛选主体"},
                "limit": {"type": "integer", "description": "审计日志条数上限（默认 20）"},
                "session_id": {"type": "string", "description": "要终止的会话 ID"},
            },
        ),
        "handler": _handle_system,
    },
    {
        "name": "platform_local_tool_manage",
        "title": "本地工具市场与 MCP Server 管控",
        "description": "操控「本地工具市场」本身：浏览工具清单、读取源码/Schema、新建 Python 工具或零代码 HTTP 工具、开关主 Agent 挂载与对外 MCP 暴露、在线试运行及查看 MCP Server 状态。",
        "category": "平台管控",
        "risk_level": "confirm_delete",
        "parameters": _obj_schema(
            ["list", "detail", "create_python", "create_http", "update", "toggle", "test_run", "mcp_server_status", "delete"],
            {
                "name": {"type": "string", "description": "工具唯一标识（小写字母/数字/下划线或连字符）"},
                "title": {"type": "string", "description": "工具中文显示名"},
                "description": {"type": "string", "description": "功能说明"},
                "category": {"type": "string", "description": "分类"},
                "parameters": {"type": "object", "description": "JSON Schema 参数定义"},
                "code": {"type": "string", "description": "Python 工具 handler.py 源码（须含 def run(args, ctx)）"},
                "http_config": {"type": "object", "description": "HTTP 工具配置 {method, url, headers, body_template}"},
                "enabled": {"type": "boolean", "description": "是否启用"},
                "mount_orchestrator": {"type": "boolean", "description": "是否默认挂载给主 Agent"},
                "expose_mcp": {"type": "boolean", "description": "是否通过本平台 MCP Server 对外暴露"},
                "tool_args": {"type": "object", "description": "test_run 时传入工具的测试参数"},
            },
        ),
        "handler": _handle_local_tool,
    },
]


PLATFORM_TOOL_MAP: dict[str, dict[str, Any]] = {t["name"]: t for t in PLATFORM_TOOL_SPECS}
