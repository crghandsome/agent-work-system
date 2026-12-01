"""Node.js Cordis 插件运行时客户端（HTTP Bridge → agent-wokplat-plugin-runtime）。"""
from __future__ import annotations

import httpx

from ..config import get_settings


def _base_url() -> str:
    return (get_settings().plugin_runtime_url or "http://plugin-runtime:8095").rstrip("/")


def _client(timeout: float = 15.0) -> httpx.Client:
    return httpx.Client(base_url=_base_url(), timeout=timeout, trust_env=False)


def health() -> dict:
    with _client(timeout=5.0) as c:
        r = c.get("/health")
        r.raise_for_status()
        return r.json()


def list_bundles() -> list[dict]:
    with _client(timeout=10.0) as c:
        r = c.get("/bundles")
        r.raise_for_status()
        return r.json().get("bundles", [])


def inspect_bundle(directory: str) -> dict:
    with _client(timeout=10.0) as c:
        r = c.post("/bundles/inspect", json={"dir": directory})
        r.raise_for_status()
        return r.json()


def resolve_agent(agent_scope: str, plugins: list[dict]) -> dict:
    with _client(timeout=15.0) as c:
        r = c.post("/runtime/resolve-agent", json={"agent_scope": agent_scope, "plugins": plugins})
        r.raise_for_status()
        return r.json()


def run_hook(
    agent_scope: str,
    plugins: list[dict],
    hook: str,
    *,
    context: dict | None = None,
    hook_data: dict | None = None,
) -> dict:
    with _client(timeout=20.0) as c:
        r = c.post(
            "/runtime/hook",
            json={
                "agent_scope": agent_scope,
                "plugins": plugins,
                "hook": hook,
                "context": context or {},
                "hook_data": hook_data or {},
            },
        )
        r.raise_for_status()
        return r.json()


def execute_tool(
    agent_scope: str,
    plugins: list[dict],
    tool_name: str,
    args: dict | None = None,
    context: dict | None = None,
) -> dict:
    with _client(timeout=30.0) as c:
        r = c.post(
            "/runtime/tool/execute",
            json={
                "agent_scope": agent_scope,
                "plugins": plugins,
                "tool_name": tool_name,
                "args": args or {},
                "context": context or {},
            },
        )
        if r.status_code == 404:
            return {"ok": False, "error": f"Plugin tool not found: {tool_name}"}
        r.raise_for_status()
        return r.json()


def reload(agent_scope: str = "", *, force: bool = False, target_key: str = "") -> dict:
    with _client(timeout=10.0) as c:
        r = c.post(
            "/runtime/reload",
            json={"agent_scope": agent_scope, "force": force, "target_key": target_key},
        )
        r.raise_for_status()
        return r.json()


def get_global_capabilities() -> dict:
    with _client(timeout=10.0) as c:
        r = c.get("/global/capabilities")
        r.raise_for_status()
        return r.json()


def reconcile_global(force: bool = False, target_key: str = "") -> dict:
    with _client(timeout=15.0) as c:
        r = c.post("/global/reconcile", json={"force": force, "target_key": target_key})
        r.raise_for_status()
        return r.json()


def list_llm_models() -> list[dict]:
    with _client(timeout=8.0) as c:
        r = c.get("/llm/models")
        r.raise_for_status()
        return r.json().get("models", [])


def list_commands() -> list[dict]:
    with _client(timeout=5.0) as c:
        r = c.get("/commands")
        r.raise_for_status()
        return r.json().get("commands", [])


def execute_command(name: str, raw_input: str = "", session_id: str = "") -> dict:
    with _client(timeout=20.0) as c:
        r = c.post("/commands/execute", json={"name": name, "raw_input": raw_input, "session_id": session_id})
        r.raise_for_status()
        return r.json()


def web_search(query: str, max_results: int = 8, llm_provider: str = "") -> dict:
    with _client(timeout=30.0) as c:
        r = c.post(
            "/web/search",
            json={"query": query, "max_results": max_results, "llm_provider": llm_provider},
        )
        r.raise_for_status()
        return r.json()


def get_plugin_settings() -> list[dict]:
    with _client(timeout=5.0) as c:
        r = c.get("/settings")
        r.raise_for_status()
        return r.json().get("namespaces", [])


def mutate_plugin_settings(ns: str, ops: list[dict], expected_revision: int | None = None) -> dict:
    payload: dict = {"ns": ns, "ops": ops}
    if expected_revision is not None:
        payload["expected_revision"] = expected_revision
    with _client(timeout=10.0) as c:
        r = c.post("/settings/mutate", json=payload)
        r.raise_for_status()
        return r.json()


def proxy_webserver(
    method: str,
    target_path: str,
    query: str = "",
    headers: dict[str, str] | None = None,
    body: bytes = b"",
) -> tuple[int, dict[str, str], bytes]:
    clean = "/" + target_path.lstrip("/")
    url = f"/webserver{clean}" + (f"?{query}" if query else "")
    fwd_headers = {
        k: v
        for k, v in (headers or {}).items()
        if k.lower() not in ("host", "origin", "content-length", "connection")
    }
    with _client(timeout=45.0) as c:
        r = c.request(method.upper(), url, headers=fwd_headers, content=body if body else None)
        out_headers = {
            k: v
            for k, v in r.headers.items()
            if k.lower() in ("content-type", "cache-control", "content-disposition")
        }
        return r.status_code, out_headers, r.content


def list_dsh_installed() -> dict:
    with _client(timeout=15.0) as c:
        r = c.get("/dsh/installed")
        r.raise_for_status()
        return r.json()


def install_bundle(
    source_type: str,
    target: str,
    *,
    key_override: str = "",
    overwrite: bool = False,
) -> dict:
    with _client(timeout=90.0) as c:
        r = c.post(
            "/bundles/install",
            json={
                "source_type": source_type,
                "target": target,
                "key_override": key_override,
                "overwrite": overwrite,
            },
        )
        if r.status_code in (409, 422, 400):
            try:
                msg = r.json().get("error") or r.text
            except Exception:
                msg = r.text
            raise ValueError(msg)
        r.raise_for_status()
        return r.json()
