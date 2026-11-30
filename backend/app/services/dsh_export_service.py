"""DSH 导出服务：把系统的插件与 Skill 导出为 DeepSeek Harness 可直接使用的形态。

- Skill：复制 skills/<name>/ 目录到 DSH_HOME/skills/<name>/（DSH 的 @deepseek-ai/dsh-skill-filesystem 会自动发现）
- 插件：生成 DSH bundle 目录（package.json + cordis.patch.yml + index.js + locale/*.json + icon.svg），
  可用 DSH 的「Plugins > Add plugin」选择本地目录安装，或放到 DSH_HOME/plugins/ 由 Loader 加载。

导出的 bundle 是标准 DSH Host 插件（export function apply(ctx, config)），
在 DSH 中注册一个服务/挂载点，其 role 由 we-system 插件清单的 extension_point 映射。
"""
from __future__ import annotations

import json
import os
import shutil
from pathlib import Path

from sqlalchemy.orm import Session

from ..models import Plugin, Skill
from . import artifact_store


def dsh_home() -> Path:
    """DSH_HOME 环境变量（DSH profile 启动的 shell 会设置）；未设置时给出本机默认路径。"""
    home = os.environ.get("DSH_HOME")
    if home:
        return Path(home)
    return Path(os.path.expanduser("~/.dsh"))


# ── Skill 导出 ──

def export_skill_to_dsh(name: str, target_root: Path | None = None) -> dict:
    """把 Skill 目录导出到 DSH_HOME/skills/<name>/。"""
    src = artifact_store.skill_dir(name)
    if not src.exists() or not (src / "SKILL.md").exists():
        raise FileNotFoundError(f"Skill 目录不存在或缺少 SKILL.md: {name}")
    dest_root = target_root or (dsh_home() / "skills")
    dest = dest_root / name
    if dest.exists():
        shutil.rmtree(dest)
    dest.parent.mkdir(parents=True, exist_ok=True)
    shutil.copytree(src, dest)
    return {"type": "skill", "name": name, "path": str(dest),
            "files": [p.relative_to(dest).as_posix() for p in sorted(dest.rglob("*")) if p.is_file()]}


# ── 插件导出（DSH bundle）──

ROLE_MAP = {
    "MemoryProvider": "memory-provider",
    "ChunkingStrategy": "chunking-strategy",
    "IntentRecognizer": "intent-recognizer",
    "ContextCompressor": "context-compressor",
    "WorkflowNode": "workflow-node",
    "ToolProvider": "tool-provider",
    "HostPlugin": "host-plugin",
    "ClientUI": "client-ui",
}


def _bundle_name(key: str) -> str:
    return f"@local/aws-{key}"


def build_dsh_bundle(plugin: Plugin, target_root: Path) -> dict:
    """生成符合 DSH Cordis 标准、安装后真正可运行的插件 bundle。"""
    from . import dsh_bundle

    bname = _bundle_name(plugin.key)
    d = target_root / plugin.key
    if d.exists():
        shutil.rmtree(d)
    d.mkdir(parents=True, exist_ok=True)

    # 若工作区插件目录本身已是导入/自定义的真实 DSH Bundle（无自动生成标记），直接完整复制导出
    src_dir = artifact_store.plugin_dir(plugin.key)
    src_index = src_dir / "index.js"
    src_pkg = src_dir / "package.json"
    if src_pkg.exists() and (not src_index.exists() or dsh_bundle.AUTO_GEN_MARKER not in src_index.read_text(encoding="utf-8", errors="replace")):
        shutil.copytree(
            src_dir,
            d,
            dirs_exist_ok=True,
            ignore=shutil.ignore_patterns("plugin.json", "node_modules", ".git"),
        )
    else:
        for rel, content in dsh_bundle.render_bundle_files(plugin).items():
            target = d / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(content, encoding="utf-8")

    role = ROLE_MAP.get(plugin.extension_point, "workflow-node")
    behavior = (plugin.config or {}).get("behavior", "passthrough")
    return {
        "key": plugin.key,
        "bundle": bname,
        "path": str(d),
        "role": role,
        "behavior": behavior,
        "dsh_extension": "apply(ctx, config)",
    }


def export_plugin_to_dsh(
    db: Session,
    key: str,
    target_root: Path | None = None,
    sync_dsh_home: bool = False,
) -> dict:
    """导出插件为 DSH bundle（默认写到工作区的 dsh-exports/plugins/；可选同步安装到 DSH_HOME/plugins/@local/）。"""
    p = db.query(Plugin).filter(Plugin.key == key).first()
    if not p:
        raise FileNotFoundError(f"插件不存在: {key}")
    root = target_root or Path(os.environ.get("AWS_DSH_EXPORT_DIR", "dsh-exports/plugins")).resolve()
    root.mkdir(parents=True, exist_ok=True)
    # 以 plugin.json 为真相源：直接从文件读清单，不构造 ORM 对象
    manifest = artifact_store.read_plugin_manifest(key) or {}
    class _View:
        pass
    view = _View()
    for attr in ("key", "name", "description", "mechanism", "extension_point",
                 "slot_semantics", "version_str", "author", "source", "source_url",
                 "config", "config_schema", "builtin", "enabled"):
        setattr(view, attr, getattr(p, attr))
    for k, v in manifest.items():
        attr = {"version": "version_str"}.get(k, k)
        if hasattr(view, attr):
            setattr(view, attr, v)
    res = build_dsh_bundle(view, root)
    if sync_dsh_home and dsh_home().exists():
        dest = dsh_home() / "plugins" / "@local" / f"aws-{key}"
        if dest.exists():
            shutil.rmtree(dest)
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.copytree(res["path"], dest)
        res["dsh_home_path"] = str(dest)
    return res


def pack_plugin_tgz(db: Session, key: str) -> tuple[str, bytes]:
    """把插件打包成可直接上传给 DSH `Plugins > Add plugin (.tgz)` 的标准 npm 包（package/ 前缀）。"""
    import io
    import tarfile

    res = export_plugin_to_dsh(db, key)
    src = Path(res["path"])
    pkg = json.loads((src / "package.json").read_text(encoding="utf-8"))
    ver = str(pkg.get("version") or "1.0.0")
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tf:
        for f in sorted(src.rglob("*")):
            if not f.is_file():
                continue
            rel = f.relative_to(src).as_posix()
            if rel == "plugin.json" or rel.startswith("node_modules/") or rel.startswith(".git/"):
                continue
            tf.add(f, arcname=f"package/{rel}")
    return f"aws-{key}-{ver}.tgz", buf.getvalue()


def export_mcp_to_dsh(db: Session, server_name: str, sync_dsh_home: bool = False) -> dict:
    """将平台已配置的一个 MCP Server 导出为标准 DSH 2 文件纯配置型 MCP Bundle。"""
    import shlex
    import yaml
    from ..models import MCPServer

    srv = db.query(MCPServer).filter(MCPServer.name == server_name).first()
    if not srv:
        raise FileNotFoundError(f"MCP 服务不存在: {server_name}")
    root = Path(os.environ.get("AWS_DSH_EXPORT_DIR", "dsh-exports")).resolve() / "mcp"
    d = root / server_name
    if d.exists():
        shutil.rmtree(d)
    d.mkdir(parents=True, exist_ok=True)

    bname = f"@local/aws-mcp-{server_name}"
    pkg = {
        "name": bname,
        "version": "1.0.0",
        "private": True,
        "type": "module",
        "description": srv.description or f"MCP Server: {server_name}",
        "keywords": ["dsh-plugin", "mcp"],
        "exports": {"./cordis.patch.yml": "./cordis.patch.yml", "./package.json": "./package.json"},
        "files": ["cordis.patch.yml", "README.md"],
        "dsh": {"bundle": {"patch": "./cordis.patch.yml"}},
    }
    (d / "package.json").write_text(json.dumps(pkg, ensure_ascii=False, indent=2), encoding="utf-8")

    cfg: dict = {"serverName": server_name}
    if srv.transport in ("http", "sse"):
        cfg["transport"] = "streamable-http"
        cfg["url"] = srv.endpoint
        if srv.headers_json:
            cfg["headers"] = srv.headers_json
    else:
        parts = shlex.split(srv.command or "") if srv.command else []
        cfg["transport"] = "stdio"
        cfg["command"] = parts[0] if parts else ""
        if len(parts) > 1:
            cfg["args"] = parts[1:]
        if srv.env_json:
            cfg["env"] = srv.env_json

    patch_obj = [{"insert": [{"id": f"mcp-{server_name}", "name": "@deepseek-ai/dsh-mcp-client", "config": cfg}]}]
    (d / "cordis.patch.yml").write_text(yaml.safe_dump(patch_obj, allow_unicode=True, sort_keys=False), encoding="utf-8")
    (d / "README.md").write_text(
        f"# MCP: {server_name}\n\n{srv.description or ''}\n\n传输方式：`{cfg['transport']}`\n",
        encoding="utf-8",
    )
    out = {"type": "mcp-bundle", "server_name": server_name, "bundle": bname, "path": str(d)}
    if sync_dsh_home and dsh_home().exists():
        dest = dsh_home() / "plugins" / "@local" / f"aws-mcp-{server_name}"
        if dest.exists():
            shutil.rmtree(dest)
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.copytree(d, dest)
        out["dsh_home_path"] = str(dest)
    return out


def export_all_to_dsh(db: Session, target_root: Path | None = None) -> dict:
    """批量导出所有插件与 Skill。"""
    root = target_root or Path(os.environ.get("AWS_DSH_EXPORT_DIR", "dsh-exports")).resolve()
    root.mkdir(parents=True, exist_ok=True)
    skills = []
    plugins = []
    for s in db.query(Skill).all():
        try:
            skills.append(export_skill_to_dsh(s.name, root / "skills"))
        except Exception as exc:
            skills.append({"name": s.name, "error": str(exc)})
    for p in db.query(Plugin).all():
        try:
            plugins.append(export_plugin_to_dsh(db, p.key, root / "plugins"))
        except Exception as exc:
            plugins.append({"key": p.key, "error": str(exc)})
    return {"root": str(root), "skills": skills, "plugins": plugins}
