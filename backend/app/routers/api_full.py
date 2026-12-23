"""全量 API 路由：Skill（三入口+审核）、A2A、市场（评测/Fork/Playground）、Peers、计量审计。"""
from __future__ import annotations

import json
import os
import re

from fastapi import APIRouter, Depends, HTTPException, Request, UploadFile, File, Form
from fastapi.responses import Response
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from ..config import get_settings
from ..db import get_db
from ..models import A2APeer, A2ATask, Agent, AgentRun, EvalRun, MCPServer, Plugin, Skill, SkillDialog, SkillReview, new_id
from ..schemas import AgentCreate, AgentOut, RunCreate, RunOut, SkillOut
from ..services import a2a_service, agent_service, market_service, run_service, skill_pipeline
from ..services.audit_service import audit, get_usage
from ..services.skill_dialog_service import reply as dialog_reply, start_dialog, submit as dialog_submit

router = APIRouter()


# ══ Skill：ZIP 上传 + 对话创作 + 审核记录 ══

@router.post("/skills/upload")
async def upload_skill_zip(file: UploadFile = File(...), db: Session = Depends(get_db)):
    if not file.filename or not file.filename.lower().endswith(".zip"):
        raise HTTPException(422, {"rule": "zip-type", "message": "只接受 .zip 文件", "suggestion": "重命名或重新打包"})
    data = await file.read()
    try:
        skill, warnings = skill_pipeline.publish_skill_zip(db, data)
    except skill_pipeline.SkillValidationError as exc:
        raise HTTPException(422, {"rule": exc.rule, "message": exc.message, "suggestion": exc.suggestion})
    db.commit()
    from ..services import asset_sync
    asset_sync.mark_synced("skills", db)
    return {"id": skill.id, "name": skill.name, "warnings": warnings}


class TemplateSkillIn(BaseModel):
    name: str
    description: str
    instructions: str


@router.post("/skills/template")
def create_skill_template(body: TemplateSkillIn, db: Session = Depends(get_db)):
    """入口2：模板表单创建（走与 ZIP 相同的审核流水线）。"""
    try:
        skill, warnings = skill_pipeline.publish_skill_manual(
            db, name=body.name, description=body.description,
            instructions=body.instructions, source="template",
        )
    except skill_pipeline.SkillValidationError as exc:
        raise HTTPException(422, {"rule": exc.rule, "message": exc.message, "suggestion": exc.suggestion})
    db.commit()
    from ..services import asset_sync
    asset_sync.mark_synced("skills", db)
    return {"id": skill.id, "name": skill.name, "warnings": warnings}


@router.get("/skills/categories")
def skill_categories(db: Session = Depends(get_db)):
    """分类导航：按分类聚合已发布 Skill（分类由 description 自动归类）。"""
    from ..services import asset_sync
    from ..services.skill_catalog import CATEGORY_META, CATEGORY_RULES

    asset_sync.sync_skills(db)
    rows = db.query(Skill).filter(Skill.status == "published").all()
    buckets: dict[str, list] = {}
    for s in rows:
        buckets.setdefault(s.category or "其他", []).append({
            "name": s.name, "description": s.description, "summary": s.summary,
            "source": s.source, "files_count": len(s.files or []),
        })
    out = []
    order = [c for c, _ in CATEGORY_RULES]
    for cat in order:
        if cat in buckets:
            out.append({"name": cat, "color": CATEGORY_META.get(cat, "灰"), "count": len(buckets[cat]),
                        "skills": sorted(buckets.pop(cat), key=lambda x: x["name"])})
    for cat, items in sorted(buckets.items()):
        out.append({"name": cat, "color": CATEGORY_META.get(cat, "灰"), "count": len(items),
                    "skills": sorted(items, key=lambda x: x["name"])})
    return out


@router.get("/skills/{name}/detail")
def skill_detail(name: str, db: Session = Depends(get_db)):
    """Skill 详情：文件结构树 + 元信息 + SKILL.md 预览。"""
    from ..services import asset_sync
    from ..services.artifact_store import load_skill_bundle
    from ..services.skill_catalog import file_tree, strip_frontmatter

    asset_sync.sync_skills(db)
    s = db.query(Skill).filter(Skill.name == name).first()
    if not s:
        raise HTTPException(404, "Skill 不存在")
    fm, body = strip_frontmatter(s.instructions or "")
    bundle = None
    if s.artifact_sha256:
        bundle = load_skill_bundle(s.name, s.artifact_sha256)
    return {
        "name": s.name, "description": s.description, "summary": s.summary,
        "category": s.category, "source": s.source, "status": s.status,
        "sha256": s.artifact_sha256,
        "tree": file_tree(s.files or []),
        "frontmatter": fm, "instructions_preview": body[:2000],
        "references": sorted("references/" + k for k in (bundle or {}).get("references", {}).keys()),
        "scripts": ["scripts/" + p for p in (bundle or {}).get("scripts", [])],
        "assets": ["assets/" + p for p in (bundle or {}).get("assets", [])],
        "created_at": str(s.created_at),
    }


@router.get("/skills/{name}/file")
def skill_file(name: str, path: str, db: Session = Depends(get_db)):
    """读取 Skill 目录中单个文件（用 ?path=xxx 指定）。"""
    from ..services.artifact_store import read_skill_file, skill_dir

    s = db.query(Skill).filter(Skill.name == name).first()
    if not s or not skill_dir(name).exists():
        raise HTTPException(404, "Skill 不存在")
    content = read_skill_file(name, path)
    if content is None:
        raise HTTPException(404, f"文件不存在: {path}")
    return {"name": name, "path": path, "content": content}


class SkillFileEditIn(BaseModel):
    changes: dict[str, str] = Field(default_factory=dict, description="{文件路径: 新内容；空字符串表示删除}")
    description: str = ""


@router.put("/skills/{name}/files")
def skill_edit_files(name: str, body: SkillFileEditIn, db: Session = Depends(get_db)):
    """修改 Skill 目录内文件（文件是真相源，DB 索引同步更新）。"""
    from ..services.artifact_store import (
        delete_skill_file, list_skill_files, read_skill_file,
        skill_digest, skill_dir, write_skill_file,
    )
    from ..services.skill_catalog import make_summary, skill_category, split_frontmatter

    s = db.query(Skill).filter(Skill.name == name).first()
    if not s or not skill_dir(name).exists():
        raise HTTPException(404, "Skill 不存在")
    for rel, content in body.changes.items():
        if content == "":
            delete_skill_file(name, rel)
        else:
            write_skill_file(name, rel, content)

    raw = read_skill_file(name, "SKILL.md")
    if raw:
        fm, md_body = split_frontmatter(raw)
        import re as _re

        dm = _re.search(r"^description:\s*(.+)$", fm, _re.M)
        if body.description:
            s.description = body.description
        elif dm:
            s.description = dm.group(1).strip().strip("\"'") or s.description
        s.instructions = raw.strip()
        s.category = skill_category(s.name, s.description, md_body)
        s.summary = make_summary(s.description, md_body)
    artifact = {"path": f"skills/{name}", "sha256": skill_digest(name), "files": list_skill_files(name)}
    s.artifact_path = artifact["path"]
    s.artifact_sha256 = artifact["sha256"]
    s.files = artifact["files"]
    audit(db, "skill.files.edit", target=f"skill:{name}",
          detail={"changed": list(body.changes.keys()), "sha256": artifact["sha256"][:16]})
    db.commit()
    from ..services import asset_sync
    asset_sync.mark_synced("skills", db)
    return {"name": name, "sha256": artifact["sha256"],
            "files": [f["path"] for f in artifact["files"]], "category": s.category}


@router.delete("/skills/{name}")
def skill_delete(name: str, db: Session = Depends(get_db)):
    """删除 Skill：同步清理数据库元数据、审核记录与本地 skills/<name>/ 目录。"""
    from ..services import asset_sync
    from ..services.artifact_store import delete_skill_dir

    s = db.query(Skill).filter(Skill.name == name).first()
    if not s:
        raise HTTPException(404, "Skill 不存在")
    db.query(SkillReview).filter(SkillReview.skill_name == name).delete()
    db.delete(s)
    delete_skill_dir(name)
    audit(db, "skill.delete", target=f"skill:{name}")
    db.commit()
    asset_sync.mark_synced("skills", db)
    return {"ok": True, "name": name}


class SkillCategoryIn(BaseModel):
    category: str


@router.patch("/skills/{name}/category")
def set_skill_category(name: str, body: SkillCategoryIn, db: Session = Depends(get_db)):
    """人工覆盖分类。"""
    from ..services import asset_sync

    s = db.query(Skill).filter(Skill.name == name).first()
    if not s:
        raise HTTPException(404, "Skill 不存在")
    s.category = (body.category or "其他").strip()[:48] or "其他"
    db.commit()
    asset_sync.mark_synced("skills", db)
    return {"name": s.name, "category": s.category}


@router.post("/skills/upload-md")
async def upload_skill_md(file: UploadFile = File(...), db: Session = Depends(get_db)):
    """入口：上传单个 .md 文件作为 Skill（自动解析 frontmatter 或用文件名补全）。"""
    if not file.filename or not file.filename.lower().endswith(".md"):
        raise HTTPException(422, {"rule": "file-type", "message": "只接受 .md 文件", "suggestion": "上传 Markdown 文件"})
    raw = (await file.read()).decode("utf-8", errors="replace")
    import re
    from ..services.skill_catalog import strip_frontmatter

    fm, body = strip_frontmatter(raw)
    name_m = re.search(r"^name:\s*(.+)$", fm, re.M)
    desc_m = re.search(r"^description:\s*(.+)$", fm, re.M)
    base = file.filename.rsplit(".", 1)[0]
    name = (name_m.group(1).strip().strip("\"'") if name_m else base)
    description = (desc_m.group(1).strip().strip("\"'") if desc_m else "")
    if not description:
        description = f"由 {base}.md 导入的 Skill"
    try:
        # 保存完整原文（含 frontmatter），便于详情页展示与再编辑
        skill, warnings = skill_pipeline.publish_skill_manual(
            db, name=name, description=description, instructions=raw.strip(), source="upload_md")
    except skill_pipeline.SkillValidationError as exc:
        raise HTTPException(422, {"rule": exc.rule, "message": exc.message, "suggestion": exc.suggestion})
    db.commit()
    from ..services import asset_sync
    asset_sync.mark_synced("skills", db)
    return {"id": skill.id, "name": skill.name, "category": skill.category, "warnings": warnings}


class DialogStartOut(BaseModel):
    dialog_id: str
    question: str
    state: str


class DialogReplyIn(BaseModel):
    text: str
    model: str = ""  # 可选：智能对话指定模型 ID


@router.get("/models")
def get_available_models(refresh: bool = False):
    """返回已配置的可用 LLM 模型列表（含 DSH Model Provider 插件注册的模型）。"""
    from ..services.model_gateway import list_available_models

    return {"models": list_available_models(force_refresh=refresh)}


class DialogOut(BaseModel):
    dialog_id: str
    state: str
    draft_name: str
    draft_description: str
    draft_instructions: str
    history: list


@router.post("/skills/dialog", response_model=DialogStartOut)
def create_dialog(db: Session = Depends(get_db)):
    d = start_dialog(db)
    db.commit()  # 显式提交：避免 yield 依赖 teardown 时序竞态
    return DialogStartOut(dialog_id=d.id, question=d.history[-1]["content"], state=d.state)


@router.post("/skills/dialog/{dialog_id}/reply", response_model=DialogOut)
def reply_dialog(dialog_id: str, body: DialogReplyIn, db: Session = Depends(get_db)):
    d = db.query(SkillDialog).filter(SkillDialog.id == dialog_id).first()
    if not d:
        raise HTTPException(404, "对话不存在")
    d = dialog_reply(db, d, body.text)
    db.commit()
    return DialogOut(dialog_id=d.id, state=d.state, draft_name=d.draft_name,
                     draft_description=d.draft_description, draft_instructions=d.draft_instructions,
                     history=d.history)


@router.post("/skills/dialog/{dialog_id}/submit")
def submit_dialog(dialog_id: str, db: Session = Depends(get_db)):
    d = db.query(SkillDialog).filter(SkillDialog.id == dialog_id).first()
    if not d:
        raise HTTPException(404, "对话不存在")
    try:
        skill, warnings = dialog_submit(db, d)
    except skill_pipeline.SkillValidationError as exc:
        raise HTTPException(422, {"rule": exc.rule, "message": exc.message, "suggestion": exc.suggestion})
    db.commit()
    from ..services import asset_sync
    asset_sync.mark_synced("skills", db)
    return {"skill": skill.name, "warnings": warnings}


@router.get("/skills/{name}/reviews")
def skill_reviews(name: str, db: Session = Depends(get_db)):
    return skill_pipeline.list_reviews(db, name)


@router.get("/skills/{name}/artifact")
def skill_artifact(name: str, db: Session = Depends(get_db)):
    """制品元信息：哈希、文件清单（含 references/scripts/assets）。"""
    from ..services.artifact_store import skill_digest, skill_dir

    skill = db.query(Skill).filter(Skill.name == name).first()
    if not skill:
        raise HTTPException(404, "Skill 不存在")
    verified = skill_dir(name).exists() and skill_digest(name) == skill.artifact_sha256
    return {
        "name": name,
        "sha256": skill.artifact_sha256,
        "integrity_ok": verified,
        "path": skill.artifact_path,
        "files": skill.files,
    }


# ══ DSH 导出：把插件/Skill 导出为 DeepSeek Harness 可用形态 ══

@router.post("/dsh/export/skills/{name}")
def dsh_export_skill(name: str):
    from ..services import dsh_export_service

    try:
        return dsh_export_service.export_skill_to_dsh(name)
    except FileNotFoundError as exc:
        raise HTTPException(404, str(exc))


@router.post("/dsh/export/plugins/{key}")
def dsh_export_plugin(key: str, sync_dsh_home: bool = False, db: Session = Depends(get_db)):
    from ..services import dsh_export_service

    try:
        return dsh_export_service.export_plugin_to_dsh(db, key, sync_dsh_home=sync_dsh_home)
    except FileNotFoundError as exc:
        raise HTTPException(404, str(exc))


@router.post("/dsh/export/mcp/{name}")
def dsh_export_mcp(name: str, sync_dsh_home: bool = False, db: Session = Depends(get_db)):
    from ..services import dsh_export_service

    try:
        return dsh_export_service.export_mcp_to_dsh(db, name, sync_dsh_home=sync_dsh_home)
    except FileNotFoundError as exc:
        raise HTTPException(404, str(exc))


@router.post("/dsh/export/all")
def dsh_export_all(db: Session = Depends(get_db)):
    from ..services import dsh_export_service

    return dsh_export_service.export_all_to_dsh(db)


@router.get("/dsh/home")
def dsh_home_info():
    from ..services.dsh_export_service import dsh_home

    return {"dsh_home": str(dsh_home()), "exists": dsh_home().exists()}


@router.get("/dsh/installed")
def dsh_installed_bundles():
    """扫描本机 DSH_HOME 已安装的插件包，供一键导入本平台。"""
    from ..services import plugin_runtime_client

    try:
        return plugin_runtime_client.list_dsh_installed()
    except Exception as exc:
        raise HTTPException(503, f"plugin-runtime 不可用: {exc}")


# ══ 插件市场：安装/启停/修改/卸载（对齐 DSH 插件思想）══

class PluginInstallIn(BaseModel):
    key: str
    name: str = ""
    description: str = ""
    mechanism: str = ""
    extension_point: str = "HostPlugin"
    slot_semantics: str = "pipeline"
    config: dict = Field(default_factory=dict)
    config_schema: dict = Field(default_factory=dict)
    index_js: str | None = None
    source: str = "market"           # market|github|local
    source_url: str = ""
    author: str = ""


@router.post("/plugins/install")
def plugin_install(body: PluginInstallIn, db: Session = Depends(get_db)):
    """从市场/GitHub 或自定义 Cordis 代码安装插件。"""
    from ..services.plugin_service import install_plugin, to_dict

    try:
        p = install_plugin(
            db, key=body.key, name=body.name, description=body.description,
            mechanism=body.mechanism,
            extension_point=body.extension_point, slot_semantics=body.slot_semantics,
            config=body.config, config_schema=body.config_schema,
            index_js=body.index_js,
            source=body.source, source_url=body.source_url, author=body.author,
        )
    except ValueError as exc:
        raise HTTPException(409 if "已安装" in str(exc) else 422, str(exc))
    from ..services import asset_sync
    asset_sync.mark_synced("plugins", db)
    return to_dict(p)


class PluginLocalIn(BaseModel):
    directory: str  # 本地插件目录（含 package.json 或 plugin.json）
    overwrite: bool = False


@router.post("/plugins/install-local")
def plugin_install_local(body: PluginLocalIn, db: Session = Depends(get_db)):
    """从本地目录真实安装标准 DSH Bundle（完整复制文件、安装依赖并识别能力）。"""
    import shutil
    import uuid
    from pathlib import Path
    from ..services import asset_sync, plugin_runtime_client
    from ..services.artifact_store import plugins_root
    from ..services.plugin_service import register_installed_bundle, to_dict

    staging = None
    try:
        raw_dir = body.directory.strip()
        p_dir = Path(raw_dir)
        allowed_runtime_prefixes = ("/srv/data/artifacts", "/dsh-home", "/srv/app/dsh-exports")
        if raw_dir.startswith(allowed_runtime_prefixes):
            desc = plugin_runtime_client.install_bundle("local_dir", raw_dir, overwrite=body.overwrite)
        elif p_dir.is_dir():
            staging = plugins_root() / ".staging" / uuid.uuid4().hex[:12]
            pkg_dst = staging / "pkg"
            shutil.copytree(p_dir, pkg_dst, ignore=shutil.ignore_patterns("node_modules", ".git"))
            desc = plugin_runtime_client.install_bundle("staged", str(pkg_dst), overwrite=body.overwrite)
        else:
            desc = plugin_runtime_client.install_bundle("local_dir", raw_dir, overwrite=body.overwrite)
        p, info = register_installed_bundle(db, desc, source="local", source_url=raw_dir, overwrite=body.overwrite)
    except ValueError as exc:
        raise HTTPException(409 if "已存在" in str(exc) or "已安装" in str(exc) else 422, str(exc))
    except Exception as exc:
        raise HTTPException(422, str(exc))
    finally:
        if staging and staging.exists():
            shutil.rmtree(staging, ignore_errors=True)
    asset_sync.mark_synced("plugins", db)
    return {**to_dict(p), "install_info": info}


class PluginDshIn(BaseModel):
    target: str  # DSH_HOME 中的包名（如 @deepseek-ai/dsh-client-ui-aqua）或目录
    overwrite: bool = False


@router.post("/plugins/install-dsh")
def plugin_install_dsh(body: PluginDshIn, db: Session = Depends(get_db)):
    """从本机 DSH_HOME 一键导入已安装的 DSH Bundle 插件。"""
    from ..services import asset_sync, plugin_runtime_client
    from ..services.plugin_service import register_installed_bundle, to_dict

    try:
        desc = plugin_runtime_client.install_bundle("dsh_home", body.target, overwrite=body.overwrite)
        p, info = register_installed_bundle(
            db, desc, source="dsh_home", source_url=body.target, overwrite=body.overwrite
        )
    except ValueError as exc:
        raise HTTPException(409 if "已存在" in str(exc) or "已安装" in str(exc) else 422, str(exc))
    except Exception as exc:
        raise HTTPException(502, f"导入 DSH 插件失败: {exc}")
    asset_sync.mark_synced("plugins", db)
    return {**to_dict(p), "install_info": info}


class PluginRemoteIn(BaseModel):
    spec: str       # GitHub URL / github:owner/repo / .tgz URL / npm 包名
    key: str = ""
    overwrite: bool = False


@router.post("/plugins/install-remote")
def plugin_install_remote(body: PluginRemoteIn, db: Session = Depends(get_db)):
    """从 GitHub 仓库或 npm 在线拉取安装标准 DSH Bundle 插件。"""
    from ..services import asset_sync, plugin_runtime_client
    from ..services.plugin_service import register_installed_bundle, to_dict

    try:
        desc = plugin_runtime_client.install_bundle(
            "remote", body.spec, key_override=body.key, overwrite=body.overwrite
        )
        p, info = register_installed_bundle(
            db, desc, source="github" if "github" in body.spec.lower() else "npm",
            source_url=body.spec, overwrite=body.overwrite,
        )
    except ValueError as exc:
        raise HTTPException(409 if "已存在" in str(exc) or "已安装" in str(exc) else 422, str(exc))
    except Exception as exc:
        raise HTTPException(502, f"远程安装失败: {exc}")
    asset_sync.mark_synced("plugins", db)
    return {**to_dict(p), "install_info": info}


@router.post("/plugins/install-upload")
async def plugin_install_upload(
    file: UploadFile = File(...),
    overwrite: bool = Form(False),
    db: Session = Depends(get_db),
):
    """上传 .tgz / .tar.gz / .zip DSH 插件包安装到平台。"""
    import shutil
    import uuid
    import zipfile
    from pathlib import Path
    from ..services import asset_sync, plugin_runtime_client
    from ..services.artifact_store import plugins_root
    from ..services.plugin_service import register_installed_bundle, to_dict

    fname = (file.filename or "").lower()
    if not fname.endswith((".tgz", ".tar.gz", ".zip")):
        raise HTTPException(422, "仅支持上传 .tgz、.tar.gz 或 .zip 格式的 DSH 插件包")

    staging = plugins_root() / ".staging" / uuid.uuid4().hex[:12]
    staging.mkdir(parents=True, exist_ok=True)
    try:
        data = await file.read()
        if fname.endswith(".zip"):
            import io

            unpack = staging / "zip"
            unpack.mkdir(parents=True, exist_ok=True)
            with zipfile.ZipFile(io.BytesIO(data)) as zf:
                for member in zf.infolist():
                    if member.is_dir():
                        continue
                    target = (unpack / member.filename).resolve()
                    if not str(target).startswith(str(unpack.resolve())):
                        continue
                    target.parent.mkdir(parents=True, exist_ok=True)
                    target.write_bytes(zf.read(member))
            desc = plugin_runtime_client.install_bundle("staged", str(unpack), overwrite=overwrite)
        else:
            tgz_path = staging / "bundle.tgz"
            tgz_path.write_bytes(data)
            desc = plugin_runtime_client.install_bundle("archive", str(tgz_path), overwrite=overwrite)

        p, info = register_installed_bundle(
            db, desc, source="upload", source_url=file.filename or "", overwrite=overwrite
        )
    except ValueError as exc:
        raise HTTPException(409 if "已存在" in str(exc) or "已安装" in str(exc) else 422, str(exc))
    except Exception as exc:
        raise HTTPException(422, f"插件包解析安装失败: {exc}")
    finally:
        shutil.rmtree(staging, ignore_errors=True)
    asset_sync.mark_synced("plugins", db)
    return {**to_dict(p), "install_info": info}


@router.get("/plugins/managed")
def plugins_managed(db: Session = Depends(get_db)):
    """插件管理列表（含简介、来源、启停、可编辑标记及实时 DSH 宿主能力状态）。"""
    from ..services import asset_sync, plugin_runtime_client
    from ..services.plugin_service import to_dict

    asset_sync.sync_plugins(db)
    items = [to_dict(p) for p in db.query(Plugin).order_by(Plugin.builtin.desc(), Plugin.key).all()]
    try:
        g_caps = plugin_runtime_client.get_global_capabilities()
        states = g_caps.get("plugin_states") or {}
        for item in items:
            st = states.get(item["key"])
            if not st:
                continue
            item["runtime_status"] = st.get("status", "")
            item["runtime_error"] = st.get("error", "")
            if st.get("dsh_models") is not None:
                item["dsh_models"] = st["dsh_models"]
            if st.get("dsh_web_routes") is not None:
                item["dsh_web_routes"] = st["dsh_web_routes"]
            if st.get("dsh_search_providers") is not None:
                item["dsh_search_providers"] = st["dsh_search_providers"]
            if st.get("dsh_commands") is not None:
                item["dsh_commands"] = st["dsh_commands"]
            if st.get("dsh_tools"):
                item["dsh_tools"] = st["dsh_tools"]
            if st.get("dsh_hooks"):
                item["dsh_hooks"] = st["dsh_hooks"]
            if st.get("dsh_sections"):
                item["dsh_sections"] = st["dsh_sections"]
    except Exception:
        pass
    return items


@router.get("/plugins/runtime/capabilities")
def plugin_runtime_capabilities():
    """获取全局 DSH 宿主挂载的全部模型、斜杠命令、联网搜索、HTTP 路由与插件运行时状态。"""
    from ..services import plugin_runtime_client

    try:
        return plugin_runtime_client.get_global_capabilities()
    except Exception as exc:
        raise HTTPException(503, f"plugin-runtime 不可用: {exc}")


class RuntimeReconcileIn(BaseModel):
    force: bool = False


@router.post("/plugins/runtime/reconcile")
def plugin_runtime_reconcile(body: RuntimeReconcileIn | None = None):
    """强制重新扫描并挂载所有启用的 DSH 插件，同时刷新模型目录缓存。"""
    from ..services import model_gateway, plugin_runtime_client

    try:
        caps = plugin_runtime_client.reconcile_global(force=bool(body and body.force))
        model_gateway.invalidate_models_cache()
        return caps
    except Exception as exc:
        raise HTTPException(503, f"plugin-runtime 不可用: {exc}")


@router.get("/plugins/commands")
def plugin_commands_list():
    """列出已启用的 DSH 插件注册的全部交互式斜杠命令（ctx.commands）。"""
    from ..services import plugin_runtime_client

    try:
        return {"commands": plugin_runtime_client.list_commands()}
    except Exception as exc:
        raise HTTPException(503, f"plugin-runtime 不可用: {exc}")


class CommandExecuteIn(BaseModel):
    name: str
    raw_input: str = ""
    session_id: str = ""


@router.post("/plugins/commands/execute")
def plugin_commands_execute(body: CommandExecuteIn):
    """执行已注册的 DSH 插件斜杠命令。"""
    from ..services import plugin_runtime_client

    try:
        return plugin_runtime_client.execute_command(body.name, body.raw_input, body.session_id)
    except Exception as exc:
        raise HTTPException(500, f"命令执行失败: {exc}")


@router.get("/plugins/dsh-settings")
def plugin_dsh_settings_list():
    """查看 DSH 插件运行时配置命名空间（含 volatile 实时状态）。"""
    from ..services import plugin_runtime_client

    try:
        return {"namespaces": plugin_runtime_client.get_plugin_settings()}
    except Exception as exc:
        raise HTTPException(503, f"plugin-runtime 不可用: {exc}")


class DshSettingsMutateIn(BaseModel):
    ns: str
    ops: list[dict]
    expected_revision: int | None = None


@router.post("/plugins/dsh-settings/mutate")
def plugin_dsh_settings_mutate(body: DshSettingsMutateIn):
    """热修改 DSH 插件的 volatile 配置并触发 loader/volatile-update 事件。"""
    from ..services import model_gateway, plugin_runtime_client

    try:
        res = plugin_runtime_client.mutate_plugin_settings(body.ns, body.ops, body.expected_revision)
        model_gateway.invalidate_models_cache()
        return res
    except Exception as exc:
        raise HTTPException(422, f"更新 DSH 插件设置失败: {exc}")


class PluginToggleIn(BaseModel):
    enabled: bool


@router.put("/plugins/{key}/enabled")
def plugin_toggle(key: str, body: PluginToggleIn, db: Session = Depends(get_db)):
    """启用/停用插件。"""
    from ..services import asset_sync
    from ..services.plugin_service import set_enabled

    try:
        res = set_enabled(db, key, body.enabled)
    except ValueError as exc:
        raise HTTPException(404, str(exc))
    asset_sync.mark_synced("plugins", db, item_key=key)
    return res


class PluginUpdateIn(BaseModel):
    name: str = ""
    description: str = ""
    mechanism: str = ""
    config: dict | None = None
    config_schema: dict | None = None
    index_js: str | None = None


@router.put("/plugins/{key}")
def plugin_update(key: str, body: PluginUpdateIn, db: Session = Depends(get_db)):
    """修改插件（所有插件均可修改；支持更新 config 与 Cordis index.js 代码并热重载校验）。"""
    from ..services import asset_sync
    from ..services.plugin_service import update_plugin

    try:
        res = update_plugin(
            db, key, name=body.name, description=body.description,
            mechanism=body.mechanism, config=body.config,
            config_schema=body.config_schema, index_js=body.index_js,
        )
    except ValueError as exc:
        msg_str = str(exc)
        raise HTTPException(404 if "不存在" in msg_str else 422, msg_str)
    asset_sync.mark_synced("plugins", db, item_key=key)
    return res


@router.get("/plugins/behaviors")
def plugin_behaviors():
    """配置驱动插件的 behavior 指南（用户设计插件时参考）。"""
    from ..services.plugin_service import behavior_guide

    return behavior_guide()


@router.get("/plugins/runtime/health")
def plugin_runtime_health():
    """检查独立 Node.js Cordis 插件运行时状态。"""
    from ..services import plugin_runtime_client

    try:
        return plugin_runtime_client.health()
    except Exception as exc:
        raise HTTPException(503, f"plugin-runtime 不可用: {exc}")


@router.get("/plugins/runtime/bundles")
def plugin_runtime_bundles():
    """列出插件运行时扫描到的标准 DSH Bundle（含 kind / entry / icon / detail 元信息）。"""
    from ..services import plugin_runtime_client

    try:
        return {"bundles": plugin_runtime_client.list_bundles()}
    except Exception as exc:
        raise HTTPException(503, f"plugin-runtime 不可用: {exc}")


@router.get("/plugins/{key}/bundle.tgz")
def plugin_download_tgz(key: str, db: Session = Depends(get_db)):
    """打包下载标准 DSH Bundle（.tgz），可直接上传至 DSH 客户端安装运行。"""
    from ..services import dsh_export_service

    try:
        filename, data = dsh_export_service.pack_plugin_tgz(db, key)
    except FileNotFoundError as exc:
        raise HTTPException(404, str(exc))
    return Response(
        content=data,
        media_type="application/gzip",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


@router.get("/plugins/{key}/icon")
def plugin_icon(key: str):
    """返回插件目录导出的 SVG/PNG 图标（兼容原生 DSH package.json icon 字段）。"""
    import json
    from ..services.artifact_store import plugin_dir

    d = plugin_dir(key)
    cands = ["icon.svg", "icon.png", "icons/icon.png", f"icons/{key}-128.png"]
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
            f = (d / rel).resolve()
        except Exception:
            continue
        if str(f).startswith(base) and f.is_file():
            mime = "image/svg+xml" if f.suffix.lower() == ".svg" else (
                "image/webp" if f.suffix.lower() == ".webp" else "image/png"
            )
            return Response(content=f.read_bytes(), media_type=mime)
    raise HTTPException(404, "插件无图标文件")


@router.get("/plugins/{key}/detail")
def plugin_detail(key: str):
    """返回插件详情文档、index.js 与 cordis.patch.yml 源码内容。"""
    from ..services.artifact_store import plugin_dir

    d = plugin_dir(key)
    if not d.is_dir():
        raise HTTPException(404, f"插件目录不存在: {key}")

    def _read_first(*rels: str) -> str:
        for rel in rels:
            f = d / rel
            if f.is_file():
                return f.read_text(encoding="utf-8", errors="replace")
        return ""

    return {
        "key": key,
        "markdown": _read_first("README.md", "detail.zh.md", "detail.en.md"),
        "index_js": _read_first("index.js", "lib/index.js"),
        "patch_yml": _read_first("cordis.patch.yml"),
    }


@router.delete("/plugins/{key}")
def plugin_uninstall(key: str, db: Session = Depends(get_db)):
    """卸载插件（所有插件均可删除）。"""
    from ..services import asset_sync
    from ..services.plugin_service import uninstall_plugin

    ok = uninstall_plugin(db, key)
    if not ok:
        raise HTTPException(404, f"插件 '{key}' 不存在")
    asset_sync.mark_synced("plugins", db, item_key=key)
    return {"ok": True, "key": key}


@router.api_route("/plugins/{key}/{subpath:path}", methods=["GET", "POST", "PUT", "PATCH", "DELETE"])
async def plugin_webserver_proxy(key: str, subpath: str, request: Request):
    """把发往 /plugins/<key>/<subpath> 的请求代理给 DSH 插件通过 ctx.webServer.register 注册的 HTTP 路由。"""
    from ..services import plugin_runtime_client

    raw_body = await request.body()
    try:
        status, hdrs, content = plugin_runtime_client.proxy_webserver(
            request.method,
            f"/plugins/{key}/{subpath}",
            query=request.url.query,
            headers=dict(request.headers),
            body=raw_body,
        )
    except Exception as exc:
        raise HTTPException(502, f"DSH 插件 HTTP 路由代理失败: {exc}")
    return Response(content=content, status_code=status, headers=hdrs)


@router.api_route("/dsh-web/{full_path:path}", methods=["GET", "POST", "PUT", "PATCH", "DELETE"])
async def plugin_webserver_root_proxy(full_path: str, request: Request):
    """通用转发 DSH 插件注册的任意前缀 HTTP 路由（ctx.webServer.register）。"""
    from ..services import plugin_runtime_client

    raw_body = await request.body()
    try:
        status, hdrs, content = plugin_runtime_client.proxy_webserver(
            request.method,
            f"/{full_path}",
            query=request.url.query,
            headers=dict(request.headers),
            body=raw_body,
        )
    except Exception as exc:
        raise HTTPException(502, f"DSH 插件 HTTP 路由代理失败: {exc}")
    return Response(content=content, status_code=status, headers=hdrs)


# ══ Agent：工作流/评测集/Fork/Playground ══

class AgentCreateFull(AgentCreate):
    workflow: dict = Field(default_factory=dict)
    eval_set: list[dict] = Field(default_factory=list)
    is_orchestrator: bool = False
    sub_agents: list[str] = Field(default_factory=list, description="编排型的子 Agent 名单")


class AgentOutFull(AgentOut):
    # 历史行的 JSON 列可能为 NULL（加列时未回填），用 field_validator 归一
    workflow: dict = {}
    eval_set: list = []
    forked_from: str = ""
    is_orchestrator: bool = False
    sub_agents: list = []

    from pydantic import field_validator

    @field_validator("workflow", mode="before")
    @classmethod
    def _wf(cls, v): return v if isinstance(v, dict) else {}

    @field_validator("eval_set", "sub_agents", "skill_keys", "tool_keys", mode="before")
    @classmethod
    def _lst(cls, v): return v if isinstance(v, list) else []

    @field_validator("plugin_keys", mode="before")
    @classmethod
    def _pk_dct(cls, v):
        if isinstance(v, list):
            return {str(k): str(k) for k in v if k}
        return v if isinstance(v, dict) else {}

    @field_validator("plugin_config", mode="before")
    @classmethod
    def _dct(cls, v): return v if isinstance(v, dict) else {}


@router.post("/agents", response_model=AgentOutFull)
def create_agent_full(body: AgentCreateFull, db: Session = Depends(get_db)):
    try:
        agent, warnings = agent_service.create_agent(
            db, name=body.name, description=body.description, system_prompt=body.system_prompt,
            model=body.model, skill_keys=body.skill_keys, plugin_keys=body.plugin_keys,
            plugin_config=body.plugin_config, tool_keys=body.tool_keys, workflow=body.workflow,
            eval_set=body.eval_set, is_orchestrator=body.is_orchestrator, sub_agents=body.sub_agents,
        )
    except agent_service.AssemblyValidationError as exc:
        raise HTTPException(422, {"rule": exc.rule, "message": exc.message})
    from ..services import asset_sync
    from ..services.agent_store import save_agent_dir

    save_agent_dir(agent)  # 文件优先：落本地 agents/ 目录
    agent._warnings = warnings  # noqa: SLF001
    db.commit()
    asset_sync.mark_synced("agents", db)
    return agent


@router.put("/agents/{agent_id}")
def update_agent_full(agent_id: str, body: AgentCreateFull, db: Session = Depends(get_db)):
    """重新组装 Agent：更新定义并同步到 agents/ 目录。"""
    from ..services import asset_sync
    from ..services.agent_store import delete_agent_dir, save_agent_dir

    a = db.query(Agent).filter(Agent.id == agent_id).first()
    if not a:
        raise HTTPException(404, "Agent 不存在")
    old_name = a.name
    # 逐字段更新（版本不变，保留历史 id）
    for k in ("description", "system_prompt", "model", "skill_keys", "tool_keys", "plugin_keys",
              "plugin_config", "workflow", "eval_set", "is_orchestrator", "sub_agents"):
        v = getattr(body, k)
        if v is not None:
            setattr(a, k, v)
    if old_name != body.name:
        delete_agent_dir(old_name)
        a.name = body.name
    save_agent_dir(a)
    audit(db, "agent.update", target=f"agent:{a.name}", detail={"fields": list(body.model_fields)})
    db.commit()
    asset_sync.mark_synced("agents", db)
    return a


@router.delete("/agents/{agent_id}")
def delete_agent_full(agent_id: str, db: Session = Depends(get_db)):
    """删除 Agent：DB 索引 + agents/ 目录。"""
    from ..services import asset_sync
    from ..services.agent_store import delete_agent_dir

    a = db.query(Agent).filter(Agent.id == agent_id).first()
    if not a:
        raise HTTPException(404, "Agent 不存在")
    name = a.name
    db.delete(a)
    delete_agent_dir(name)
    audit(db, "agent.delete", target=f"agent:{name}")
    db.commit()
    asset_sync.mark_synced("agents", db)
    return {"ok": True, "name": name}


# ── 智能推荐：根据描述推荐 Skill / 插件 ──

class RecommendIn(BaseModel):
    description: str = ""
    limit: int = 5


@router.post("/agents/recommend/skills")
def recommend_skills(body: RecommendIn, db: Session = Depends(get_db)):
    """按用户填写的描述推荐可能想用的 Skill（关键词匹配 description/category）。"""
    from ..services.agent_store import _score_match  # 见下方定义

    rows = db.query(Skill).filter(Skill.status == "published").all()
    scored = [(s, _score_match(body.description, f"{s.name} {s.description} {s.category}"))
              for s in rows]
    picked = [s for s, sc in sorted(scored, key=lambda x: -x[1]) if sc > 0][:body.limit]
    return [{"name": s.name, "description": s.description, "category": s.category, "summary": s.summary}
            for s in picked]


@router.post("/agents/recommend/plugins")
def recommend_plugins(body: RecommendIn, db: Session = Depends(get_db)):
    """按描述推荐可能想用的插件（关键词匹配 name/description/extension_point）。"""
    from ..services.agent_store import _score_match

    rows = db.query(Plugin).filter(Plugin.enabled.is_(True)).all()
    scored = [(p, _score_match(body.description, f"{p.key} {p.name} {p.description} {p.extension_point}"))
              for p in rows]
    picked = [p for p, sc in sorted(scored, key=lambda x: -x[1]) if sc > 0][:body.limit]
    return [{"key": p.key, "name": p.name, "description": p.description,
             "extension_point": p.extension_point} for p in picked]


# ── Agent 团队 ──

class TeamIn(BaseModel):
    name: str
    description: str = ""
    leader: str                       # 主理 Agent 名称
    members: list[str] = Field(default_factory=list)


@router.post("/agents/teams")
def create_team(body: TeamIn, db: Session = Depends(get_db)):
    """创建 Agent 团队：系统自动创建主理 Agent（若同名不存在），它负责协调成员。"""
    from ..services.agent_store import read_team, save_team, save_agent_dir
    from ..services.audit_service import audit as _audit

    if not re.match(r"^[a-z0-9][a-z0-9_-]{1,63}$", body.name):
        raise HTTPException(422, "团队名称只能用小写字母、数字、连字符、下划线")
    if read_team(body.name):
        raise HTTPException(409, f"团队 '{body.name}' 已存在")

    leader_name = (body.leader or "").strip() or f"{body.name}-leader"
    leader = db.query(Agent).filter(Agent.name == leader_name).first()
    auto_created = False
    if leader is None:
        # 自动创建主理 Agent：它的职责是接收主 Agent 任务、协调成员、汇总结果
        leader = Agent(
            id=new_id("agent"), name=leader_name, version=1,
            description=f"团队「{body.name}」的主理 Agent，负责协调成员工作",
            system_prompt=(f"你是团队「{body.name}」的主理 Agent。团队描述：{body.description or '无'}。"
                           "你接收主 Agent 的任务，按成员能力通过 a2a_delegate 分配给合适成员并汇总结果后交付。回答简洁自然。"),
            skill_keys=[], plugin_keys={}, plugin_config={}, workflow={},
            eval_set=[], is_orchestrator=False, sub_agents=list(body.members), status="published",
        )
        db.add(leader)
        db.flush()
        save_agent_dir(leader)
        auto_created = True
        from ..services import asset_sync
        asset_sync.mark_synced("agents", db)
    else:
        leader.sub_agents = list(body.members)
        db.flush()
        save_agent_dir(leader)

    for m in body.members:
        if not db.query(Agent).filter(Agent.name == m).first():
            raise HTTPException(422, f"成员 Agent '{m}' 不存在")

    team = {"name": body.name, "description": body.description,
            "leader": leader_name, "members": body.members,
            "auto_created_leader": auto_created}
    path = save_team(team)
    audit(db, "agent.team.create", target=f"team:{body.name}",
          detail={"leader": leader_name, "members": body.members, "auto_created_leader": auto_created})
    db.commit()
    return {**team, "path": path}


@router.get("/agents/teams")
def list_teams():
    from ..services.agent_store import list_teams as _list

    return _list()


@router.patch("/agents/teams/{name}")
def update_team(name: str, body: TeamIn, db: Session = Depends(get_db)):
    """编辑已建立的团队：修改描述、主理 Agent、增删成员（全量替换 members）。"""
    from ..services.agent_store import read_team, save_team

    team = read_team(name)
    if not team:
        raise HTTPException(404, "团队不存在")
    leader_name = (body.leader or "").strip() or team.get("leader") or f"{name}-leader"
    leader_row = db.query(Agent).filter(Agent.name == leader_name).order_by(Agent.version.desc()).first()
    if not leader_row:
        # 主理不存在则自动创建（与创建团队一致的规则）
        from ..models import new_id
        from ..services.agent_store import save_agent_dir

        leader_row = Agent(
            id=new_id("agent"), name=leader_name, version=1,
            description=f"团队「{name}」的主理 Agent",
            system_prompt=(f"你是团队「{name}」的主理 Agent，负责协调成员并汇总结果。"
                           f"团队描述：{body.description or '无'}。回答简洁自然。"),
            sub_agents=list(body.members),
            status="published",
        )
        db.add(leader_row)
        db.flush()
        save_agent_dir(leader_row)
    else:
        from ..services.agent_store import save_agent_dir

        leader_row.sub_agents = list(body.members)
        db.flush()
        save_agent_dir(leader_row)
    for m in body.members:
        if not db.query(Agent).filter(Agent.name == m).first():
            raise HTTPException(422, f"成员 Agent '{m}' 不存在")
    team["description"] = body.description
    team["leader"] = leader_name
    team["members"] = body.members
    save_team(team)
    audit(db, "agent.team.update", target=f"team:{name}",
          detail={"leader": leader_name, "members": body.members})
    db.commit()
    return team


@router.delete("/agents/teams/{name}")
def remove_team(name: str, db: Session = Depends(get_db)):
    from ..services.agent_store import delete_team

    if not delete_team(name):
        raise HTTPException(404, "团队不存在")
    audit(db, "agent.team.delete", target=f"team:{name}")
    db.commit()
    return {"ok": True, "name": name}


@router.get("/agents", response_model=list[AgentOutFull])
def list_agents_full(db: Session = Depends(get_db)):
    from ..services import asset_sync
    asset_sync.sync_agents(db)
    return db.query(Agent).order_by(Agent.created_at.desc()).all()


@router.get("/agents/{agent_id}", response_model=AgentOutFull)
def get_agent_full(agent_id: str, db: Session = Depends(get_db)):
    from ..services import asset_sync
    asset_sync.sync_agents(db)
    agent = db.query(Agent).filter(Agent.id == agent_id).order_by(Agent.version.desc()).first()
    if not agent:
        raise HTTPException(404, "Agent 不存在")
    return agent


class ForkIn(BaseModel):
    new_name: str


@router.post("/agents/{agent_id}/fork", response_model=AgentOutFull)
def fork_agent(agent_id: str, body: ForkIn, db: Session = Depends(get_db)):
    from ..services import asset_sync
    from ..services.agent_store import save_agent_dir

    source = db.query(Agent).filter(Agent.id == agent_id).order_by(Agent.version.desc()).first()
    if not source:
        raise HTTPException(404, "Agent 不存在")
    if db.query(Agent).filter(Agent.name == body.new_name).first():
        raise HTTPException(409, f"名称 '{body.new_name}' 已存在")
    forked = market_service.fork_agent(db, source, body.new_name)
    save_agent_dir(forked)
    db.commit()
    asset_sync.mark_synced("agents", db)
    return forked


@router.post("/agents/{agent_id}/eval")
def eval_agent(agent_id: str, db: Session = Depends(get_db)):
    agent = db.query(Agent).filter(Agent.id == agent_id).order_by(Agent.version.desc()).first()
    if not agent:
        raise HTTPException(404, "Agent 不存在")
    eval_set = agent.eval_set or [{"input": "你好", "contains_any": []}]
    er = market_service.run_eval(db, agent, eval_set)
    db.commit()
    return {"id": er.id, "total": er.total, "passed": er.passed, "results": er.results}


@router.get("/agents/{agent_id}/evals")
def list_evals(agent_id: str, db: Session = Depends(get_db)):
    rows = (db.query(EvalRun).filter(EvalRun.agent_id == agent_id)
            .order_by(EvalRun.created_at.desc()).limit(20).all())
    return [{"id": r.id, "agent_version": r.agent_version, "total": r.total, "passed": r.passed,
             "created_at": str(r.created_at)} for r in rows]


@router.post("/agents/{agent_id}/playground", response_model=RunOut)
def playground(agent_id: str, body: RunCreate, db: Session = Depends(get_db)):
    agent = db.query(Agent).filter(Agent.id == agent_id).order_by(Agent.version.desc()).first()
    if not agent:
        raise HTTPException(404, "Agent 不存在")
    run = market_service.run_playground(
        db, agent, body.input, history=body.history, model=body.model, session_id=body.session_id,
    )
    db.commit()
    return run


@router.post("/agents/{agent_id}/playground/stream")
def playground_stream(agent_id: str, body: RunCreate, db: Session = Depends(get_db)):
    """Playground 流式执行：实时推送 ReAct 循环的思考/工具/结果事件。"""
    from fastapi.responses import StreamingResponse
    from ..db import get_session_factory
    from ..services.event_bridge import stream_callable

    agent = db.query(Agent).filter(Agent.id == agent_id).order_by(Agent.version.desc()).first()
    if not agent:
        raise HTTPException(404, "Agent 不存在")
    agent_snapshot = agent
    text = body.input
    history = body.history
    model_override = body.model
    session_id = body.session_id

    def frame(obj: dict) -> str:
        return f"data: {json.dumps(obj, ensure_ascii=False)}\n\n"

    def work(emit):
        bg = get_session_factory()()
        try:
            a = bg.query(Agent).filter(Agent.id == agent_id).order_by(Agent.version.desc()).first()
            run = market_service.run_playground(
                bg, a, text, on_event=emit, history=history, model=model_override, session_id=session_id,
            )
            bg.commit()
            emit({"type": "done", "status": run.status, "output": run.output_text,
                  "steps": run.steps, "token_usage": run.token_usage,
                  "context_usage": (run.token_usage or {}).get("context_usage")})
        except Exception as exc:
            emit({"type": "error", "message": f"{type(exc).__name__}: {exc}"})
        finally:
            bg.close()

    return StreamingResponse(
        (frame(ev) for ev in stream_callable(work)),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


@router.post("/agents/{agent_id}/runs", response_model=RunOut)
def create_run(agent_id: str, body: RunCreate, db: Session = Depends(get_db)):
    agent = db.query(Agent).filter(Agent.id == agent_id).order_by(Agent.version.desc()).first()
    if not agent or agent.status != "published":
        raise HTTPException(404, "Agent 不存在或未发布")
    run = run_service.run_agent(
        db, agent, body.input, use_rag=body.use_rag, history=body.history, session_id=body.session_id,
    )
    db.commit()
    return run


# ══ A2A ══

class A2ATaskIn(BaseModel):
    message: str
    agent_name: str = ""  # 内部/入站目标 Agent
    idempotency_key: str | None = None
    parent_task_id: str = ""
    depth: int = 0
    trace_id: str = ""
    # 出站专用
    peer: str | None = None


class A2ATaskOut(BaseModel):
    id: str
    state: str
    direction: str
    agent_name: str
    peer_name: str
    trace_id: str
    depth: int
    result: str
    error: str
    run_id: str


def _task_out(t: A2ATask) -> A2ATaskOut:
    return A2ATaskOut(id=t.id, state=t.state, direction=t.direction, agent_name=t.agent_name,
                      peer_name=t.peer_name, trace_id=t.trace_id, depth=t.depth,
                      result=t.result, error=t.error, run_id=t.run_id)


@router.get("/a2a/public-url")
def a2a_public_url():
    """本平台对外暴露的 A2A 基础 URL（用于配置 Agent Card / 告知外部系统）。"""
    from ..config import get_settings

    s = get_settings()
    base = s.a2a_public_base_url.rstrip("/") if s.a2a_public_base_url else ""
    return {
        "base_url": base,
        "tasks_url": f"{base}/a2a/tasks" if base else "",
        "card_url": f"{base}/a2a/cards/{{agent_name}}" if base else "",
        "configured": bool(base),
        "hint": ("把 tasks_url 提供给外部系统作为本平台 Agent 的 A2A 端点；"
                 "未配置时在 .env 设置 AWS_A2A_PUBLIC_BASE_URL 为外部可访问地址（不要用 localhost）"),
    }


@router.get("/.well-known/agent-card.json")
def a2a_wellknown_card(db: Session = Depends(get_db)):
    """A2A 标准发现端点（新版路径）：返回本平台主 Agent 的 Card。"""
    return _build_wellknown_card(db, "")


def _build_wellknown_card(db: Session, agent_name: str) -> dict:
    from ..config import get_settings

    settings = get_settings()
    base = settings.a2a_public_base_url.rstrip("/") if settings.a2a_public_base_url else ""
    if agent_name:
        agent = (db.query(Agent).filter(Agent.name == agent_name, Agent.status == "published")
                 .order_by(Agent.version.desc()).first())
    else:
        agent = (db.query(Agent).filter(Agent.status == "published")
                 .order_by(Agent.is_orchestrator.desc(), Agent.created_at.asc()).first())
    if not agent:
        raise HTTPException(404, "无可发现的 Agent")
    local = f"http://localhost:{os.environ.get('API_PORT', '8900')}"
    card = a2a_service.agent_card(agent, base, local_url=local)
    card["url"] = f"{base}/a2a/tasks" if base else f"{local}/a2a/tasks"
    # 标准 A2A Card 的 skills 是对象数组
    skills = []
    for k in (agent.skill_keys or []):
        sk = db.query(Skill).filter(Skill.name == k).first()
        skills.append({"id": k, "name": k,
                       "description": (sk.description if sk else ""),
                       "tags": [sk.category] if sk else []})
    card["skills"] = skills
    return card


@router.get("/a2a/cards/{agent_name}")
def a2a_card(agent_name: str, db: Session = Depends(get_db)):
    from ..config import get_settings

    agent = (db.query(Agent).filter(Agent.name == agent_name, Agent.status == "published")
             .order_by(Agent.version.desc()).first())
    if not agent:
        raise HTTPException(404, "Agent 不存在或未发布")
    s = get_settings()
    base = s.a2a_public_base_url.rstrip("/") if s.a2a_public_base_url else ""
    local = f"http://localhost:{os.environ.get('API_PORT', '8900')}"
    return a2a_service.agent_card(agent, base, local_url=local)


@router.post("/a2a/tasks", response_model=A2ATaskOut)
def a2a_task(body: A2ATaskIn, request_source: str | None = None, db: Session = Depends(get_db)):
    """A2A 任务统一入口。

    - body.peer 指定 → 出站（调用外部 Peer）
    - 请求来自已登记 inbound Peer（request_source）→ 入站
    - 否则 → 内部任务
    """
    idem = body.idempotency_key or f"auto-{new_id('k')}"
    trace = body.trace_id or a2a_service.new_trace_id()

    if body.peer:
        peer = db.query(A2APeer).filter(A2APeer.name == body.peer, A2APeer.enabled.is_(True)).first()
        if not peer:
            raise HTTPException(404, f"Peer '{body.peer}' 不存在或未启用")
        task, _created = a2a_service.get_or_create_task(
            db, idempotency_key=f"out:{idem}", direction="outbound", peer_name=peer.name,
            parent_task_id=body.parent_task_id, depth=body.depth, trace_id=trace, message=body.message)
        if _created:
            task = a2a_service.run_outbound_task(db, task, peer)
        db.commit()
        return _task_out(task)

    direction = "inbound" if request_source else "internal"
    task, created = a2a_service.get_or_create_task(
        db, idempotency_key=f"{direction[:2]}:{idem}", direction=direction,
        agent_name=body.agent_name, peer_name=request_source or "",
        parent_task_id=body.parent_task_id, depth=body.depth, trace_id=trace, message=body.message)
    if not created:
        return _task_out(task)  # 幂等命中：返回既有任务

    if direction == "inbound":
        if not task.agent_name:
            task.state = "failed"
            task.error = "入站任务缺少目标 Agent（message 格式: 'agent_name|内容'）"
        else:
            task = a2a_service.run_inbound_task(db, task)
    else:
        if not task.agent_name:
            # 内部默认：message 头 'agent_name|内容' 或报错
            if "|" in body.message:
                task.agent_name, _, task.message = body.message.partition("|")
                db.flush()
            else:
                task.state = "failed"
                task.error = "内部任务缺少目标 Agent（message 格式: 'agent_name|内容'）"
                return _task_out(task)
        task = a2a_service.run_internal_task(db, task)
    db.commit()
    return _task_out(task)


@router.get("/a2a/trace/{trace_id}")
def a2a_trace(trace_id: str, db: Session = Depends(get_db)):
    """调用链查询：按 trace_id 返回一次请求的完整 A2A 任务链（父子关系、状态、耗时）。"""
    rows = (db.query(A2ATask).filter(A2ATask.trace_id == trace_id)
            .order_by(A2ATask.created_at.asc()).all())
    nodes = []
    for t in rows:
        dur_ms = None
        if t.created_at and t.updated_at:
            dur_ms = int((t.updated_at - t.created_at).total_seconds() * 1000)
        nodes.append({
            "id": t.id, "parent_id": t.parent_task_id or None,
            "depth": t.depth, "direction": t.direction,
            "agent": t.agent_name or None, "peer": t.peer_name or None,
            "state": t.state, "message": (t.message or "")[:120],
            "result": (t.result or t.error or "")[:160],
            "run_id": t.run_id or None, "duration_ms": dur_ms,
            "created_at": str(t.created_at),
        })
    # 按 parent 组树形结构（根节点 = parent_id 为空或父不在本链）
    by_id = {n["id"]: n for n in nodes}
    by_parent: dict[str | None, list[dict]] = {}
    for n in nodes:
        p = n["parent_id"] if n["parent_id"] in by_id else None
        by_parent.setdefault(p, []).append(n)
    def grow(p):
        return [{**n, "children": grow(n["id"])} for n in by_parent.get(p, [])]
    return {"trace_id": trace_id, "total": len(nodes), "tree": grow(None)}


@router.get("/a2a/traces")
def a2a_trace_list(limit: int = 20, db: Session = Depends(get_db)):
    """最近调用链列表（供用户选择要查的 trace）。"""
    rows = (db.query(A2ATask.trace_id)
            .filter(A2ATask.trace_id != "")
            .order_by(A2ATask.created_at.desc()).all())
    seen, out = set(), []
    for (tid,) in rows:
        if tid in seen:
            continue
        seen.add(tid)
        tasks = db.query(A2ATask).filter(A2ATask.trace_id == tid).all()
        out.append({
            "trace_id": tid, "task_count": len(tasks),
            "agents": sorted({t.agent_name for t in tasks if t.agent_name}),
            "states": sorted({t.state for t in tasks}),
            "latest_at": str(max((t.created_at for t in tasks), default="")),
        })
        if len(out) >= limit:
            break
    return out


@router.get("/a2a/tasks/{task_id}", response_model=A2ATaskOut)
def a2a_get(task_id: str, db: Session = Depends(get_db)):
    t = db.query(A2ATask).filter(A2ATask.id == task_id).first()
    if not t:
        raise HTTPException(404, "任务不存在")
    return _task_out(t)


@router.post("/a2a/tasks/{task_id}/cancel", response_model=A2ATaskOut)
def a2a_cancel(task_id: str, db: Session = Depends(get_db)):
    t = a2a_service.cancel_task(db, task_id)
    if not t:
        raise HTTPException(404, "任务不存在")
    return _task_out(t)


class PeerIn(BaseModel):
    name: str = ""              # 可留空：自动发现时从 Agent Card 取
    base_url: str
    description: str = ""      # 这个外部 Agent 能干什么（发现失败时手填）
    category: str = ""          # 分类，留空则按 description 自动归类
    auth_type: str = "bearer"
    auth_token: str = ""
    direction: str = "outbound"
    data_policy: dict = Field(default_factory=dict)
    rate_limit_rpm: int = 60
    auto_discover: bool = True  # 是否自动从 Agent Card 发现（默认开）


class PeerDiscoverIn(BaseModel):
    base_url: str
    auth_token: str = ""
    auth_type: str = "bearer"


@router.post("/a2a/peers/discover")
def discover_peer_card(body: PeerDiscoverIn):
    """预览发现：从外部 Agent Card 自动读取名称/简介/技能（不落库）。"""
    from ..services.a2a_card_client import discover_card

    headers = {"Authorization": f"Bearer {body.auth_token}"} if (
        body.auth_type == "bearer" and body.auth_token) else {}
    return discover_card(body.base_url, headers=headers)


@router.post("/a2a/peers")
def create_peer(body: PeerIn, db: Session = Depends(get_db)):
    from ..services.skill_catalog import classify
    from ..services.a2a_card_client import discover_card

    name, desc, cat, skills, card_url, discovered = (
        body.name, body.description, body.category, [], "", False)
    # 自动发现：从 Agent Card 拉取能力信息（用户只需填 base_url）
    if body.auto_discover:
        headers = {"Authorization": f"Bearer {body.auth_token}"} if (
            body.auth_type == "bearer" and body.auth_token) else {}
        card = discover_card(body.base_url, headers=headers)
        if card.get("ok"):
            discovered = True
            card_url = card.get("card_url", "")
            name = name or card.get("name") or ""
            desc = desc or card.get("description") or ""
            skills = card.get("skills", [])
            cat = cat or classify(f"{name} {desc} " + " ".join(s.get("name", "") for s in skills))
    if not name:
        raise HTTPException(422, "未能从 Agent Card 自动获取名称，请手动填写 name")
    if db.query(A2APeer).filter(A2APeer.name == name).first():
        raise HTTPException(409, f"Peer '{name}' 已存在")
    cat = (cat or "").strip() or classify(f"{name} {desc}")
    peer = A2APeer(
        id=new_id("peer"), name=name, base_url=body.base_url,
        description=desc, category=cat, skills=skills,
        card_url=card_url, discovered=discovered,
        auth_type=body.auth_type, auth_token=body.auth_token, direction=body.direction,
        data_policy=body.data_policy, rate_limit_rpm=body.rate_limit_rpm,
    )
    db.add(peer)
    audit(db, "peer.create", target=f"peer:{name}",
          detail={"base_url": body.base_url, "direction": body.direction,
                  "discovered": discovered, "skills": len(skills)})
    db.flush()
    db.commit()
    return {"id": peer.id, "name": peer.name, "category": peer.category,
            "discovered": discovered, "skill_count": len(skills)}


@router.get("/a2a/peers")
def list_peers(db: Session = Depends(get_db)):
    out = []
    for p in db.query(A2APeer).order_by(A2APeer.category, A2APeer.name).all():
        out.append({
            "id": p.id, "name": p.name, "base_url": p.base_url,
            "description": p.description, "category": p.category,
            "skills": p.skills or [], "card_url": p.card_url,
            "discovered": p.discovered,
            "direction": p.direction, "enabled": p.enabled,
        })
    return out


@router.post("/a2a/peers/{peer_id}/refresh-card")
def refresh_peer_card(peer_id: str, db: Session = Depends(get_db)):
    """重新发现外部 Peer 的 Agent Card，更新能力信息。"""
    from ..services.a2a_card_client import discover_card
    from ..services.skill_catalog import classify

    p = db.query(A2APeer).filter(A2APeer.id == peer_id).first()
    if not p:
        raise HTTPException(404, "Peer 不存在")
    headers = {"Authorization": f"Bearer {p.auth_token}"} if (
        p.auth_type == "bearer" and p.auth_token) else {}
    card = discover_card(p.base_url, headers=headers)
    if not card.get("ok"):
        raise HTTPException(422, f"发现失败: {card.get('error')}")
    p.description = card.get("description") or p.description
    p.skills = card.get("skills", [])
    p.card_url = card.get("card_url", "")
    p.discovered = True
    p.category = classify(f"{p.name} {p.description} " +
                          " ".join(s.get("name", "") for s in p.skills))
    db.commit()
    return {"ok": True, "name": p.name, "description": p.description,
            "skills": p.skills, "category": p.category}


@router.delete("/a2a/peers/{peer_id}")
def delete_peer(peer_id: str, db: Session = Depends(get_db)):
    p = db.query(A2APeer).filter(A2APeer.id == peer_id).first()
    if not p:
        raise HTTPException(404, "Peer 不存在")
    name = p.name
    db.delete(p)
    audit(db, "peer.delete", target=f"peer:{name}")
    db.commit()
    return {"ok": True, "name": name}


# ══ MCP 市场 ══

class MCPIn(BaseModel):
    name: str
    description: str = ""
    transport: str = "http"      # http | sse | stdio
    endpoint: str = ""
    command: str = ""
    env: dict = Field(default_factory=dict)
    headers: dict = Field(default_factory=dict)  # HTTP 自定义请求头（鉴权）
    enabled: bool = True


@router.get("/mcp/servers")
def mcp_list(db: Session = Depends(get_db)):
    from ..services import mcp_service
    return [mcp_service.to_dict(s) for s in
            db.query(MCPServer).order_by(MCPServer.created_at.desc()).all()]


@router.get("/mcp/categories")
def mcp_categories():
    return [
        {"key": "文件与系统", "label": "文件与系统"}, {"key": "数据与数据库", "label": "数据与数据库"},
        {"key": "网络与搜索", "label": "网络与搜索"}, {"key": "开发工具", "label": "开发工具"},
        {"key": "知识与文档", "label": "知识与文档"}, {"key": "通讯与协作", "label": "通讯与协作"},
        {"key": "其他", "label": "其他"},
    ]


def _create_mcp_server(db: Session, name: str, description: str, transport: str,
                       endpoint: str, command: str, env: dict, headers: dict | None = None,
                       enabled: bool = True) -> dict:
    """接入单个 MCP Server 的内部实现（供表单与 JSON 导入复用）。"""
    import re
    from ..services import mcp_service

    if not re.match(r"^[a-zA-Z0-9][a-zA-Z0-9_-]{1,63}$", name):
        raise HTTPException(422, f"名称「{name}」只能用字母、数字、连字符、下划线（2-64 字符）")
    if db.query(MCPServer).filter(MCPServer.name == name).first():
        raise HTTPException(409, f"MCP Server '{name}' 已存在")
    if transport in ("http", "sse") and not endpoint:
        raise HTTPException(422, f"{name}: HTTP/SSE 传输必须提供 url")
    if transport == "stdio" and not command:
        raise HTTPException(422, f"{name}: stdio 传输必须提供 command")

    srv = MCPServer(
        id=new_id("mcp"), name=name, description=description,
        category=mcp_service.classify(description),
        transport=transport, endpoint=endpoint, command=command,
        env_json=env, headers_json=headers or {}, enabled=enabled,
    )
    db.add(srv)
    db.flush()
    result = mcp_service.connect_server(db, srv)
    audit(db, "mcp.create", target=f"mcp:{name}",
          detail={"transport": transport, "connected": result.get("ok")})
    db.commit()
    return {"id": srv.id, **mcp_service.to_dict(srv), "connect": result}


@router.post("/mcp/servers")
def mcp_create(body: MCPIn, db: Session = Depends(get_db)):
    """接入 MCP Server：先连接发现工具，再落库并注册工具。"""
    return _create_mcp_server(
        db, name=body.name, description=body.description, transport=body.transport,
        endpoint=body.endpoint, command=body.command, env=body.env,
        headers=body.headers, enabled=body.enabled,
    )


class MCPImportIn(BaseModel):
    config: str  # 粘贴的 JSON 文本（mcpServers 标准格式）


@router.post("/mcp/import")
def mcp_import(body: MCPImportIn, db: Session = Depends(get_db)):
    """从 MCP 标准 JSON 配置批量导入（Claude Desktop / Cursor 等格式）。

    支持：
    - {"mcpServers": {"name": {"command": "...", "args": [...]}}}
    - {"mcpServers": {"name": {"url": "http://..."}}}
    - 直接是 {"name": {...}} 也可以
    """
    import json as _json

    raw = (body.config or "").strip()
    if not raw:
        raise HTTPException(422, "配置内容为空")
    try:
        data = _json.loads(raw)
    except Exception as exc:
        raise HTTPException(422, f"JSON 解析失败: {exc}")
    # 取 mcpServers 节点（或直接当映射）
    servers = data.get("mcpServers", data) if isinstance(data, dict) else None
    if not isinstance(servers, dict) or not servers:
        raise HTTPException(422, "未找到 mcpServers 配置（应是一个 {名称: 配置} 的对象）")

    results = []
    for name, cfg in servers.items():
        try:
            if not isinstance(cfg, dict):
                results.append({"name": name, "ok": False, "error": "配置不是对象"})
                continue
            # 判定传输：有 url → http/sse，有 command → stdio
            url = cfg.get("url") or ""
            command = cfg.get("command") or ""
            args = cfg.get("args") or []
            env = cfg.get("env") or {}
            headers = cfg.get("headers") or {}
            if url:
                transport = "sse" if cfg.get("transport") == "sse" else "http"
                endpoint, cmd = url, ""
            elif command:
                transport, endpoint = "stdio", ""
                # command + args 拼成一条可执行的 shell 命令
                import shlex
                cmd = " ".join([command] + [shlex.quote(str(a)) for a in args])
            else:
                results.append({"name": name, "ok": False, "error": "缺少 url 或 command"})
                continue
            out = _create_mcp_server(
                db, name=name, description=cfg.get("description", ""),
                transport=transport, endpoint=endpoint, command=cmd,
                env=env, headers=headers, enabled=cfg.get("disabled") is not True,
            )
            results.append({"name": name, "ok": bool(out.get("connect", {}).get("ok")),
                            "tool_count": out.get("tool_count", 0),
                            "error": (out.get("connect", {}).get("error") or "")[:200]})
        except HTTPException as he:
            results.append({"name": name, "ok": False, "error": str(he.detail)})
        except Exception as exc:
            results.append({"name": name, "ok": False, "error": f"{type(exc).__name__}: {exc}"})
    return {"imported": len(servers), "results": results}


@router.post("/mcp/servers/{sid}/refresh")
def mcp_refresh(sid: str, db: Session = Depends(get_db)):
    """重新连接并刷新 MCP Server 的工具列表。"""
    from ..services import mcp_service

    srv = db.query(MCPServer).filter(MCPServer.id == sid).first()
    if not srv:
        raise HTTPException(404, "MCP Server 不存在")
    result = mcp_service.connect_server(db, srv, refresh=True)
    return {"ok": result.get("ok"), **mcp_service.to_dict(srv)}


@router.put("/mcp/servers/{sid}/enabled")
def mcp_set_enabled(sid: str, body: dict, db: Session = Depends(get_db)):
    """单独启停 MCP Server（不影响其它配置），并同步工具注册。"""
    from ..services import mcp_service, tool_registry

    srv = db.query(MCPServer).filter(MCPServer.id == sid).first()
    if not srv:
        raise HTTPException(404, "MCP Server 不存在")
    srv.enabled = bool(body.get("enabled", srv.enabled))
    # 同步工具注册：停用时注销，启用时重新注册（需已连接）
    if srv.enabled:
        mcp_service.register_mcp_tools(db, srv)
    else:
        for key in [k for k, t in tool_registry.TOOLS.items()
                    if t.get("source") == "mcp" and k.startswith(f"mcp_{srv.name}_")]:
            tool_registry.TOOLS.pop(key, None)
    mcp_service.save_config(srv)   # 文件优先：启停状态落盘
    db.commit()
    return mcp_service.to_dict(srv)


@router.put("/mcp/servers/{sid}")
def mcp_update(sid: str, body: MCPIn, db: Session = Depends(get_db)):
    """修改 MCP Server 配置（连接信息变更时需 refresh）。"""
    from ..services import mcp_service

    srv = db.query(MCPServer).filter(MCPServer.id == sid).first()
    if not srv:
        raise HTTPException(404, "MCP Server 不存在")
    for k, v in (("description", body.description), ("transport", body.transport),
                 ("endpoint", body.endpoint), ("command", body.command),
                 ("env_json", body.env), ("headers_json", body.headers),
                 ("enabled", body.enabled)):
        setattr(srv, k, v)
    srv.category = mcp_service.classify(body.description)
    mcp_service.save_config(srv)   # 文件优先
    db.commit()
    return mcp_service.to_dict(srv)


@router.delete("/mcp/servers/{sid}")
def mcp_delete(sid: str, db: Session = Depends(get_db)):
    from ..services import tool_registry, artifact_store

    srv = db.query(MCPServer).filter(MCPServer.id == sid).first()
    if not srv:
        raise HTTPException(404, "MCP Server 不存在")
    name = srv.name
    # 注销该 Server 的工具
    for key in [k for k, t in tool_registry.TOOLS.items() if t.get("source") == "mcp"
                and k.startswith(f"mcp_{name}_")]:
        tool_registry.TOOLS.pop(key, None)
    db.delete(srv)
    artifact_store.delete_mcp_config(name)   # 删除项目 mcp/ 目录配置
    audit(db, "mcp.delete", target=f"mcp:{name}")
    db.commit()
    return {"ok": True, "name": name}


# ══ 主 Agent 编排对话 ══

class OrchOut(BaseModel):
    session_id: str
    reply: str
    delegations: list
    trace_id: str
    title: str
    history: list
    reasoning: str = ""  # 思考链（默认收起，用户点开才看）


@router.post("/orchestrator/sessions")
def orch_start(db: Session = Depends(get_db)):
    """创建通用主 Agent 会话（智能对话统一入口，无需选 Agent）。"""
    from ..services import orchestrator_service

    s = orchestrator_service.start_session(db)
    db.commit()
    return {"session_id": s.id, "title": s.title, "trace_id": s.trace_id}


@router.get("/orchestrator/sessions")
def orch_list(db: Session = Depends(get_db)):
    """历史会话列表（按最近更新倒序；先按轻量列取 ID 避免大 history JSON 撑爆 MySQL sort_buffer）。"""
    from ..models import OrchestratorSession

    ordered_ids = [
        r[0]
        for r in (
            db.query(OrchestratorSession.id)
            .order_by(OrchestratorSession.updated_at.desc())
            .limit(100)
            .all()
        )
    ]
    if not ordered_ids:
        return []
    row_map = {
        s.id: s
        for s in db.query(OrchestratorSession)
        .filter(OrchestratorSession.id.in_(ordered_ids))
        .all()
    }
    rows = [row_map[sid] for sid in ordered_ids if sid in row_map]
    return [{
        "session_id": s.id, "title": s.title,
        "updated_at": str(s.updated_at), "trace_id": s.trace_id,
        "message_count": len(s.history or []),
        "preview": next((m.get("content", "")[:60] for m in reversed(s.history or [])
                         if m.get("role") == "assistant"), ""),
    } for s in rows]


@router.delete("/orchestrator/sessions/{sid}")
def orch_delete(sid: str, db: Session = Depends(get_db)):
    from ..models import OrchestratorSession
    from ..plugins.builtin import delete_stm_session_storage
    from ..services.chat_queue import queue

    s = db.query(OrchestratorSession).filter(OrchestratorSession.id == sid).first()
    if not s:
        raise HTTPException(404, "会话不存在")
    queue.cancel_session(sid)
    delete_stm_session_storage(f"orchestrator:{sid}")
    db.delete(s)
    db.commit()
    return {"ok": True}


@router.post("/orchestrator/sessions/{sid}/chat", response_model=OrchOut)
def orch_chat(sid: str, body: DialogReplyIn, db: Session = Depends(get_db)):
    """非流式对话（向后兼容）。"""
    from ..models import OrchestratorSession
    from ..services import orchestrator_service

    s = db.query(OrchestratorSession).filter(OrchestratorSession.id == sid).first()
    if not s:
        raise HTTPException(404, "会话不存在")
    result = orchestrator_service.chat(db, s, body.text, model=body.model)
    db.commit()
    return OrchOut(session_id=sid, reply=result["reply"], delegations=result["delegations"],
                   trace_id=result["trace_id"], title=s.title, history=s.history,
                   reasoning=result.get("reasoning", ""))


@router.post("/orchestrator/sessions/{sid}/chat/stream")
def orch_chat_stream(sid: str, body: DialogReplyIn, db: Session = Depends(get_db)):
    """后台任务式流式对话：任务在后台线程执行，SSE 只转发事件。

    前端切换会话/页面断开 SSE 不会中断后台任务；重连可从事件缓冲续读。
    """
    import threading
    from fastapi.responses import StreamingResponse
    from ..models import OrchestratorSession
    from ..services import orchestrator_service
    from ..services.chat_queue import queue
    from ..db import get_session_factory
    from ..services.audit_service import audit

    s = db.query(OrchestratorSession).filter(OrchestratorSession.id == sid).first()
    if not s:
        raise HTTPException(404, "会话不存在")
    msg = queue.submit(sid, body.text)
    selected_model = (body.model or "").strip()

    def frame(obj: dict) -> str:
        return f"data: {json.dumps(obj, ensure_ascii=False)}\n\n"

    def background_run():
        """后台线程：用独立 db session 执行任务，事件写入队列缓冲。"""
        bg_db = get_session_factory()()
        try:
            bg_s = bg_db.query(OrchestratorSession).filter(OrchestratorSession.id == sid).first()
            if not bg_s:
                queue.finish(sid, msg.id, "failed", "会话不存在")
                return
            queue.append_event(msg.id, {"type": "queued", "message_id": msg.id,
                                        "pending": len(queue.session_pending(sid))})
            if not queue.wait_and_acquire(sid, msg.id, timeout=180):
                state = queue.status(msg.id)
                queue.append_event(msg.id, {
                    "type": "canceled" if state and state["canceled"] else "error",
                    "message_id": msg.id,
                    "message": "已取消" if state and state["canceled"] else "排队超时"})
                queue.finish(sid, msg.id, "canceled" if state and state["canceled"] else "failed")
                return
            try:
                # event_sink：子 Agent 与阻塞型交互（ask_user / plan）的实时事件直接写入 SSE 缓冲
                def _sink(payload: dict):
                    if payload.get("phase") == "sub" or payload.get("type") in ("ask_user", "ask_user_resolved", "plan"):
                        queue.append_event(msg.id, payload)
                for ev in orchestrator_service.chat_stream(
                    bg_db, bg_s, msg.text, msg.id, msg.cancel, event_sink=_sink, model=selected_model
                ):
                    # chat_stream yield 的是 SSE 帧字符串（data: ...），转成 dict 存入缓冲
                    try:
                        payload = json.loads(ev.replace("data: ", "", 1).strip())
                        queue.append_event(msg.id, payload)
                    except Exception:
                        queue.append_event(msg.id, {"type": "raw", "data": ev})
                queue.finish(sid, msg.id, "done")
                audit(bg_db, "orchestrator.turn", target=f"orch:{sid}", detail={"async": True, "msg": msg.id})
                bg_db.commit()
            except Exception as exc:
                queue.append_event(msg.id, {"type": "error", "message": str(exc), "message_id": msg.id})
                queue.finish(sid, msg.id, "failed", str(exc))
        finally:
            bg_db.close()

    # 启动后台线程（daemon：进程退出时不阻塞；任务状态仍落库）
    threading.Thread(target=background_run, daemon=True, name=f"orch-{sid}-{msg.id}").start()

    def gen():
        # SSE 消费者：从事件缓冲转发；前端断开只结束消费，后台任务不受影响
        for ev in queue.iter_events(msg.id, start_index=0):
            yield frame(ev)

    return StreamingResponse(gen(), media_type="text/event-stream",
                             headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})


@router.get("/orchestrator/messages/{mid}/stream")
def orch_message_stream(mid: str, from_index: int = 0):
    """重连某个后台任务的 SSE 事件流（前端切回会话时续读进度）。"""
    from fastapi.responses import StreamingResponse
    from ..services.chat_queue import queue

    snap = queue.message_snapshot(mid)
    if not snap:
        raise HTTPException(404, "消息不存在")

    def frame(obj: dict) -> str:
        return f"data: {json.dumps(obj, ensure_ascii=False)}\n\n"

    def gen():
        for ev in queue.iter_events(mid, start_index=from_index):
            yield frame(ev)

    return StreamingResponse(gen(), media_type="text/event-stream",
                             headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})


@router.get("/orchestrator/running")
def orch_running_sessions():
    """返回正在执行任务的会话列表（供前端会话列表显示转圈/完成状态）。"""
    from ..services.chat_queue import queue

    return queue.running_sessions()


@router.get("/orchestrator/messages/{mid}")
def orch_message_status(mid: str):
    """消息队列状态查询。"""
    from ..services.chat_queue import queue

    status = queue.status(mid)
    if not status:
        raise HTTPException(404, "消息不存在")
    return status


@router.get("/orchestrator/messages/{mid}/snapshot")
def orch_message_snapshot(mid: str):
    """返回单个后台任务的最新事件快照（供前端切回会话时无竞态重建进度）。"""
    from ..services.chat_queue import queue

    snap = queue.message_snapshot(mid)
    if not snap:
        raise HTTPException(404, "消息不存在")
    return snap


@router.post("/orchestrator/messages/{mid}/cancel")
def orch_cancel_message(mid: str):
    """中断单条消息（排队中直接取消；执行中在下一个流式 chunk 停止）。"""
    from ..services.chat_queue import queue

    ok = queue.cancel(mid)
    return {"ok": ok, "status": queue.status(mid)}


@router.post("/orchestrator/sessions/{sid}/cancel")
def orch_cancel_session(sid: str):
    """中断会话内所有排队/执行中的消息。"""
    from ..services.chat_queue import queue

    return {"cancelled": queue.cancel_session(sid)}


@router.get("/orchestrator/sessions/{sid}/pending")
def orch_pending(sid: str):
    from ..services.chat_queue import queue

    return {"pending": queue.session_pending(sid)}


@router.get("/orchestrator/sessions/{sid}")
def orch_get(sid: str, db: Session = Depends(get_db)):
    from ..models import OrchestratorSession

    s = db.query(OrchestratorSession).filter(OrchestratorSession.id == sid).first()
    if not s:
        raise HTTPException(404, "会话不存在")
    return {"session_id": s.id, "title": s.title, "trace_id": s.trace_id, "history": s.history}



@router.get("/orchestrator/agents")
def orch_agents(db: Session = Depends(get_db)):
    from ..services import asset_sync, orchestrator_service

    asset_sync.sync_agents(db)
    return orchestrator_service.list_orchestrators_for_ui(db)


# ══ 计量与审计 ══

@router.get("/usage")
def usage(subject: str | None = None, db: Session = Depends(get_db)):
    return get_usage(db, subject)


@router.get("/audit")
def audit_events(limit: int = 50, db: Session = Depends(get_db)):
    from ..models import AuditEvent
    rows = db.query(AuditEvent).order_by(AuditEvent.created_at.desc()).limit(min(limit, 200)).all()
    return [{"id": r.id, "action": r.action, "actor": r.actor, "target": r.target,
             "detail": r.detail, "created_at": str(r.created_at)} for r in rows]


def _extract_run_meta(r: AgentRun, agent_map: dict[str, str], a2a_run_ids: set[str]) -> dict:
    tu = r.token_usage if isinstance(r.token_usage, dict) else {}
    ctx_u = tu.get("context_usage") if isinstance(tu.get("context_usage"), dict) else {}
    raw_src = str(tu.get("source") or "")
    if r.id in a2a_run_ids:
        src = "a2a"
    elif raw_src == "chat" or r.agent_id == "orchestrator":
        src = "chat"
    else:
        src = "playground"
    src_label = {"chat": "智能对话", "a2a": "A2A 委托", "playground": "Playground"}.get(src, src)

    duration_ms = int(tu.get("duration_ms") or 0)
    if duration_ms <= 0 and r.created_at and r.finished_at:
        try:
            delta = int((r.finished_at - r.created_at).total_seconds() * 1000)
            if delta > 0:
                duration_ms = delta
        except Exception:
            pass

    steps = r.steps if isinstance(r.steps, list) else []
    if duration_ms <= 0 and steps:
        duration_ms = sum(int(s.get("ms") or 0) for s in steps if isinstance(s, dict))

    model = str(tu.get("model") or ctx_u.get("model") or "")
    if not model:
        for s in steps:
            if isinstance(s, dict) and s.get("model"):
                model = str(s["model"])
                break

    tools_used: list[str] = []
    skip_steps = {"rag", "llm", "fallback", "before_tool", "after_tool", "before_llm", "after_llm",
                  "agent/pre-step", "agent/after-llm", "rag/before", "rag/after", "slash_command"}
    for s in steps:
        if not isinstance(s, dict):
            continue
        act = str(s.get("action") or s.get("step") or "").strip()
        if act and act not in skip_steps and act not in tools_used:
            tools_used.append(act)

    in_tok = int(tu.get("input_tokens") or 0)
    out_tok = int(tu.get("output_tokens") or 0)
    tok_total = (in_tok + out_tok) or int(ctx_u.get("total_tokens") or 0)
    agent_name = agent_map.get(r.agent_id) or ("主 Agent（智能对话）" if r.agent_id == "orchestrator" else r.agent_id)
    return {
        "agent_name": agent_name,
        "source": src,
        "source_label": src_label,
        "model": model,
        "duration_ms": duration_ms,
        "steps_count": len(steps),
        "tools_used": tools_used[:8],
        "input_tokens": in_tok,
        "output_tokens": out_tok,
        "tokens_total": tok_total,
        "context_usage": ctx_u,
    }


@router.get("/runs")
def list_agent_runs(
    agent: str = "",
    status: str = "",
    source: str = "",
    q: str = "",
    limit: int = 30,
    offset: int = 0,
    db: Session = Depends(get_db),
):
    """治理运行日志列表：汇总主 Agent（智能对话）、Playground 与 A2A 委托的每一次 Agent 运行。"""
    from sqlalchemy import func, or_

    agent_rows = db.query(Agent.id, Agent.name).all()
    agent_map: dict[str, str] = {aid: aname for aid, aname in agent_rows}
    a2a_run_ids = {
        rid for (rid,) in db.query(A2ATask.run_id).filter(A2ATask.run_id != "").all() if rid
    }

    qry = db.query(AgentRun)
    if agent:
        matched_ids = [aid for aid, aname in agent_map.items() if aid == agent or aname == agent]
        if matched_ids:
            qry = qry.filter(AgentRun.agent_id.in_(matched_ids))
        else:
            qry = qry.filter(AgentRun.agent_id == agent)
    if status:
        qry = qry.filter(AgentRun.status == status)
    if q.strip():
        like = f"%{q.strip()}%"
        qry = qry.filter(
            or_(
                AgentRun.id.ilike(like),
                AgentRun.input_text.ilike(like),
                AgentRun.output_text.ilike(like),
                AgentRun.error.ilike(like),
            )
        )
    if source == "a2a":
        qry = qry.filter(AgentRun.id.in_(a2a_run_ids)) if a2a_run_ids else qry.filter(AgentRun.id == "__none__")

    total = qry.count()
    # 统计概览
    st_rows = qry.with_entities(AgentRun.status, func.count(AgentRun.id)).group_by(AgentRun.status).all()
    st_counts = {st: cnt for st, cnt in st_rows}

    lim = max(1, min(limit, 100))
    off = max(0, offset)
    if source in ("chat", "playground"):
        # source=chat/playground 需按 token_usage.source 区分
        candidates = qry.order_by(AgentRun.created_at.desc()).limit(500).all()
        filtered_rows = []
        for r in candidates:
            meta = _extract_run_meta(r, agent_map, a2a_run_ids)
            if meta["source"] == source:
                filtered_rows.append((r, meta))
        total = len(filtered_rows)
        st_counts = {}
        for r, _m in filtered_rows:
            st_counts[r.status] = st_counts.get(r.status, 0) + 1
        page_pairs = filtered_rows[off : off + lim]
    else:
        rows = qry.order_by(AgentRun.created_at.desc()).offset(off).limit(lim).all()
        page_pairs = [(r, _extract_run_meta(r, agent_map, a2a_run_ids)) for r in rows]

    durations = [m["duration_ms"] for _r, m in page_pairs if m["duration_ms"] > 0]
    avg_ms = int(sum(durations) / len(durations)) if durations else 0

    items = []
    for r, meta in page_pairs:
        items.append({
            "id": r.id,
            "agent_id": r.agent_id,
            "agent_name": meta["agent_name"],
            "agent_version": r.agent_version,
            "status": r.status,
            "source": meta["source"],
            "source_label": meta["source_label"],
            "model": meta["model"],
            "input_preview": (r.input_text or "").replace("\n", " ")[:140],
            "output_preview": (r.output_text or "").replace("\n", " ")[:160],
            "error": (r.error or "")[:200],
            "steps_count": meta["steps_count"],
            "tools_used": meta["tools_used"],
            "files_count": len(r.files or []),
            "duration_ms": meta["duration_ms"],
            "input_tokens": meta["input_tokens"],
            "output_tokens": meta["output_tokens"],
            "tokens_total": meta["tokens_total"],
            "created_at": str(r.created_at),
            "finished_at": str(r.finished_at) if r.finished_at else "",
        })

    # 有运行记录的 Agent 筛选列表（按名称去重）
    used_agent_ids = [aid for (aid,) in db.query(AgentRun.agent_id).distinct().all() if aid]
    seen_names: set[str] = set()
    agent_options = []
    for aid in used_agent_ids:
        aname = agent_map.get(aid) or ("主 Agent（智能对话）" if aid == "orchestrator" else aid)
        if aname not in seen_names:
            seen_names.add(aname)
            agent_options.append({"id": aid, "name": aname})
    agent_options.sort(key=lambda x: x["name"].lower())

    return {
        "total": total,
        "limit": lim,
        "offset": off,
        "stats": {
            "total": total,
            "succeeded": st_counts.get("succeeded", 0),
            "failed": st_counts.get("failed", 0),
            "running": st_counts.get("running", 0),
            "avg_duration_ms": avg_ms,
        },
        "agents": agent_options,
        "items": items,
    }


@router.get("/runs/{run_id}")
def get_agent_run_detail(run_id: str, db: Session = Depends(get_db)):
    """获取单次 Agent 运行的完整详情（输入、输出、步骤轨迹、插件/工具观测、交付文件、Token 与 A2A 关联）。"""
    r = db.query(AgentRun).filter(AgentRun.id == run_id).first()
    if not r:
        raise HTTPException(404, f"运行记录不存在: {run_id}")
    agent_map = {aid: aname for aid, aname in db.query(Agent.id, Agent.name).all()}
    task = db.query(A2ATask).filter(A2ATask.run_id == r.id).first()
    a2a_run_ids = {r.id} if task else set()
    meta = _extract_run_meta(r, agent_map, a2a_run_ids)
    return {
        "id": r.id,
        "agent_id": r.agent_id,
        "agent_name": meta["agent_name"],
        "agent_version": r.agent_version,
        "status": r.status,
        "source": meta["source"],
        "source_label": meta["source_label"],
        "model": meta["model"],
        "input_text": r.input_text or "",
        "output_text": r.output_text or "",
        "error": r.error or "",
        "steps": r.steps or [],
        "files": r.files or [],
        "token_usage": r.token_usage or {},
        "context_usage": meta["context_usage"],
        "duration_ms": meta["duration_ms"],
        "input_tokens": meta["input_tokens"],
        "output_tokens": meta["output_tokens"],
        "tokens_total": meta["tokens_total"],
        "created_at": str(r.created_at),
        "finished_at": str(r.finished_at) if r.finished_at else "",
        "a2a_task": (
            {
                "id": task.id,
                "trace_id": task.trace_id,
                "direction": task.direction,
                "agent_name": task.agent_name,
                "parent_task_id": task.parent_task_id,
                "state": task.state,
            }
            if task
            else None
        ),
    }


# ══ 交付文件：Skill 脚本生成的报告等产物 ══

class AskReplyIn(BaseModel):
    answer: str = ""
    canceled: bool = False


@router.post("/interactions/ask/{ask_id}/reply")
def reply_pending_ask(ask_id: str, body: AskReplyIn):
    """静默回传用户在确认卡片中的选择/自定义输入，唤醒阻塞等待中的 Agent 线程继续执行。"""
    from ..services import p1_tools_service

    res = p1_tools_service.resolve_ask_user(ask_id, answer=body.answer, canceled=body.canceled)
    if not res.get("ok"):
        raise HTTPException(404, res.get("error") or "确认请求不存在或已过期")
    return res


@router.get("/interactions/ask/pending")
def list_pending_asks(session_key: str = ""):
    from ..services import p1_tools_service

    return {"items": p1_tools_service.get_pending_asks(session_key=session_key)}


@router.get("/notifications")
def list_notifications(limit: int = 50):
    """查询平台站内通知收件箱（由 send_notification 写入）。"""
    from ..services import p2_tools_service

    return {"items": p2_tools_service.list_inbox_notifications(limit=limit)}


@router.delete("/notifications")
def clear_notifications():
    """清空站内通知收件箱。"""
    from ..services import p2_tools_service

    with p2_tools_service._NOTIFY_LOCK:
        fp = p2_tools_service._notify_dir() / "inbox.json"
        if fp.is_file():
            fp.write_text("[]", encoding="utf-8")
    return {"ok": True}


class ScheduleCreateIn(BaseModel):
    name: str
    prompt: str
    cron: str = ""
    delay_seconds: int = 0
    run_at: str = ""
    agent_name: str = "orchestrator"
    notify_channel: str = "in_app"


class ScheduleToggleIn(BaseModel):
    enabled: bool | None = None


@router.get("/schedules")
def list_schedules_api():
    """查询所有已配置的定时/周期任务及通知渠道。"""
    from ..services import p2_tools_service

    with p2_tools_service._SCHED_LOCK:
        items = p2_tools_service._load_schedules()
        running = sorted(p2_tools_service._RUNNING_SCHED_IDS)
    channels = list(p2_tools_service._load_channels().keys())
    return {"items": list(reversed(items)), "running_ids": running, "channels": channels}


@router.post("/schedules")
def create_schedule_api(body: ScheduleCreateIn, db: Session = Depends(get_db)):
    from ..services import p2_tools_service

    out = p2_tools_service.schedule_task(
        db,
        None,
        action="create",
        name=body.name,
        prompt=body.prompt,
        cron=body.cron,
        delay_seconds=body.delay_seconds,
        run_at=body.run_at,
        agent_name=body.agent_name,
        notify_channel=body.notify_channel,
    )
    if not out.startswith("[schedule_task]"):
        raise HTTPException(400, out)
    return {"ok": True, "message": out}


@router.post("/schedules/{task_id}/toggle")
def toggle_schedule_api(task_id: str, body: ScheduleToggleIn | None = None, db: Session = Depends(get_db)):
    from ..services import p2_tools_service

    en = body.enabled if body is not None else None
    out = p2_tools_service.schedule_task(db, None, action="toggle", task_id=task_id, enabled=en)
    if not out.startswith("[schedule_task]"):
        raise HTTPException(404, out)
    return {"ok": True, "message": out}


@router.post("/schedules/{task_id}/run")
def run_schedule_now_api(task_id: str):
    """在后台线程立即触发一次定时任务执行（避免阻塞前端请求）。"""
    import threading as _th
    from ..services import p2_tools_service

    with p2_tools_service._SCHED_LOCK:
        items = p2_tools_service._load_schedules()
        if not any(x["id"] == task_id for x in items):
            raise HTTPException(404, f"定时任务不存在: {task_id}")
        if task_id in p2_tools_service._RUNNING_SCHED_IDS:
            return {"ok": True, "status": "already_running", "message": "任务正在执行中"}
    _th.Thread(target=p2_tools_service._execute_scheduled_item, args=(task_id,), daemon=True).start()
    return {"ok": True, "status": "started", "message": f"已在后台启动任务 {task_id}"}


@router.delete("/schedules/{task_id}")
def delete_schedule_api(task_id: str, db: Session = Depends(get_db)):
    from ..services import p2_tools_service

    out = p2_tools_service.schedule_task(db, None, action="delete", task_id=task_id)
    if not out.startswith("[schedule_task]"):
        raise HTTPException(404, out)
    return {"ok": True, "message": out}


@router.get("/files/{run_key}")
def list_files(run_key: str):
    """列出某次运行生成的交付文件。"""
    from ..services.artifact_files import list_run_files
    return list_run_files(run_key)


_UPLOAD_ALLOWED_EXTS = {
    ".docx", ".xlsx", ".pdf", ".csv", ".tsv", ".txt", ".md", ".markdown",
    ".json", ".log", ".yaml", ".yml", ".xml", ".html", ".htm", ".py", ".sql", ".zip",
    ".png", ".jpg", ".jpeg", ".gif", ".webp", ".bmp",
}
_UPLOAD_IMAGE_EXTS = {".png", ".jpg", ".jpeg", ".gif", ".webp", ".bmp"}
_UPLOAD_MAX_BYTES = 20 * 1024 * 1024


@router.post("/files/upload")
async def upload_chat_file(
    file: UploadFile = File(...),
    run_key: str = Form(""),
    db: Session = Depends(get_db),
):
    """聊天输入框附件上传通道（文档/表格/代码/图片），落 outputs/<run_key>/ 供 file_read 与 code_execute 直接读取。"""
    import os as _os
    import secrets as _secrets
    import time as _time
    from ..services.artifact_files import run_output_dir
    from ..services.audit_service import audit

    raw_name = _os.path.basename((file.filename or "").strip().replace("\\", "/"))
    if not raw_name or raw_name in (".", "..") or raw_name.startswith("."):
        raise HTTPException(400, "非法文件名")
    if len(raw_name) > 128:
        stem, dot, ext_s = raw_name.rpartition(".")
        raw_name = (stem[:100] + "." + ext_s[:16]) if dot else raw_name[:120]

    ext = ("." + raw_name.rsplit(".", 1)[-1].lower()) if "." in raw_name else ""
    if ext not in _UPLOAD_ALLOWED_EXTS:
        raise HTTPException(
            422,
            f"不支持的文件类型: {ext or '(无扩展名)'}。支持常见文档/表格/代码与图片（png/jpg/webp/gif 等）",
        )

    data = await file.read()
    if not data:
        raise HTTPException(400, "上传文件不能为空")
    if len(data) > _UPLOAD_MAX_BYTES:
        raise HTTPException(413, f"文件过大（{len(data)} bytes），单文件上限 20MB")

    rk = (run_key or "").strip()
    if rk and (".." in rk or "/" in rk or "\\" in rk):
        raise HTTPException(400, "非法 run_key")
    if not rk:
        rk = f"upload-{int(_time.time() * 1000)}-{_secrets.token_hex(2)}"

    out_dir = run_output_dir(rk)
    target = (out_dir / raw_name).resolve()
    if not str(target).startswith(str(out_dir.resolve()) + _os.sep):
        raise HTTPException(400, "文件路径越界")
    target.write_bytes(data)

    kind = "image" if ext in _UPLOAD_IMAGE_EXTS else "document"
    url = f"/files/{rk}/{raw_name}"
    try:
        audit(
            db,
            actor="user",
            action="chat_file_upload",
            resource=f"{rk}/{raw_name}",
            detail={"size": len(data), "kind": kind},
        )
        db.commit()
    except Exception:
        pass

    return {
        "run_key": rk,
        "name": raw_name,
        "path": f"{rk}/{raw_name}",
        "size": len(data),
        "kind": kind,
        "mime": file.content_type or "",
        "download_url": url,
        "preview_url": f"{url}?inline=1" if kind == "image" else url,
    }


@router.get("/files/{run_key}/{filename}")
def download_file(run_key: str, filename: str, inline: bool = False):
    """下载或内联预览交付/上传文件（防路径穿越：仅允许 outputs/<run_key>/ 下的普通文件）。"""
    from fastapi.responses import FileResponse
    from ..services.artifact_files import run_output_dir

    d = run_output_dir(run_key)
    target = (d / filename).resolve()
    if not str(target).startswith(str(d.resolve())) or not target.is_file():
        raise HTTPException(404, "文件不存在")
    suffix = target.suffix.lower()
    media = {
        ".docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
        ".xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        ".pdf": "application/pdf",
        ".json": "application/json",
        ".txt": "text/plain; charset=utf-8",
        ".md": "text/markdown; charset=utf-8",
        ".csv": "text/csv; charset=utf-8",
        ".png": "image/png",
        ".jpg": "image/jpeg",
        ".jpeg": "image/jpeg",
        ".gif": "image/gif",
        ".webp": "image/webp",
        ".bmp": "image/bmp",
    }.get(suffix, "application/octet-stream")
    if inline:
        return FileResponse(str(target), media_type=media, content_disposition_type="inline")
    return FileResponse(str(target), filename=target.name, media_type=media)


# ══ 本地工具市场 & 对外 MCP Server 网关 ══

class LocalToolIn(BaseModel):
    name: str
    title: str = ""
    description: str = ""
    category: str = ""
    kind: str = "python"  # python | http
    parameters: dict = Field(default_factory=lambda: {"type": "object", "properties": {}})
    code: str | None = None
    http_config: dict | None = None
    enabled: bool = True
    mount_orchestrator: bool = True
    expose_mcp: bool = False
    risk_level: str = "safe"


class LocalToolUpdateIn(BaseModel):
    title: str = ""
    description: str = ""
    category: str = ""
    kind: str = ""
    parameters: dict | None = None
    code: str | None = None
    http_config: dict | None = None
    enabled: bool | None = None
    mount_orchestrator: bool | None = None
    expose_mcp: bool | None = None
    risk_level: str = ""


class LocalToolFlagsIn(BaseModel):
    enabled: bool | None = None
    mount_orchestrator: bool | None = None
    expose_mcp: bool | None = None


class LocalToolTestIn(BaseModel):
    args: dict = Field(default_factory=dict)


class MCPServerConfigIn(BaseModel):
    enabled: bool | None = None
    require_auth: bool | None = None
    server_name: str | None = None
    rotate_token: bool = False
    expose_platform_tools: bool | None = None


@router.get("/local-tools")
def local_tools_overview(db: Session = Depends(get_db)):
    from ..services import local_tool_service

    return local_tool_service.get_market_overview(db)


@router.post("/local-tools")
def local_tools_create(body: LocalToolIn, db: Session = Depends(get_db)):
    from ..services import local_tool_service

    try:
        res = local_tool_service.save_local_tool(
            db, name=body.name, title=body.title, description=body.description,
            category=body.category, kind=body.kind, parameters=body.parameters,
            code=body.code, http_config=body.http_config, enabled=body.enabled,
            mount_orchestrator=body.mount_orchestrator, expose_mcp=body.expose_mcp,
            risk_level=body.risk_level, create_only=True,
        )
    except ValueError as exc:
        msg_str = str(exc)
        raise HTTPException(409 if "已存在" in msg_str else 422, msg_str)
    audit(db, "local_tool.create", target=f"tool:{body.name}", detail={"kind": body.kind})
    db.commit()
    return res


@router.get("/local-tools/mcp-server/config")
def mcp_server_get_config(db: Session = Depends(get_db)):
    from ..services import local_tool_service

    return local_tool_service.get_mcp_server_config(db)


@router.put("/local-tools/mcp-server/config")
def mcp_server_update_config(body: MCPServerConfigIn, db: Session = Depends(get_db)):
    from ..services import local_tool_service

    cfg = local_tool_service.update_mcp_server_config(
        enabled=body.enabled,
        require_auth=body.require_auth,
        server_name=body.server_name,
        rotate_token=body.rotate_token,
        expose_platform_tools=body.expose_platform_tools,
    )
    audit(db, "mcp_server.config", target="mcp_server", detail={"enabled": cfg["enabled"], "require_auth": cfg["require_auth"], "rotated": body.rotate_token})
    db.commit()
    return cfg


@router.post("/local-tools/mcp-server/self-test")
def mcp_server_self_test(db: Session = Depends(get_db)):
    """使用标准 MCPClient 对本平台 /mcp-server/http 发起真实 initialize + tools/list 握手自检。"""
    import time as _time
    from ..services import local_tool_service
    from ..services.mcp_client import MCPClient

    cfg = local_tool_service.get_mcp_server_config(db)
    if not cfg.get("enabled", True):
        return {"ok": False, "error": "MCP Server 当前处于停用状态"}
    headers = {"Authorization": f"Bearer {cfg['auth_token']}"} if cfg.get("require_auth", True) else {}
    t0 = _time.perf_counter()
    client = MCPClient("http", endpoint="http://127.0.0.1:8000/mcp-server/http", timeout=8, headers=headers)
    try:
        init_res = client.initialize()
        tools = client.list_tools()
        ms = int((_time.perf_counter() - t0) * 1000)
        return {
            "ok": True,
            "latency_ms": ms,
            "protocol_version": init_res.get("protocolVersion", ""),
            "server_info": init_res.get("serverInfo", {}),
            "exposed_count": len(tools),
            "exposed_tools": [t.get("name") for t in tools],
        }
    except Exception as exc:
        return {"ok": False, "error": f"{type(exc).__name__}: {exc}"}
    finally:
        client.close()


@router.get("/local-tools/{name}")
def local_tools_detail(name: str, db: Session = Depends(get_db)):
    from ..services import local_tool_service

    detail = local_tool_service.get_tool_detail(db, name)
    if not detail:
        raise HTTPException(404, f"本地工具不存在: {name}")
    return detail


@router.put("/local-tools/{name}")
def local_tools_update(name: str, body: LocalToolUpdateIn, db: Session = Depends(get_db)):
    from ..services import local_tool_service

    try:
        res = local_tool_service.save_local_tool(
            db, name=name, title=body.title, description=body.description,
            category=body.category, kind=body.kind, parameters=body.parameters,
            code=body.code, http_config=body.http_config, enabled=body.enabled,
            mount_orchestrator=body.mount_orchestrator, expose_mcp=body.expose_mcp,
            risk_level=body.risk_level, create_only=False,
        )
    except ValueError as exc:
        raise HTTPException(422, str(exc))
    audit(db, "local_tool.update", target=f"tool:{name}")
    db.commit()
    return res


@router.patch("/local-tools/{name}/flags")
def local_tools_flags(name: str, body: LocalToolFlagsIn, db: Session = Depends(get_db)):
    from ..services import local_tool_service

    try:
        res = local_tool_service.set_tool_flags(
            db, name,
            enabled=body.enabled,
            mount_orchestrator=body.mount_orchestrator,
            expose_mcp=body.expose_mcp,
        )
    except ValueError as exc:
        raise HTTPException(404, str(exc))
    audit(db, "local_tool.flags", target=f"tool:{name}", detail={
        "enabled": res["enabled"],
        "mount_orchestrator": res["mount_orchestrator"],
        "expose_mcp": res["expose_mcp"],
    })
    db.commit()
    return res


@router.delete("/local-tools/{name}")
def local_tools_delete(name: str, db: Session = Depends(get_db)):
    from ..services import local_tool_service

    detail = local_tool_service.get_tool_detail(db, name)
    if not detail:
        raise HTTPException(404, f"本地工具不存在: {name}")
    if detail.get("source") != "local":
        raise HTTPException(400, "系统内置工具不支持删除，可使用开关停用")
    local_tool_service.delete_local_tool(name)
    audit(db, "local_tool.delete", target=f"tool:{name}")
    db.commit()
    return {"ok": True, "name": name}


@router.post("/local-tools/{name}/test")
def local_tools_test(name: str, body: LocalToolTestIn, db: Session = Depends(get_db)):
    from ..services import local_tool_service

    return local_tool_service.test_invoke_tool(db, name, body.args)


@router.get("/mcp-server/http")
def mcp_server_http_info(db: Session = Depends(get_db)):
    from ..services import local_tool_service

    cfg = local_tool_service.get_mcp_server_config(db)
    exposed = [t["name"] for t in local_tool_service.list_all_local_tools(db) if t["enabled"] and t["expose_mcp"]]
    return {
        "name": cfg.get("server_name", "agent-wokplat-local"),
        "version": cfg.get("server_version", "1.0.0"),
        "protocolVersion": cfg.get("protocol_version", "2024-11-05"),
        "transport": "streamable-http",
        "enabled": bool(cfg.get("enabled", True)),
        "require_auth": bool(cfg.get("require_auth", True)),
        "exposed_tools": exposed,
    }


@router.post("/mcp-server/http")
async def mcp_server_http_rpc(request: Request, db: Session = Depends(get_db)):
    from ..services import local_tool_service

    try:
        payload = await request.json()
    except Exception:
        return Response(
            content='{"jsonrpc":"2.0","id":null,"error":{"code":-32700,"message":"Parse error"}}',
            status_code=400,
            media_type="application/json",
        )
    if not isinstance(payload, dict):
        return Response(
            content='{"jsonrpc":"2.0","id":null,"error":{"code":-32600,"message":"Invalid Request"}}',
            status_code=400,
            media_type="application/json",
        )
    status_code, resp_body = local_tool_service.handle_mcp_rpc(
        db,
        payload,
        auth_header=request.headers.get("authorization", ""),
        query_token=request.query_params.get("token", ""),
    )
    return Response(
        content=json.dumps(resp_body, ensure_ascii=False),
        status_code=status_code,
        media_type="application/json",
    )
