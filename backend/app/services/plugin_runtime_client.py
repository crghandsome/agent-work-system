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


def reload(agent_scope: str = "") -> dict:
    with _client(timeout=5.0) as c:
        r = c.post("/runtime/reload", json={"agent_scope": agent_scope})
        r.raise_for_status()
        return r.json()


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
