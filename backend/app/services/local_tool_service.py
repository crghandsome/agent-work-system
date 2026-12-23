"""本地工具市场服务 + 对外 MCP Server (Streamable HTTP JSON-RPC 2.0)。

职责：
1. 管理 ./tools/<name>/ (tool.json + handler.py) 的自定义 Python / HTTP 工具；
2. 统一编目：8 大平台自操控工具 + 4 个核心运行时内置工具 + 用户自定义本地工具；
3. 在线试运行（Python 独立子进程沙箱 / HTTP 模板映射）、主 Agent 挂载开关与 MCP 暴露开关；
4. 暴露标准 MCP Streamable HTTP 网关（/mcp-server/http），支持 Bearer Token 鉴权、initialize、tools/list、tools/call。
"""
from __future__ import annotations

import json
import os
import re
import secrets
import shutil
import subprocess
import sys
import threading
import time
import urllib.parse
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import httpx
from sqlalchemy.orm import Session

from .artifact_store import artifacts_root, tools_root
from .audit_service import audit

_LOCK = threading.RLock()
_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{1,63}$")
_VAR_RE = re.compile(r"\{\{\s*([a-zA-Z0-9_.-]+)\s*\}\}")

_CORE_BUILTIN_META: dict[str, dict[str, str]] = {
    "knowledge_search": {"title": "知识库混合检索", "category": "核心运行时", "risk_level": "read_only"},
    "skill_script": {"title": "Skill 脚本执行器", "category": "核心运行时", "risk_level": "write"},
    "code_execute": {"title": "沙箱代码执行器", "category": "核心运行时", "risk_level": "write"},
    "get_current_time": {"title": "当前时间与工作日历", "category": "核心运行时", "risk_level": "read_only"},
    "file_list": {"title": "产物文件列表", "category": "核心运行时", "risk_level": "read_only"},
    "file_read": {"title": "产物文件读取与解析", "category": "核心运行时", "risk_level": "read_only"},
    "file_write": {"title": "文本文件写出交付", "category": "核心运行时", "risk_level": "write"},
    "web_fetch": {"title": "公网网页正文抓取", "category": "核心运行时", "risk_level": "read_only"},
    "web_search": {"title": "联网搜索", "category": "核心运行时", "risk_level": "read_only"},
    "plan_manage": {"title": "任务规划与进度板", "category": "核心运行时", "risk_level": "write"},
    "ask_user": {"title": "人机追问与审批挂起", "category": "核心运行时", "risk_level": "read_only"},
    "a2a_delegate": {"title": "A2A 专业 Agent 委托", "category": "核心运行时", "risk_level": "write"},
    "a2a_delegate_parallel": {"title": "A2A 并行扇出委托", "category": "核心运行时", "risk_level": "write"},
    "a2a_delegate_peer": {"title": "外部 A2A Peer 调用", "category": "核心运行时", "risk_level": "write"},
    "schedule_task": {"title": "定时与周期任务调度", "category": "核心运行时", "risk_level": "write"},
    "send_notification": {"title": "外部与站内消息通知", "category": "核心运行时", "risk_level": "write"},
    "sql_query": {"title": "受控只读 SQL 查询", "category": "核心运行时", "risk_level": "read_only"},
    "browser_action": {"title": "网页结构化 DOM 提取", "category": "核心运行时", "risk_level": "read_only"},
    "vision_ocr": {"title": "图片多模态识图与 OCR", "category": "核心运行时", "risk_level": "read_only"},
    "list_agents": {"title": "Agent 与团队清单", "category": "核心运行时", "risk_level": "read_only"},
}

_SEED_PULSE_CODE = '''"""工作区资产脉冲检查：扫描本地目录统计平台资产数量与运行时状态。"""
from __future__ import annotations

import os
from datetime import datetime, timezone
from pathlib import Path


def run(args: dict, ctx: dict) -> dict:
    root = Path(ctx.get("artifacts_root") or "/srv/data/artifacts")
    detail = bool(args.get("include_names", True))
    domains = {}
    for dname in ("skills", "plugins", "agents", "mcp", "tools"):
        d = root / dname
        if d.is_dir():
            items = sorted(
                p.name for p in d.iterdir()
                if p.is_dir() and not p.name.startswith((".", "_"))
            )
        else:
            items = []
        domains[dname] = {"count": len(items), **({"names": items[:30]} if detail else {})}
    return {
        "ok": True,
        "checked_at": datetime.now(timezone.utc).isoformat(),
        "caller": ctx.get("caller_agent") or "workbench",
        "artifacts_root": str(root),
        "assets": domains,
    }
'''


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _validate_name(name: str) -> str:
    clean = (name or "").strip()
    if not _NAME_RE.match(clean):
        raise ValueError("工具标识必须以小写字母或数字开头，长度 2~64，仅含 a-z/0-9/_/-")
    if clean.startswith(("platform_", "_")):
        raise ValueError("自定义工具不能以 platform_ 或 _ 开头")
    return clean


def _read_json(path: Path, default: Any) -> Any:
    if not path.is_file():
        return default
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return default


def _write_json(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(f".tmp.{os.getpid()}")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(path)


def _overrides_file() -> Path:
    return tools_root() / "_builtin_overrides.json"


def _mcp_server_file() -> Path:
    return tools_root() / "_mcp_server.json"


def _load_overrides() -> dict[str, dict[str, Any]]:
    raw = _read_json(_overrides_file(), {})
    return raw if isinstance(raw, dict) else {}


def _save_overrides(data: dict[str, dict[str, Any]]) -> None:
    with _LOCK:
        _write_json(_overrides_file(), data)


def ensure_seed_local_tools() -> None:
    """首次初始化 ./tools/ 下的两个立即可用本地工具示例（保留用户后续删改）。"""
    root = tools_root()
    marker = root / ".seeded_v1"
    if marker.exists():
        return
    with _LOCK:
        if marker.exists():
            return
        d1 = root / "workspace_asset_pulse"
        if not d1.exists():
            d1.mkdir(parents=True, exist_ok=True)
            (d1 / "handler.py").write_text(_SEED_PULSE_CODE, encoding="utf-8")
            _write_json(d1 / "tool.json", {
                "name": "workspace_asset_pulse",
                "title": "工作区资产脉冲",
                "description": "巡检当前工作区 skills/plugins/agents/mcp/tools 目录资产数量与清单（Python 本地工具示例）。",
                "category": "系统与运维",
                "kind": "python",
                "risk_level": "read_only",
                "enabled": True,
                "mount_orchestrator": True,
                "expose_mcp": True,
                "parameters": {
                    "type": "object",
                    "properties": {
                        "include_names": {"type": "boolean", "description": "是否附带资产名称列表", "default": True},
                    },
                },
                "created_at": _now_iso(),
                "updated_at": _now_iso(),
            })
        d2 = root / "runtime_health_http"
        if not d2.exists():
            d2.mkdir(parents=True, exist_ok=True)
            _write_json(d2 / "tool.json", {
                "name": "runtime_health_http",
                "title": "运行时健康探针 (HTTP)",
                "description": "零代码 HTTP 接口工具示例：实时探测 Node Cordis 插件运行时 sidecar 健康状态与已加载插件。",
                "category": "接口集成",
                "kind": "http",
                "risk_level": "read_only",
                "enabled": True,
                "mount_orchestrator": False,
                "expose_mcp": True,
                "parameters": {
                    "type": "object",
                    "properties": {},
                },
                "http_config": {
                    "method": "GET",
                    "url": "http://127.0.0.1:8000/plugins/runtime/health",
                    "headers": {},
                    "body_template": "",
                    "timeout": 8,
                },
                "created_at": _now_iso(),
                "updated_at": _now_iso(),
            })
        marker.write_text(_now_iso(), encoding="utf-8")


def get_mcp_server_config(db: Session | None = None) -> dict[str, Any]:
    fp = _mcp_server_file()
    with _LOCK:
        cfg = _read_json(fp, None)
        if not isinstance(cfg, dict):
            cfg = {
                "enabled": True,
                "require_auth": True,
                "auth_token": f"aws_mcp_{secrets.token_hex(12)}",
                "server_name": "agent-wokplat-local",
                "server_version": "1.0.0",
                "protocol_version": "2024-11-05",
                "call_count": 0,
                "last_call_at": "",
            }
            _write_json(fp, cfg)
    return dict(cfg)


def update_mcp_server_config(
    *,
    enabled: bool | None = None,
    require_auth: bool | None = None,
    server_name: str | None = None,
    rotate_token: bool = False,
    expose_platform_tools: bool | None = None,
) -> dict[str, Any]:
    with _LOCK:
        cfg = get_mcp_server_config()
        if enabled is not None:
            cfg["enabled"] = bool(enabled)
        if require_auth is not None:
            cfg["require_auth"] = bool(require_auth)
        if isinstance(server_name, str) and server_name.strip():
            cfg["server_name"] = server_name.strip()[:64]
        if rotate_token or not cfg.get("auth_token"):
            cfg["auth_token"] = f"aws_mcp_{secrets.token_hex(12)}"
        _write_json(_mcp_server_file(), cfg)

        if expose_platform_tools is not None:
            from .platform_tools_service import PLATFORM_TOOL_SPECS

            ov = _load_overrides()
            for spec in PLATFORM_TOOL_SPECS:
                cur = ov.get(spec["name"], {})
                cur["expose_mcp"] = bool(expose_platform_tools)
                ov[spec["name"]] = cur
            _save_overrides(ov)
    return cfg


def _scan_custom_tools() -> list[dict[str, Any]]:
    ensure_seed_local_tools()
    out: list[dict[str, Any]] = []
    root = tools_root()
    for d in sorted(root.iterdir()):
        if not d.is_dir() or d.name.startswith((".", "_")):
            continue
        mf_path = d / "tool.json"
        if not mf_path.is_file():
            continue
        mf = _read_json(mf_path, None)
        if not isinstance(mf, dict):
            continue
        name = str(mf.get("name") or d.name).strip()
        out.append({
            "name": name,
            "title": str(mf.get("title") or name),
            "description": str(mf.get("description") or ""),
            "category": str(mf.get("category") or "自定义"),
            "kind": str(mf.get("kind") or ("http" if mf.get("http_config") else "python")),
            "source": "local",
            "risk_level": str(mf.get("risk_level") or "safe"),
            "enabled": bool(mf.get("enabled", True)),
            "mount_orchestrator": bool(mf.get("mount_orchestrator", True)),
            "expose_mcp": bool(mf.get("expose_mcp", False)),
            "parameters": mf.get("parameters") or {"type": "object", "properties": {}},
            "http_config": mf.get("http_config") or {},
            "dir_path": f"tools/{d.name}",
            "updated_at": str(mf.get("updated_at") or ""),
        })
    return out


def list_all_local_tools(db: Session | None = None) -> list[dict[str, Any]]:
    from . import tool_registry
    from .platform_tools_service import PLATFORM_TOOL_SPECS

    tool_registry.init_builtin_tools()
    overrides = _load_overrides()
    items: list[dict[str, Any]] = []

    for spec in PLATFORM_TOOL_SPECS:
        nm = spec["name"]
        ov = overrides.get(nm, {})
        items.append({
            "name": nm,
            "title": spec["title"],
            "description": spec["description"],
            "category": spec["category"],
            "kind": "platform",
            "source": "builtin-platform",
            "risk_level": spec.get("risk_level", "confirm_delete"),
            "enabled": bool(ov.get("enabled", True)),
            "mount_orchestrator": bool(ov.get("mount_orchestrator", True)),
            "expose_mcp": bool(ov.get("expose_mcp", False)),
            "parameters": spec["parameters"],
            "dir_path": "builtin:platform",
        })

    for nm, meta in _CORE_BUILTIN_META.items():
        tdef = tool_registry.TOOLS.get(nm)
        if not tdef:
            continue
        ov = overrides.get(nm, {})
        items.append({
            "name": nm,
            "title": meta["title"],
            "description": tdef.get("description", ""),
            "category": meta["category"],
            "kind": "core",
            "source": "builtin-core",
            "risk_level": meta["risk_level"],
            "enabled": bool(ov.get("enabled", True)),
            "mount_orchestrator": bool(ov.get("mount_orchestrator", True)),
            "expose_mcp": bool(ov.get("expose_mcp", False)),
            "parameters": tdef.get("parameters") or {"type": "object", "properties": {}},
            "dir_path": "builtin:core",
        })

    items.extend(_scan_custom_tools())
    return items


def get_tool_detail(db: Session | None, name: str) -> dict[str, Any] | None:
    item = next((t for t in list_all_local_tools(db) if t["name"] == name), None)
    if not item:
        return None
    out = dict(item)
    if item["source"] == "local":
        tdir = tools_root() / name
        hp = tdir / "handler.py"
        out["code"] = hp.read_text(encoding="utf-8", errors="replace") if hp.is_file() else ""
    else:
        out["code"] = ""
    return out


def get_market_overview(db: Session | None = None) -> dict[str, Any]:
    tools = list_all_local_tools(db)
    cat_counts: dict[str, int] = {}
    for t in tools:
        c = t.get("category") or "其他"
        cat_counts[c] = cat_counts.get(c, 0) + 1
    order = ["平台管控", "核心运行时", "系统与运维", "接口集成", "数据与业务", "文件与文档", "自定义"]
    cats: list[dict[str, Any]] = []
    for c in order:
        if c in cat_counts:
            cats.append({"name": c, "count": cat_counts.pop(c)})
    for c, cnt in sorted(cat_counts.items()):
        cats.append({"name": c, "count": cnt})

    mcp_srv = get_mcp_server_config(db)
    stats = {
        "total": len(tools),
        "enabled": sum(1 for t in tools if t["enabled"]),
        "orchestrator_mounted": sum(1 for t in tools if t["enabled"] and t["mount_orchestrator"]),
        "mcp_exposed": sum(1 for t in tools if t["enabled"] and t["expose_mcp"]),
        "custom_local": sum(1 for t in tools if t["source"] == "local"),
        "platform_ops": sum(1 for t in tools if t["source"] == "builtin-platform"),
    }
    return {"tools": tools, "categories": cats, "stats": stats, "mcp_server": mcp_srv}


def save_local_tool(
    db: Session | None,
    *,
    name: str,
    title: str = "",
    description: str = "",
    category: str = "",
    kind: str = "",
    parameters: dict | None = None,
    code: str | None = None,
    http_config: dict | None = None,
    enabled: bool | None = None,
    mount_orchestrator: bool | None = None,
    expose_mcp: bool | None = None,
    risk_level: str = "",
    create_only: bool = False,
) -> dict[str, Any]:
    clean = _validate_name(name)
    from . import tool_registry
    from .platform_tools_service import PLATFORM_TOOL_MAP

    tool_registry.init_builtin_tools()
    if clean in PLATFORM_TOOL_MAP or clean in _CORE_BUILTIN_META:
        raise ValueError(f"工具名 '{clean}' 与系统内置工具冲突")

    tdir = tools_root() / clean
    mf_path = tdir / "tool.json"
    existing = _read_json(mf_path, {}) if mf_path.is_file() else {}
    if create_only and mf_path.is_file():
        raise ValueError(f"本地工具 '{clean}' 已存在")

    final_kind = (kind or existing.get("kind") or ("http" if http_config else "python")).strip().lower()
    if final_kind not in ("python", "http"):
        raise ValueError("kind 仅支持 'python' 或 'http'")

    tdir.mkdir(parents=True, exist_ok=True)
    if final_kind == "python":
        final_code = code if code is not None else (
            (tdir / "handler.py").read_text(encoding="utf-8") if (tdir / "handler.py").is_file() else ""
        )
        if not final_code.strip() or "def run(" not in final_code:
            raise ValueError("Python 工具源码必须定义入口函数 `def run(args: dict[, ctx: dict]):`")
        (tdir / "handler.py").write_text(final_code, encoding="utf-8")

    final_http = http_config if http_config is not None else (existing.get("http_config") or {})
    if final_kind == "http":
        if not isinstance(final_http, dict) or not str(final_http.get("url") or "").strip():
            raise ValueError("HTTP 工具必须配置 http_config.url")

    mf = {
        "name": clean,
        "title": title or existing.get("title") or clean,
        "description": description if description != "" else existing.get("description", ""),
        "category": category or existing.get("category") or ("接口集成" if final_kind == "http" else "自定义"),
        "kind": final_kind,
        "risk_level": risk_level or existing.get("risk_level") or ("write" if final_kind == "http" else "safe"),
        "enabled": bool(enabled if enabled is not None else existing.get("enabled", True)),
        "mount_orchestrator": bool(mount_orchestrator if mount_orchestrator is not None else existing.get("mount_orchestrator", True)),
        "expose_mcp": bool(expose_mcp if expose_mcp is not None else existing.get("expose_mcp", False)),
        "parameters": parameters if isinstance(parameters, dict) else existing.get("parameters", {"type": "object", "properties": {}}),
        "http_config": final_http if final_kind == "http" else {},
        "created_at": existing.get("created_at") or _now_iso(),
        "updated_at": _now_iso(),
    }
    _write_json(mf_path, mf)
    return get_tool_detail(db, clean) or mf


def set_tool_flags(
    db: Session | None,
    name: str,
    *,
    enabled: bool | None = None,
    mount_orchestrator: bool | None = None,
    expose_mcp: bool | None = None,
) -> dict[str, Any]:
    all_tools = {t["name"]: t for t in list_all_local_tools(db)}
    target = all_tools.get(name)
    if not target:
        raise ValueError(f"工具不存在: {name}")

    if target["source"] == "local":
        mf_path = tools_root() / name / "tool.json"
        mf = _read_json(mf_path, {})
        if enabled is not None:
            mf["enabled"] = bool(enabled)
        if mount_orchestrator is not None:
            mf["mount_orchestrator"] = bool(mount_orchestrator)
        if expose_mcp is not None:
            mf["expose_mcp"] = bool(expose_mcp)
        mf["updated_at"] = _now_iso()
        _write_json(mf_path, mf)
    else:
        with _LOCK:
            ov = _load_overrides()
            cur = ov.get(name, {})
            if enabled is not None:
                cur["enabled"] = bool(enabled)
            if mount_orchestrator is not None:
                cur["mount_orchestrator"] = bool(mount_orchestrator)
            if expose_mcp is not None:
                cur["expose_mcp"] = bool(expose_mcp)
            ov[name] = cur
            _save_overrides(ov)
    return next(t for t in list_all_local_tools(db) if t["name"] == name)


def delete_local_tool(name: str) -> bool:
    clean = (name or "").strip()
    if not clean or clean in (".", "..") or "/" in clean or "\\" in clean:
        return False
    tdir = tools_root() / clean
    if not tdir.is_dir():
        return False
    shutil.rmtree(tdir)
    return True


def _exec_python_tool(tool_dir: Path, args: dict, caller_agent: str = "") -> str:
    runner = (
        "import importlib.util, json, sys\n"
        "from pathlib import Path\n"
        "payload = json.loads(sys.stdin.read() or '{}')\n"
        "spec = importlib.util.spec_from_file_location('local_tool_handler', str(Path(payload['tool_dir']) / 'handler.py'))\n"
        "mod = importlib.util.module_from_spec(spec)\n"
        "spec.loader.exec_module(mod)\n"
        "import inspect\n"
        "_a = payload.get('args') or {}; _c = payload.get('ctx') or {}\n"
        "try:\n"
        "    _n = len([p for p in inspect.signature(mod.run).parameters.values() if p.kind in (p.POSITIONAL_ONLY, p.POSITIONAL_OR_KEYWORD)])\n"
        "except Exception:\n"
        "    _n = 2\n"
        "res = mod.run(_a) if _n <= 1 else mod.run(_a, _c)\n"
        "if isinstance(res, (dict, list)):\n"
        "    print(json.dumps(res, ensure_ascii=False, indent=2, default=str))\n"
        "else:\n"
        "    print('' if res is None else str(res))\n"
    )
    payload = {
        "tool_dir": str(tool_dir),
        "args": args or {},
        "ctx": {
            "artifacts_root": str(artifacts_root()),
            "tools_root": str(tools_root()),
            "caller_agent": caller_agent,
        },
    }
    try:
        proc = subprocess.run(
            [sys.executable, "-c", runner],
            input=json.dumps(payload, ensure_ascii=False, default=str),
            cwd=str(tool_dir),
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=30,
        )
    except subprocess.TimeoutExpired:
        return "Python 本地工具执行超时（30 秒）"
    out = (proc.stdout or "").strip()
    err = (proc.stderr or "").strip()
    if proc.returncode != 0:
        return f"Python 本地工具执行报错 (exit={proc.returncode}): {err or out}"[:6000]
    text = out or "(执行完成，无输出)"
    if err:
        text += f"\n[stderr] {err[:800]}"
    return text[:6000]


def _render_tpl(tpl: str, args: dict, *, url_encode: bool = False) -> str:
    def _sub(m: re.Match) -> str:
        val = args.get(m.group(1), "")
        s = "" if val is None else str(val)
        return urllib.parse.quote(s, safe="") if url_encode else s
    return _VAR_RE.sub(_sub, str(tpl or ""))


def _exec_http_tool(http_cfg: dict, args: dict) -> str:
    method = str(http_cfg.get("method") or "GET").upper()
    url = _render_tpl(str(http_cfg.get("url") or ""), args or {}, url_encode=True)
    if not url:
        return "HTTP 工具缺少 url"
    raw_hdrs = http_cfg.get("headers") if isinstance(http_cfg.get("headers"), dict) else {}
    headers = {str(k): _render_tpl(str(v), args or {}) for k, v in raw_hdrs.items()}
    timeout = float(http_cfg.get("timeout") or 12)
    body_tpl = str(http_cfg.get("body_template") or "").strip()
    rendered_body = _render_tpl(body_tpl, args or {}) if body_tpl else ""

    try:
        with httpx.Client(timeout=timeout, follow_redirects=True, trust_env=False) as client:
            req_kw: dict[str, Any] = {"headers": headers}
            if method in ("POST", "PUT", "PATCH", "DELETE"):
                if rendered_body:
                    try:
                        req_kw["json"] = json.loads(rendered_body)
                    except Exception:
                        req_kw["content"] = rendered_body.encode("utf-8")
                elif args:
                    req_kw["json"] = args
            resp = client.request(method, url, **req_kw)
        body_txt = resp.text
        try:
            body_txt = json.dumps(resp.json(), ensure_ascii=False, indent=2)
        except Exception:
            pass
        return f"HTTP {resp.status_code}\n{body_txt}"[:6000]
    except Exception as exc:
        return f"HTTP 工具请求失败: {type(exc).__name__}: {exc}"


def invoke_tool(db: Session, agent, name: str, args: dict | None = None) -> str:
    """统一执行本地工具市场中的工具（platform_* 或自定义 python/http 工具）。"""
    from . import tool_registry
    from .platform_tools_service import PLATFORM_TOOL_MAP

    all_tools = {t["name"]: t for t in list_all_local_tools(db)}
    item = all_tools.get(name)
    if not item:
        return f"未知工具: {name}"
    if not item["enabled"]:
        return f"工具「{name}」已在本地工具市场禁用"

    clean_args = args if isinstance(args, dict) else {}
    if name in PLATFORM_TOOL_MAP:
        return PLATFORM_TOOL_MAP[name]["handler"](db, agent, clean_args)

    if item["source"] == "local":
        caller = getattr(agent, "name", "") if agent is not None else "orchestrator"
        if item["kind"] == "http":
            return _exec_http_tool(item.get("http_config") or {}, clean_args)
        return _exec_python_tool(tools_root() / name, clean_args, caller_agent=caller)

    tool_registry.init_builtin_tools()
    tdef = tool_registry.TOOLS.get(name)
    if tdef:
        return str(tdef["handler"](db, agent, **clean_args))
    return f"工具不可执行: {name}"


def test_invoke_tool(db: Session, name: str, args: dict | None = None, *, agent=None) -> dict[str, Any]:
    """在线调试台执行任意本地/内置工具，返回耗时与 Token 估算。"""
    t0 = time.perf_counter()
    try:
        out = invoke_tool(db, agent, name, args or {})
        ms = int((time.perf_counter() - t0) * 1000)
        needs_confirm = "[需要二次确认]" in out or "[防自杀锁]" in out or "失败" in out[:30]
        return {
            "ok": not out.startswith(("未知工具:", "工具不可执行:", "Python 本地工具执行报错", "HTTP 工具请求失败")),
            "needs_confirm": "[需要二次确认]" in out,
            "blocked": "[防自杀锁]" in out or needs_confirm and "[防自杀锁]" in out,
            "tool": name,
            "duration_ms": ms,
            "estimated_tokens": max(1, len(out) // 2),
            "result": out,
        }
    except Exception as exc:
        ms = int((time.perf_counter() - t0) * 1000)
        return {"ok": False, "tool": name, "duration_ms": ms, "estimated_tokens": 0, "result": f"{type(exc).__name__}: {exc}"}


# ── 标准 MCP Streamable HTTP 服务端（对外暴露本地工具） ──

def _record_mcp_call() -> None:
    with _LOCK:
        cfg = get_mcp_server_config()
        cfg["call_count"] = int(cfg.get("call_count") or 0) + 1
        cfg["last_call_at"] = _now_iso()
        _write_json(_mcp_server_file(), cfg)


def handle_mcp_rpc(db: Session, payload: dict, *, auth_header: str = "", query_token: str = "") -> tuple[int, dict]:
    """处理 JSON-RPC 2.0 MCP 请求（initialize / ping / tools/list / tools/call）。"""
    cfg = get_mcp_server_config(db)
    rpc_id = payload.get("id")

    if not cfg.get("enabled", True):
        return 503, {"jsonrpc": "2.0", "id": rpc_id, "error": {"code": -32000, "message": "MCP Server 已停用"}}

    if cfg.get("require_auth", True):
        expected = str(cfg.get("auth_token") or "")
        bearer = ""
        if auth_header.lower().startswith("bearer "):
            bearer = auth_header[7:].strip()
        provided = bearer or query_token.strip()
        if not expected or provided != expected:
            return 401, {"jsonrpc": "2.0", "id": rpc_id, "error": {"code": -32001, "message": "Unauthorized: invalid MCP token"}}

    method = str(payload.get("method") or "")
    params = payload.get("params") if isinstance(payload.get("params"), dict) else {}

    if method == "initialize":
        return 200, {
            "jsonrpc": "2.0",
            "id": rpc_id,
            "result": {
                "protocolVersion": cfg.get("protocol_version", "2024-11-05"),
                "capabilities": {"tools": {"listChanged": True}},
                "serverInfo": {
                    "name": cfg.get("server_name", "agent-wokplat-local"),
                    "version": cfg.get("server_version", "1.0.0"),
                },
            },
        }

    if method in ("notifications/initialized", "initialized"):
        return 200, {"jsonrpc": "2.0", "id": rpc_id, "result": {}}

    if method == "ping":
        return 200, {"jsonrpc": "2.0", "id": rpc_id, "result": {"ok": True}}

    exposed = {
        t["name"]: t for t in list_all_local_tools(db)
        if t["enabled"] and t["expose_mcp"]
    }

    if method == "tools/list":
        return 200, {
            "jsonrpc": "2.0",
            "id": rpc_id,
            "result": {
                "tools": [
                    {
                        "name": t["name"],
                        "description": f"[{t['category']}] {t['title']} — {t['description']}",
                        "inputSchema": t.get("parameters") or {"type": "object", "properties": {}},
                    }
                    for t in exposed.values()
                ]
            },
        }

    if method == "tools/call":
        t_name = str(params.get("name") or "").strip()
        t_args = params.get("arguments") if isinstance(params.get("arguments"), dict) else {}
        if t_name not in exposed:
            return 200, {
                "jsonrpc": "2.0",
                "id": rpc_id,
                "error": {"code": -32602, "message": f"Tool '{t_name}' is not exposed or disabled on this MCP Server"},
            }
        out = invoke_tool(db, None, t_name, t_args)
        _record_mcp_call()
        audit(db, "mcp_server.call", target=f"tool:{t_name}", actor="mcp-external", detail={"args_keys": list(t_args.keys())})
        db.commit()
        return 200, {
            "jsonrpc": "2.0",
            "id": rpc_id,
            "result": {"content": [{"type": "text", "text": out}], "isError": False},
        }

    return 200, {
        "jsonrpc": "2.0",
        "id": rpc_id,
        "error": {"code": -32601, "message": f"Method not found: {method}"},
    }
